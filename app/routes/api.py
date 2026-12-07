from datetime import datetime, timedelta
from flask import Blueprint, jsonify
from flask_login import login_required, current_user
from sqlalchemy import func

from .. import build_health_payload
from ..extensions import db
from ..models import ViewLog, Manga, ScrapeLog, Tag

bp = Blueprint("api", __name__)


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
    resp.headers["Cache-Control"] = "private, max-age=30"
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
    resp.headers["Cache-Control"] = "private, max-age=30"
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
        "added": [r[1] for r in rows if r[0]],
        "updated": [r[2] for r in rows if r[0]],
    })
    resp.headers["Cache-Control"] = "private, max-age=30"
    return resp
