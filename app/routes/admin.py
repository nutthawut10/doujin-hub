import os
import threading
from functools import wraps
from urllib.parse import urlparse

from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, current_app, abort, jsonify)
from flask_login import login_required, current_user
from sqlalchemy import desc, func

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
    run_scrape,
    crawl_all_links,
    fetch_links,
    get_progress,
    set_progress,
    cancel_scrape,
    cleanup_stuck_jobs,
    create_http_session,
)

bp = Blueprint("admin", __name__)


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
    page = request.args.get("page", 1, type=int)
    q = (request.args.get("q") or "").strip()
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
        query = query.filter(Manga.title.ilike(f"%{q}%"))

    sort_map = {
        "newest_db":   desc(Manga.created_at),
        "oldest_db":   Manga.created_at,
        "newest_site": desc(Manga.posted_at),
        "oldest_site": Manga.posted_at,
        "views":       desc(Manga.views),
        "pages":       desc(Manga.page_count),
    }
    query = query.order_by(sort_map.get(sort, desc(Manga.created_at)))
    pagination = query.paginate(page=page, per_page=25, error_out=False)
    return render_template("admin/manga.html", pagination=pagination, q=q, sort=sort, status=status)


@bp.route("/manga/bulk", methods=["POST"])
@admin_required
def manga_bulk():
    action = (request.form.get("action") or "").strip()
    ids = [int(x) for x in request.form.getlist("ids") if str(x).isdigit()]
    if not ids:
        flash("ไม่ได้เลือกรายการใด ๆ", "warning")
        return redirect(url_for("admin.manga_list"))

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

    return redirect(url_for("admin.manga_list"))


@bp.route("/manga/<int:mid>/edit", methods=["GET", "POST"])
@admin_required
def manga_edit(mid):
    m = Manga.query.get_or_404(mid)
    if request.method == "POST":
        m.title = request.form.get("title", m.title).strip() or m.title
        m.description = request.form.get("description", "")
        m.artist = request.form.get("artist", "")
        m.parody = request.form.get("parody", "")
        m.is_published = bool(request.form.get("is_published"))
        db.session.commit()
        flash("บันทึกแล้ว", "success")
        return redirect(url_for("admin.manga_edit", mid=mid))
    return render_template("admin/manga_edit.html", m=m)


@bp.route("/manga/<int:mid>/delete", methods=["POST"])
@admin_required
def manga_delete(mid):
    m = Manga.query.get_or_404(mid)
    SourceLink.query.filter_by(manga_id=mid).update(
        {SourceLink.manga_id: None}, synchronize_session=False
    )
    ViewLog.query.filter_by(manga_id=mid).delete(synchronize_session=False)
    Favorite.query.filter_by(manga_id=mid).delete(synchronize_session=False)
    ReadingHistory.query.filter_by(manga_id=mid).delete(synchronize_session=False)
    db.session.execute(manga_tags.delete().where(manga_tags.c.manga_id == mid))
    db.session.delete(m)
    db.session.commit()
    flash("ลบเรื่องเรียบร้อย", "success")
    return redirect(url_for("admin.manga_list"))


@bp.route("/manga/<int:mid>/cache", methods=["POST"])
@admin_required
def manga_cache(mid):
    """Download all images locally using a pooled retry-enabled HTTP session."""
    m = Manga.query.get_or_404(mid)
    folder = os.path.join(current_app.config["UPLOAD_FOLDER"], m.slug)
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
                ext = os.path.splitext(urlparse(p.image_url).path)[1] or ".jpg"
                fname = f"{p.page_number:04d}{ext}"
                fpath = os.path.join(folder, fname)
                if not os.path.exists(fpath):
                    r = session.get(p.image_url, timeout=(10, 30))
                    if r.status_code == 200:
                        with open(fpath, "wb") as f:
                            f.write(r.content)
                    else:
                        continue
                p.local_path = f"uploads/{m.slug}/{fname}"
                ok += 1
            except Exception as e:
                current_app.logger.warning("cache fail: %s", e)
    finally:
        session.close()

    m.is_cached = ok > 0 and ok == total_pages
    db.session.commit()
    flash(f"แคชรูปแล้ว {ok}/{total_pages}", "success")
    return redirect(url_for("admin.manga_edit", mid=mid))


