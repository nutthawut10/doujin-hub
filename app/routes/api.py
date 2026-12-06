from datetime import datetime, timedelta
from flask import Blueprint, jsonify
from flask_login import login_required, current_user
from sqlalchemy import func

from ..extensions import db
from ..models import ViewLog, Manga, ScrapeLog, Tag

bp = Blueprint("api", __name__)


def _admin_only():
    if not current_user.is_authenticated or not current_user.is_admin:
        return jsonify({"error": "forbidden"}), 403
    return None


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
    for i in range(days, -1, -1):
        d = (datetime.utcnow() - timedelta(days=i)).date()
        labels.append(d.isoformat())
        values.append(data.get(str(d), 0))
    return jsonify({"labels": labels, "values": values})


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
        .group_by(Tag.id)
        .order_by(func.count(Manga.id).desc())
        .limit(10)
        .all()
    )
    return jsonify({"labels": [r[0] for r in rows], "values": [r[1] for r in rows]})


@bp.route("/stats/scrape-history")
@login_required
def scrape_history():
    err = _admin_only()
    if err:
        return err
    rows = ScrapeLog.query.order_by(ScrapeLog.started_at.desc()).limit(20).all()
    rows = list(reversed(rows))
    return jsonify({
        "labels": [r.started_at.strftime("%m-%d %H:%M") for r in rows],
        "added": [r.items_added for r in rows],
        "updated": [r.items_updated for r in rows],
    })
