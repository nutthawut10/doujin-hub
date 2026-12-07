from datetime import datetime, timedelta
from flask import Blueprint, jsonify, request, url_for
from flask_login import login_required, current_user
from sqlalchemy import desc, func, or_

from .. import build_health_payload
from ..extensions import db
from ..models import ViewLog, Manga, Page, ScrapeLog, Tag, Favorite, ReadingHistory

bp = Blueprint("api", __name__)


def _escape_like(term: str) -> str:
    """Escape SQL LIKE wildcards (%, _, \\) so user input is matched literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _admin_only():
    if not current_user.is_authenticated or not current_user.is_admin:
        return jsonify({"error": "forbidden"}), 403
    return None


@bp.route("/health")
def api_health():
    payload, status_code = build_health_payload()
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "no-store"
    return resp, status_code


@bp.route("/stats/views-daily")
@login_required
def views_daily():
    err = _admin_only()
    if err:
        return err
    days = 14
    since = datetime.utcnow() - timedelta(days=days)
    rows = (
        db.session.query(func.date(ViewLog.viewed_at).label("d"), func.count(ViewLog.id))
        .filter(ViewLog.viewed_at >= since)
        .group_by("d")
        .order_by("d")
        .all()
    )
    data = {str(r[0]): r[1] for r in rows}
    labels = []
    values = []
    today = datetime.utcnow().date()
    for i in range(days, -1, -1):
        d = today - timedelta(days=i)
        labels.append(d.isoformat())
        values.append(data.get(str(d), 0))
    resp = jsonify({"labels": labels, "values": values})
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@bp.route("/stats/top-genres")
@login_required
def top_genres():
    err = _admin_only()
    if err:
        return err
    rows = (
        db.session.query(Tag.name, func.count(Manga.id))
        .join(Tag.manga)
        .filter(Tag.type == "genre")
        .group_by(Tag.id, Tag.name)
        .order_by(func.count(Manga.id).desc())
        .limit(10)
        .all()
    )
    resp = jsonify({"labels": [r[0] for r in rows], "values": [r[1] for r in rows]})
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@bp.route("/stats/scrape-history")
@login_required
def scrape_history():
    err = _admin_only()
    if err:
        return err
    rows = (
        db.session.query(ScrapeLog.started_at, ScrapeLog.items_added, ScrapeLog.items_updated)
        .order_by(ScrapeLog.started_at.desc())
        .limit(20)
        .all()
    )
    rows = list(reversed(rows))
    resp = jsonify({
        "labels": [r[0].strftime("%m-%d %H:%M") for r in rows if r[0]],
        "added": [r[1] or 0 for r in rows if r[0]],
        "updated": [r[2] or 0 for r in rows if r[0]],
    })
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@bp.route("/favorites/<int:manga_id>", methods=["POST"])
@login_required
def toggle_favorite(manga_id):
    manga = db.session.get(Manga, manga_id)
    if not manga:
        return jsonify({"error": "manga not found"}), 404

    existing = Favorite.query.filter_by(
        user_id=current_user.id, manga_id=manga_id
    ).first()
    if existing:
        db.session.delete(existing)
        favorited = False
    else:
        if not manga.is_published and not current_user.is_admin:
            return jsonify({"error": "manga not found"}), 404
        db.session.add(Favorite(user_id=current_user.id, manga_id=manga_id))
        favorited = True

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"error": "failed to update favorite"}), 500

    count = (
        db.session.query(func.count(Favorite.id))
        .filter(Favorite.manga_id == manga_id)
        .scalar()
        or 0
    )
    return jsonify({"favorited": favorited, "count": int(count)})


@bp.route("/history/<int:manga_id>", methods=["POST"])
@login_required
def upsert_history(manga_id):
    manga = db.session.get(Manga, manga_id)
    if not manga or (not manga.is_published and not current_user.is_admin):
        return jsonify({"error": "manga not found"}), 404

    raw_json = request.get_json(silent=True)
    data = raw_json if isinstance(raw_json, dict) else {}
    raw_page = data.get("page", 1)
    if isinstance(raw_page, bool):
        page = 1
    else:
        try:
            page = int(raw_page)
        except (TypeError, ValueError):
            page = 1
    if page < 1:
        page = 1

    total_pages = manga.page_count or 0
    if total_pages <= 0:
        total_pages = (
            db.session.query(func.count(Page.id))
            .filter(Page.manga_id == manga_id)
            .scalar()
            or 0
        )
    if total_pages > 0 and page > total_pages:
        page = total_pages

    hist = ReadingHistory.query.filter_by(
        user_id=current_user.id, manga_id=manga_id
    ).first()
    if hist:
        hist.page_number = page
        hist.total_pages = total_pages
        hist.updated_at = datetime.utcnow()
    else:
        db.session.add(
            ReadingHistory(
                user_id=current_user.id,
                manga_id=manga_id,
                page_number=page,
                total_pages=total_pages,
                updated_at=datetime.utcnow(),
            )
        )

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"error": "failed to save history"}), 500

    return jsonify({"ok": True, "page": page})


@bp.route("/history/<int:manga_id>/delete", methods=["POST"])
@login_required
def delete_history(manga_id):
    try:
        ReadingHistory.query.filter_by(
            user_id=current_user.id, manga_id=manga_id
        ).delete(synchronize_session=False)
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"error": "failed to delete history"}), 500
    return jsonify({"ok": True})


@bp.route("/history/clear", methods=["POST"])
@login_required
def clear_history():
    try:
        ReadingHistory.query.filter_by(user_id=current_user.id).delete(
            synchronize_session=False
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"error": "failed to clear history"}), 500
    return jsonify({"ok": True})


@bp.route("/search")
@login_required
def quick_search():
    q = (request.args.get("q") or "").strip()[:200]
    if not q:
        return jsonify({"results": []})

    like = f"%{_escape_like(q)}%"
    items = (
        Manga.query.filter(
            Manga.is_published == True,  # noqa: E712
            or_(
                Manga.title.ilike(like, escape="\\"),
                Manga.artist.ilike(like, escape="\\"),
                Manga.parody.ilike(like, escape="\\"),
            ),
        )
        .order_by(desc(Manga.views), desc(Manga.id))
        .limit(8)
        .all()
    )
    results = [
        {
            "id": m.id,
            "slug": m.slug,
            "title": m.title,
            "cover_url": m.cover_url or "",
            "page_count": m.page_count or 0,
            "artist": m.artist or "",
            "url": url_for("main.detail", slug=m.slug),
        }
        for m in items
    ]
    return jsonify({"results": results})