# -------- Scraper control --------
@bp.route("/scraper", methods=["GET", "POST"])
@admin_required
def scraper():
    app = current_app._get_current_object()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "quick":
            try:
                pages = max(1, min(50, int(request.form.get("pages", 2))))
            except (TypeError, ValueError):
                pages = 2
            threading.Thread(
                target=run_scrape,
                args=(app,),
                kwargs={"max_pages": pages},
                daemon=True,
            ).start()
            flash(f"เริ่มดึงข้อมูลล่าสุด {pages} หน้า (เบื้องหลัง)", "info")
        elif action == "crawl_links":
            mp = request.form.get("max_pages", "").strip()
            max_pages = int(mp) if mp.isdigit() and int(mp) > 0 else None
            stop_when = bool(request.form.get("stop_when_no_new"))
            threading.Thread(
                target=crawl_all_links,
                args=(app,),
                kwargs={"max_pages": max_pages, "stop_when_no_new": stop_when},
                daemon=True,
            ).start()
            flash(f"เริ่มดึงลิงก์ทั้งเว็บ (max_pages={max_pages or 'unlimited'}, stop_when_no_new={stop_when})", "info")
        elif action == "fetch_pending":
            limit_str = request.form.get("limit", "").strip()
            limit = int(limit_str) if limit_str and limit_str.isdigit() and int(limit_str) > 0 else None
            msg = f" {limit} รายการ" if limit else " ทั้งหมด"
            threading.Thread(
                target=fetch_links,
                args=(app,),
                kwargs={"link_ids": None, "limit": limit},
                daemon=True,
            ).start()
            flash(f"เริ่มดึงข้อมูลจากลิงก์ค้าง{msg}", "info")
        elif action == "fetch_selected":
            ids = [int(x) for x in request.form.getlist("ids") if x.isdigit()]
            if not ids:
                flash("ไม่ได้เลือกลิงก์", "warning")
            else:
                threading.Thread(
                    target=fetch_links,
                    args=(app,),
                    kwargs={"link_ids": ids, "limit": None},
                    daemon=True,
                ).start()
                flash(f"เริ่มดึงข้อมูลที่เลือก {len(ids)} รายการ", "info")
        elif action == "reset_all":
            if request.form.get("confirm") == "DELETE":
                from sqlalchemy import text as _text
                try:
                    set_progress(is_running=False)
                    db.session.execute(_text("SET FOREIGN_KEY_CHECKS=0"))
                    for _t in ["favorites", "reading_history", "view_logs", "manga_tags", "pages", "manga",
                               "source_links", "tags", "series", "scrape_logs"]:
                        db.session.execute(_text(f"TRUNCATE TABLE `{_t}`"))
                    db.session.execute(_text("SET FOREIGN_KEY_CHECKS=1"))
                    db.session.commit()
                    flash("ล้างข้อมูลทั้งหมดเรียบร้อย ✓", "success")
                except Exception as _e:
                    db.session.rollback()
                    flash(f"เกิดข้อผิดพลาด: {_e}", "danger")
            else:
                flash("กรุณาพิมพ์ DELETE (ตัวพิมพ์ใหญ่ทั้งหมด) เพื่อยืนยัน", "danger")
        elif action == "cleanup_stuck":
            fixed = cleanup_stuck_jobs(app)
            flash(f"เคลียร์งานที่ค้างสถานะ 'running' เรียบร้อย ({fixed} รายการ)", "success")
        return redirect(url_for("admin.scraper"))

    counts = _get_source_link_counts()
    status_filter = request.args.get("status", "pending")
    page = request.args.get("page", 1, type=int)
    q = SourceLink.query
    if status_filter in ("pending", "fetched", "failed"):
        q = q.filter_by(status=status_filter)
    links_pg = q.order_by(SourceLink.discovered_at.desc()).paginate(
        page=page, per_page=50, error_out=False
    )
    logs = ScrapeLog.query.order_by(desc(ScrapeLog.started_at)).limit(15).all()
    return render_template(
        "admin/scraper.html",
        logs=logs,
        counts=counts,
        links_pg=links_pg,
        status_filter=status_filter,
    )


@bp.route("/scraper/progress")
@admin_required
def scraper_progress():
    counts = _get_source_link_counts()
    resp = jsonify({
        "progress": get_progress(),
        "counts": counts,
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
    cancel_scrape()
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
    tag = Tag.query.get_or_404(tid)
    name = tag.name
    db.session.execute(manga_tags.delete().where(manga_tags.c.tag_id == tid))
    db.session.delete(tag)
    db.session.commit()
    flash(f"ลบแท็ก '{name}' แล้ว", "success")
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
    s = Series.query.get_or_404(sid)
    name = s.name
    Manga.query.filter_by(series_id=sid).update(
        {Manga.series_id: None}, synchronize_session=False
    )
    db.session.delete(s)
    db.session.commit()
    flash(f"ลบซีรีส์ '{name}' แล้ว", "success")
    return redirect(url_for("admin.series_list"))


# -------- Users --------
@bp.route("/users", methods=["GET", "POST"])
@admin_required
def users():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        is_admin = bool(request.form.get("is_admin"))
        if not username or not email or not password:
            flash("กรอกข้อมูลให้ครบ", "danger")
        elif User.query.filter((User.username == username) | (User.email == email)).first():
            flash("มีผู้ใช้นี้แล้ว", "danger")
        else:
            u = User(username=username, email=email, is_admin=is_admin)
            u.set_password(password)
            db.session.add(u)
            db.session.commit()
            flash("เพิ่มผู้ใช้แล้ว", "success")
        return redirect(url_for("admin.users"))
    rows = User.query.order_by(User.id.asc()).all()
    return render_template("admin/users.html", rows=rows)


@bp.route("/users/<int:uid>/toggle-admin", methods=["POST"])
@admin_required
def user_toggle_admin(uid):
    if uid == current_user.id:
        flash("ไม่สามารถเปลี่ยนสิทธิ์แอดมินของบัญชีตัวเองได้", "danger")
    else:
        u = User.query.get_or_404(uid)
        u.is_admin = not bool(u.is_admin)
        db.session.commit()
        role_label = "Admin" if u.is_admin else "User"
        flash(f"เปลี่ยนสิทธิ์ {u.username} เป็น {role_label} แล้ว", "success")
    return redirect(url_for("admin.users"))


@bp.route("/users/<int:uid>/delete", methods=["POST"])
@admin_required
def user_delete(uid):
    if uid == current_user.id:
        flash("ลบบัญชีตัวเองไม่ได้", "danger")
    else:
        u = User.query.get_or_404(uid)
        Favorite.query.filter_by(user_id=uid).delete(synchronize_session=False)
        ReadingHistory.query.filter_by(user_id=uid).delete(synchronize_session=False)
        db.session.delete(u)
        db.session.commit()
        flash("ลบผู้ใช้แล้ว", "success")
    return redirect(url_for("admin.users"))
