from datetime import datetime
from flask import Blueprint, render_template, request, abort

from ..extensions import db
from ..models import Manga, ViewLog

bp = Blueprint("reader", __name__)


@bp.route("/<slug>")
@bp.route("/<slug>/<int:page_num>")
def read(slug, page_num=1):
    manga = Manga.query.filter_by(slug=slug, is_published=True).first_or_404()
    pages = manga.pages.all()
    if not pages:
        abort(404)
    if page_num < 1 or page_num > len(pages):
        abort(404)

    # log view (only on first page to avoid spam)
    if page_num == 1:
        manga.views = (manga.views or 0) + 1
        db.session.add(ViewLog(
            manga_id=manga.id,
            ip=request.headers.get("X-Forwarded-For", request.remote_addr),
            user_agent=(request.user_agent.string or "")[:255],
        ))
        db.session.commit()

    return render_template("reader.html", manga=manga, pages=pages, current=page_num)
