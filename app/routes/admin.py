import os
from functools import wraps
from urllib.parse import urlparse

from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, current_app, abort, jsonify)
from flask_login import login_required, current_user
from sqlalchemy import desc, func

from .. import invalidate_top_tags_cache
from ..extensions import db
from ..models import (
    Manga,
    Page,
    Tag,
    Series,
    User,
    ScrapeLog,
    SourceLink,
    Favorite,
    ReadingHistory,
    ViewLog,
    manga_tags,
)
from ..scraper.miku import (
    count_incomplete_manga,
    get_progress,
    request_cancel,
    cleanup_stuck_jobs,
    create_http_session,
    reset_all_data,
)
from ..scraper.worker import (
    start_background_job,
    force_stop_job,
)
from ..scraper.scheduler import (
    get_schedule_config,
    save_schedule_config,
)

bp = Blueprint("admin", __name__)

_ALLOWED_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})


def _escape_like(term: str) -> str:
    """Escape SQL LIKE wildcards (%, _, \\) so user input is matched literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_positive_int(raw, default=None, min_val=1, max_val=2147483647):
    """Safely parse a positive integer from form/query input without raising ValueError."""
    if raw is None:
        return default
    s = str(raw).strip()
    if not s:
        return default
    try:
        val = int(s)
    except (TypeError, ValueError):
        return default
    if val < min_val or val > max_val:
        return default
    return val


def _parse_positive_int_ids(raw_values) -> list[int]:
    """Parse deduplicated positive integer IDs safely (handles non-ASCII digits & bad input)."""
    seen = set()
    ids = []
    for raw in raw_values:
        val = _parse_positive_int(raw)
        if val is not None and val not in seen:
            seen.add(val)
            ids.append(val)
    return ids


def admin_required(f):
    @wraps(f)
    @login_required
    def wrapper(*a, **kw):
        if not current_user.is_admin:
            abort(403)
        return f(*a, **kw)
    return wrapper


def _get_source_link_counts():
    """Fetch SourceLink status counts in a single GROUP BY query."""
    rows = (
        db.session.query(SourceLink.status, func.count(SourceLink.id))
        .group_by(SourceLink.status)
        .all()
    )
    by_status = {status: cnt for status, cnt in rows}
    return {
        "pending": by_status.get("pending", 0),
        "fetched": by_status.get("fetched", 0),
        "failed": by_status.get("failed", 0),
        "total": sum(by_status.values()),
    }


@bp.route("/")
@admin_required
def dashboard():
    manga_count, views_total = (
        db.session.query(
            func.count(Manga.id),
            func.coalesce(func.sum(Manga.views), 0),
        ).one()
    )
    stats = {
        "manga": manga_count,
        "pages": db.session.query(func.count(Page.id)).scalar() or 0,
        "genres": db.session.query(func.count(Tag.id)).filter(Tag.type == "genre").scalar() or 0,
        "series": db.session.query(func.count(Series.id)).scalar() or 0,
        "views_total": views_total,
        "users": db.session.query(func.count(User.id)).scalar() or 0,
        "favorites": db.session.query(func.count(Favorite.id)).scalar() or 0,
        "source_pending": (
            db.session.query(func.count(SourceLink.id))
            .filter(SourceLink.status == "pending")
            .scalar()
            or 0
        ),
    }
    recent = Manga.query.order_by(desc(Manga.created_at)).limit(8).all()
    last_scrapes = ScrapeLog.query.order_by(desc(ScrapeLog.started_at)).limit(5).all()
    return render_template("admin/dashboard.html", stats=stats, recent=recent, last_scrapes=last_scrapes)


@bp.route("/manga")
@admin_required
def manga_list():
    page = max(1, request.args.get("page", 1, type=int))
    q = (request.args.get("q") or "").strip()[:200]
    sort = request.args.get("sort", "newest_db")  # newest_db | oldest_db | newest_site | oldest_site | views | pages
    status = request.args.get("status", "all")  # all | published | hidden

    query = Manga.query
    if status == "published":
        query = query.filter(Manga.is_published == True)  # noqa: E712
    elif status == "hidden":
        query = query.filter(Manga.is_published == False)  # noqa: E712
    else:
        status = "all"

    if q:
        like = f"%{_escape_like(q)}%"
        query = query.filter(Manga.title.ilike(like, escape="\\"))

    sort_map = {
        "newest_db":   desc(Manga.created_at),
        "oldest_db":   Manga.created_at,
        "newest_site": desc(Manga.posted_at),
        "oldest_site": Manga.posted_at,
        "views":       desc(Manga.views),
        "pages":       desc(Manga.page_count),
    }
    if sort not in sort_map:
        sort = "newest_db"
    query = query.order_by(sort_map[sort], desc(Manga.id))
    pagination = query.paginate(page=page, per_page=25, error_out=False)
    return render_template("admin/manga.html", pagination=pagination, q=q, sort=sort, status=status)


@bp.route("/manga/bulk", methods=["POST"])
@admin_required
def manga_bulk():
    action = (request.form.get("action") or "").strip()
    ids = _parse_positive_int_ids(request.form.getlist("ids"))
    if not ids:
        flash("ไม่ได้เลือกรายการใด ๆ", "warning")
        return redirect(url_for("admin.manga_list"))

    try:
        if action == "publish":
            count = Manga.query.filter(Manga.id.in_(ids)).update(
                {Manga.is_published: True}, synchronize_session=False
            )
            db.session.commit()
            flash(f"เผยแพร่แล้ว {count} เรื่อง", "success")
        elif action == "unpublish":
            count = Manga.query.filter(Manga.id.in_(ids)).update(
                {Manga.is_published: False}, synchronize_session=False
            )
            db.session.commit()
            flash(f"ซ่อนแล้ว {count} เรื่อง", "success")
        elif action == "delete":
            SourceLink.query.filter(SourceLink.manga_id.in_(ids)).update(
                {SourceLink.manga_id: None}, synchronize_session=False
            )
            ViewLog.query.filter(ViewLog.manga_id.in_(ids)).delete(synchronize_session=False)
            Favorite.query.filter(Favorite.manga_id.in_(ids)).delete(synchronize_session=False)
            ReadingHistory.query.filter(ReadingHistory.manga_id.in_(ids)).delete(synchronize_session=False)
            Page.query.filter(Page.manga_id.in_(ids)).delete(synchronize_session=False)
            db.session.execute(manga_tags.delete().where(manga_tags.c.manga_id.in_(ids)))
            count = Manga.query.filter(Manga.id.in_(ids)).delete(synchronize_session=False)
            db.session.commit()
            flash(f"ลบแล้ว {count} เรื่อง", "success")
        else:
            flash("ไม่รู้จักคำสั่งที่เลือก", "warning")
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("manga_bulk failed: %s", e)
        flash("เกิดข้อผิดพลาดระหว่างดำเนินการ", "danger")

    return redirect(url_for("admin.manga_list"))


@bp.route("/manga/<int:mid>/edit", methods=["GET", "POST"])
@admin_required
def manga_edit(mid):
    m = db.get_or_404(Manga, mid)
    if request.method == "POST":
        m.title = ((request.form.get("title") or "").strip() or m.title)[:512]
        m.description = (request.form.get("description") or "").strip()
        m.artist = (request.form.get("artist") or "").strip()[:255] or None
        m.parody = (request.form.get("parody") or "").strip()[:255] or None
        m.is_published = bool(request.form.get("is_published"))

        if "cover_url" in request.form:
            raw_cover = (request.form.get("cover_url") or "").strip()[:512]
            if not raw_cover:
                m.cover_url = None
            else:
                parsed_cover = urlparse(raw_cover)
                if parsed_cover.scheme in ("http", "https") and parsed_cover.netloc:
                    m.cover_url = raw_cover
                else:
                    flash("URL รูปปกไม่ถูกต้อง (ต้องเป็น http/https)", "warning")

        if "series_id" in request.form:
            raw_sid = (request.form.get("series_id") or "").strip()
            if not raw_sid:
                m.series_id = None
            else:
                sid_val = _parse_positive_int(raw_sid)
                if sid_val and db.session.get(Series, sid_val):
                    m.series_id = sid_val

        if "tag_ids" in request.form:
            tag_ids = _parse_positive_int_ids(request.form.getlist("tag_ids"))
            m.tags = Tag.query.filter(Tag.id.in_(tag_ids)).all() if tag_ids else []

        try:
            db.session.commit()
            flash("บันทึกแล้ว", "success")
        except Exception as e:
            db.session.rollback()
            current_app.logger.exception("manga_edit failed: %s", e)
            flash("บันทึกข้อมูลไม่สำเร็จ", "danger")
        return redirect(url_for("admin.manga_edit", mid=mid))
    return render_template("admin/manga_edit.html", m=m)


@bp.route("/manga/<int:mid>/delete", methods=["POST"])
@admin_required
def manga_delete(mid):
    m = db.get_or_404(Manga, mid)
    try:
        SourceLink.query.filter_by(manga_id=mid).update(
            {SourceLink.manga_id: None}, synchronize_session=False
        )
        ViewLog.query.filter_by(manga_id=mid).delete(synchronize_session=False)
        Favorite.query.filter_by(manga_id=mid).delete(synchronize_session=False)
        ReadingHistory.query.filter_by(manga_id=mid).delete(synchronize_session=False)
        Page.query.filter_by(manga_id=mid).delete(synchronize_session=False)
        db.session.execute(manga_tags.delete().where(manga_tags.c.manga_id == mid))
        db.session.delete(m)
        db.session.commit()
        flash("ลบเรื่องเรียบร้อย", "success")
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("manga_delete failed: %s", e)
        flash("ลบเรื่องไม่สำเร็จ", "danger")
    return redirect(url_for("admin.manga_list"))


@bp.route("/manga/<int:mid>/cache", methods=["POST"])
@admin_required
def manga_cache(mid):
    """Download all images locally using a pooled retry-enabled HTTP session."""
    m = db.get_or_404(Manga, mid)
    safe_slug = os.path.basename((m.slug or str(m.id)).strip())
    if not safe_slug or safe_slug in (".", ".."):
        safe_slug = str(m.id)
    upload_root = os.path.abspath(current_app.config["UPLOAD_FOLDER"])
    folder = os.path.abspath(os.path.join(upload_root, safe_slug))
    if not folder.startswith(upload_root + os.sep):
        abort(400)
    os.makedirs(folder, exist_ok=True)
    pages = m.pages.all()
    total_pages = len(pages)
    ok = 0

    session = create_http_session(
        user_agent=current_app.config["SCRAPER_USER_AGENT"],
        referer=m.source_url,
    )
    try:
        for p in pages:
            try:
                ext = os.path.splitext(urlparse(p.image_url).path)[1].lower()
                if ext not in _ALLOWED_IMAGE_EXTS:
                    ext = ".jpg"
                fname = f"{p.page_number:04d}{ext}"
                fpath = os.path.join(folder, fname)
                if not os.path.exists(fpath):
                    r = session.get(p.image_url, timeout=(10, 30))
                    if r.status_code == 200:
                        with open(fpath, "wb") as f:
                            f.write(r.content)
                    else:
                        continue
                p.local_path = f"uploads/{safe_slug}/{fname}"
                ok += 1
            except Exception as e:
                current_app.logger.warning("cache fail: %s", e)
    finally:
        session.close()

    m.is_cached = ok > 0 and ok == total_pages
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("manga_cache commit failed: %s", e)
        flash("บันทึกสถานะแคชไม่สำเร็จ", "danger")
        return redirect(url_for("admin.manga_edit", mid=mid))
    flash(f"แคชรูปแล้ว {ok}/{total_pages}", "success")
    return redirect(url_for("admin.manga_edit", mid=mid))


# -------- Scraper control --------
@bp.route("/scraper", methods=["GET", "POST"])
@admin_required
def scraper():
    app = current_app._get_current_object()
    if request.method == "POST":
        action = (request.form.get("action") or "").strip()
        schedule_cfg = get_schedule_config(app)
        concurrency = _parse_positive_int(
            schedule_cfg.get("concurrency"), default=3, min_val=1, max_val=6
        )

        if action == "save_schedule":
            raw_enabled = (request.form.get("enabled") or "").strip().lower()
            enabled = raw_enabled not in ("", "0", "false", "off", "no")

            raw_interval = (request.form.get("interval_minutes") or "").strip()
            raw_custom = (request.form.get("interval_custom") or "").strip()
            if raw_interval == "custom" or (not raw_interval and raw_custom):
                raw_interval = raw_custom
            interval_minutes = _parse_positive_int(
                raw_interval,
                default=schedule_cfg.get("interval_minutes", 60),
                min_val=5,
                max_val=10080,
            )
            pages = _parse_positive_int(
                request.form.get("pages"),
                default=schedule_cfg.get("pages", 2),
                min_val=1,
                max_val=20,
            )
            repair_limit = _parse_positive_int(
                request.form.get("repair_limit"),
                default=schedule_cfg.get("repair_limit", 20),
                min_val=1,
                max_val=200,
            )
            new_concurrency = _parse_positive_int(
                request.form.get("concurrency"),
                default=concurrency,
                min_val=1,
                max_val=6,
            )
            saved = save_schedule_config({
                "enabled": enabled,
                "interval_minutes": interval_minutes,
                "pages": pages,
                "auto_repair": bool(request.form.get("auto_repair")),
                "repair_limit": repair_limit,
                "concurrency": new_concurrency,
            })
            state_label = "เปิดใช้งาน" if saved.get("enabled") else "ปิดใช้งาน"
            flash(
                f"บันทึกตั้งค่า Auto-Sync แล้ว ({state_label} · ทุก {saved.get('interval_minutes')} นาที · {saved.get('concurrency')} threads)",
                "success",
            )
        elif action in ("quick", "crawl_links", "fetch_pending", "fetch_selected", "repair_incomplete", "retry_failed"):
            if action == "quick":
                pages = _parse_positive_int(
                    request.form.get("pages"),
                    default=schedule_cfg.get("pages", 2),
                    min_val=1,
                    max_val=50,
                )
                ok, msg = start_background_job("quick", pages=pages, concurrency=concurrency)
                flash(
                    msg or f"เริ่มซิงก์ล่าสุด {pages} หน้า ({concurrency} threads)",
                    "info" if ok else "warning",
                )
            elif action == "crawl_links":
                max_pages = _parse_positive_int(
                    request.form.get("max_pages"), default=None, min_val=1, max_val=9999
                )
                ok, msg = start_background_job("crawl", max_pages=max_pages)
                flash(
                    msg or f"เริ่มเก็บรายการ URL ทั้งเว็บ (สูงสุด {max_pages or 'ไม่จำกัด'} หน้า)",
                    "info" if ok else "warning",
                )
            elif action == "fetch_pending":
                limit = _parse_positive_int(
                    request.form.get("limit"), default=None, min_val=1, max_val=100000
                )
                limit_label = f" {limit} รายการ" if limit else " ทั้งหมด"
                ok, msg = start_background_job("fetch_pending", limit=limit, concurrency=concurrency)
                flash(
                    msg or f"เริ่มดึงเนื้อหาจากคิว{limit_label} ({concurrency} threads)",
                    "info" if ok else "warning",
                )
            elif action == "fetch_selected":
                ids = _parse_positive_int_ids(request.form.getlist("ids"))
                if not ids:
                    flash("ไม่ได้เลือกลิงก์", "warning")
                else:
                    ok, msg = start_background_job(
                        "fetch_selected", link_ids=ids, concurrency=concurrency
                    )
                    flash(
                        msg or f"เริ่มดึงข้อมูลที่เลือก {len(ids)} รายการ ({concurrency} threads)",
                        "info" if ok else "warning",
                    )
            elif action == "repair_incomplete":
                limit = _parse_positive_int(
                    request.form.get("limit"),
                    default=schedule_cfg.get("repair_limit", 50),
                    min_val=1,
                    max_val=500,
                )
                ok, msg = start_background_job("repair", limit=limit, concurrency=concurrency)
                flash(
                    msg or f"เริ่มซ่อมเรื่องไม่สมบูรณ์สูงสุด {limit} เรื่อง ({concurrency} threads)",
                    "info" if ok else "warning",
                )
            elif action == "retry_failed":
                limit = _parse_positive_int(
                    request.form.get("limit"), default=50, min_val=1, max_val=500
                )
                ok, msg = start_background_job("retry_failed", limit=limit, concurrency=concurrency)
                flash(
                    msg or f"เริ่มดึงรายการที่ล้มเหลวใหม่สูงสุด {limit} รายการ ({concurrency} threads)",
                    "info" if ok else "warning",
                )
        elif action == "reset_all":
            if request.form.get("confirm") == "DELETE":
                try:
                    reset_all_data(app)
                    invalidate_top_tags_cache()
                    flash("ล้างข้อมูลทั้งหมดเรียบร้อย ✓", "success")
                except Exception as _e:
                    db.session.rollback()
                    flash(f"เกิดข้อผิดพลาด: {_e}", "danger")
            else:
                flash("กรุณาพิมพ์ DELETE (ตัวพิมพ์ใหญ่ทั้งหมด) เพื่อยืนยัน", "danger")
        elif action == "cleanup_stuck":
            fixed = cleanup_stuck_jobs(app)
            flash(f"เคลียร์งานที่ค้างสถานะ 'running' เรียบร้อย ({fixed} รายการ)", "success")
        else:
            flash("ไม่รู้จักคำสั่งที่เลือก", "warning")
        return redirect(url_for("admin.scraper"))

    counts = _get_source_link_counts()
    manga_total = db.session.query(func.count(Manga.id)).scalar() or 0
    stats = {**counts, "manga_total": manga_total}
    incomplete_count = count_incomplete_manga()
    schedule_cfg = get_schedule_config(app)
    progress = get_progress()

    status_filter = request.args.get("status", "pending")
    if status_filter not in ("pending", "fetched", "failed", "all"):
        status_filter = "all"
    search_q = (request.args.get("q") or "").strip()[:200]
    page = max(1, request.args.get("page", 1, type=int))

    query = SourceLink.query
    if status_filter in ("pending", "fetched", "failed"):
        query = query.filter_by(status=status_filter)
    if search_q:
        like = f"%{_escape_like(search_q)}%"
        query = query.filter(
            SourceLink.title.ilike(like, escape="\\")
            | SourceLink.slug.ilike(like, escape="\\")
        )
    links_pg = query.order_by(SourceLink.discovered_at.desc()).paginate(
        page=page, per_page=50, error_out=False
    )
    logs = ScrapeLog.query.order_by(desc(ScrapeLog.started_at)).limit(15).all()
    return render_template(
        "admin/scraper.html",
        logs=logs,
        counts=counts,
        stats=stats,
        links=links_pg,
        links_pg=links_pg,
        progress=progress,
        incomplete_count=incomplete_count,
        schedule_cfg=schedule_cfg,
        status_filter=status_filter,
        q=search_q,
    )


@bp.route("/scraper/progress")
@admin_required
def scraper_progress():
    app = current_app._get_current_object()
    counts = _get_source_link_counts()
    manga_total = db.session.query(func.count(Manga.id)).scalar() or 0
    stats = {**counts, "manga_total": manga_total}
    incomplete_count = count_incomplete_manga()
    schedule_cfg = get_schedule_config(app)
    progress = dict(get_progress() or {})
    progress.setdefault("pid", None)
    progress.setdefault("current_title", "")
    progress.setdefault("recent_logs", [])
    progress.setdefault("speed_per_min", 0)
    progress.setdefault("eta_sec", None)
    progress.setdefault("cancel_requested", False)
    resp = jsonify({
        "progress": progress,
        "counts": counts,
        "stats": stats,
        "incomplete_count": incomplete_count,
        "schedule_enabled": bool(schedule_cfg.get("enabled")),
        "next_run_at": schedule_cfg.get("next_run_at"),
    })
    # Prevent any proxy / browser caching of real-time progress data
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@bp.route("/scraper/cancel", methods=["POST"])
@admin_required
def scraper_cancel():
    # Protected by global Flask-WTF CSRFProtect (accepts X-CSRFToken header for AJAX)
    payload = request.get_json(silent=True) or {}
    if payload.get("force"):
        res = force_stop_job()
        if isinstance(res, tuple):
            ok, msg = bool(res[0]), (res[1] if len(res) > 1 else "")
        else:
            ok, msg = bool(res), ""
        return jsonify({
            "status": "force_stopped" if ok else "not_running",
            "ok": ok,
            "message": msg,
        })
    request_cancel()
    return jsonify({"status": "canceling"})


# -------- Tags / Series --------
@bp.route("/tags")
@admin_required
def tags():
    rows = (
        db.session.query(Tag, func.count(Manga.id).label("cnt"))
        .outerjoin(Tag.manga)
        .group_by(Tag.id)
        .order_by(func.count(Manga.id).desc())
        .all()
    )
    return render_template("admin/tags.html", rows=rows)


@bp.route("/tags/<int:tid>/delete", methods=["POST"])
@admin_required
def tag_delete(tid):
    tag = db.get_or_404(Tag, tid)
    name = tag.name
    try:
        db.session.execute(manga_tags.delete().where(manga_tags.c.tag_id == tid))
        db.session.delete(tag)
        db.session.commit()
        invalidate_top_tags_cache()
        flash(f"ลบแท็ก '{name}' แล้ว", "success")
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("tag_delete failed: %s", e)
        flash("ลบแท็กไม่สำเร็จ", "danger")
    return redirect(url_for("admin.tags"))


@bp.route("/series")
@admin_required
def series_list():
    rows = (
        db.session.query(Series, func.count(Manga.id))
        .outerjoin(Manga, Manga.series_id == Series.id)
        .group_by(Series.id)
        .order_by(func.count(Manga.id).desc())
        .all()
    )
    return render_template("admin/series.html", rows=rows)


@bp.route("/series/<int:sid>/delete", methods=["POST"])
@admin_required
def series_delete(sid):
    s = db.get_or_404(Series, sid)
    name = s.name
    try:
        Manga.query.filter_by(series_id=sid).update(
            {Manga.series_id: None}, synchronize_session=False
        )
        db.session.delete(s)
        db.session.commit()
        flash(f"ลบซีรีส์ '{name}' แล้ว", "success")
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("series_delete failed: %s", e)
        flash("ลบซีรีส์ไม่สำเร็จ", "danger")
    return redirect(url_for("admin.series_list"))


# -------- Users --------
@bp.route("/users", methods=["GET", "POST"])
@admin_required
def users():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()[:64]
        email = (request.form.get("email") or "").strip().lower()[:128]
        password = request.form.get("password") or ""
        is_admin = bool(request.form.get("is_admin"))
        if not username or not email or not password:
            flash("กรอกข้อมูลให้ครบ", "danger")
        elif User.query.filter(
            (func.lower(User.username) == username.lower())
            | (func.lower(User.email) == email)
        ).first():
            flash("มีผู้ใช้นี้แล้ว", "danger")
        else:
            u = User(username=username, email=email, is_admin=is_admin)
            u.set_password(password)
            db.session.add(u)
            try:
                db.session.commit()
                flash("เพิ่มผู้ใช้แล้ว", "success")
            except Exception as e:
                db.session.rollback()
                current_app.logger.exception("admin create user failed: %s", e)
                flash("เพิ่มผู้ใช้ไม่สำเร็จ", "danger")
        return redirect(url_for("admin.users"))
    rows = User.query.order_by(User.id.asc()).all()
    return render_template("admin/users.html", rows=rows)


@bp.route("/users/<int:uid>/toggle-admin", methods=["POST"])
@admin_required
def user_toggle_admin(uid):
    if uid == current_user.id:
        flash("ไม่สามารถเปลี่ยนสิทธิ์แอดมินของบัญชีตัวเองได้", "danger")
    else:
        u = db.get_or_404(User, uid)
        if u.is_admin:
            admin_count = (
                db.session.query(func.count(User.id))
                .filter(User.is_admin == True)  # noqa: E712
                .scalar()
                or 0
            )
            if admin_count <= 1:
                flash("ไม่สามารถปลดแอดมินคนสุดท้ายได้", "danger")
                return redirect(url_for("admin.users"))
        u.is_admin = not bool(u.is_admin)
        try:
            db.session.commit()
            role_label = "Admin" if u.is_admin else "User"
            flash(f"เปลี่ยนสิทธิ์ {u.username} เป็น {role_label} แล้ว", "success")
        except Exception as e:
            db.session.rollback()
            current_app.logger.exception("user_toggle_admin failed: %s", e)
            flash("เปลี่ยนสิทธิ์ไม่สำเร็จ", "danger")
    return redirect(url_for("admin.users"))


@bp.route("/users/<int:uid>/delete", methods=["POST"])
@admin_required
def user_delete(uid):
    if uid == current_user.id:
        flash("ลบบัญชีตัวเองไม่ได้", "danger")
    else:
        u = db.get_or_404(User, uid)
        if u.is_admin:
            admin_count = (
                db.session.query(func.count(User.id))
                .filter(User.is_admin == True)  # noqa: E712
                .scalar()
                or 0
            )
            if admin_count <= 1:
                flash("ไม่สามารถลบแอดมินคนสุดท้ายได้", "danger")
                return redirect(url_for("admin.users"))
        try:
            Favorite.query.filter_by(user_id=uid).delete(synchronize_session=False)
            ReadingHistory.query.filter_by(user_id=uid).delete(synchronize_session=False)
            db.session.delete(u)
            db.session.commit()
            flash("ลบผู้ใช้แล้ว", "success")
        except Exception as e:
            db.session.rollback()
            current_app.logger.exception("user_delete failed: %s", e)
            flash("ลบผู้ใช้ไม่สำเร็จ", "danger")
    return redirect(url_for("admin.users"))
