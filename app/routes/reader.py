from datetime import datetime
from flask import Blueprint, render_template, request, abort
from flask_login import current_user
from sqlalchemy import func

from ..extensions import db
from ..models import Manga, Page, ViewLog, Favorite, ReadingHistory

bp = Blueprint("reader", __name__)


@bp.route("/<slug>")
@bp.route("/<slug>/<int:page_num>")
def read(slug, page_num=1):
    manga = Manga.query.filter_by(slug=slug).first_or_404()
    if not manga.is_published and not (current_user.is_authenticated and current_user.is_admin):
        abort(404)
    pages = (
        Page.query.filter_by(manga_id=manga.id)
        .order_by(Page.page_number.asc())
        .all()
    )
    if not pages:
        abort(404)
    if page_num < 1 or page_num > len(pages):
        abort(404)

    # Log view (only on first page to avoid spam; atomic increment for multi-worker safety)
    if page_num == 1:
        try:
            Manga.query.filter_by(id=manga.id).update(
                {Manga.views: func.coalesce(Manga.views, 0) + 1},
                synchronize_session=False,
            )
            client_ip = (request.remote_addr or "")[:64]
            db.session.add(
                ViewLog(
                    manga_id=manga.id,
                    ip=client_ip,
                    user_agent=(request.user_agent.string or "")[:255],
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

    is_favorited = False
    last_page = None
    if current_user.is_authenticated:
        is_favorited = (
            db.session.query(Favorite.id)
            .filter_by(user_id=current_user.id, manga_id=manga.id)
            .first()
            is not None
        )
        try:
            hist = ReadingHistory.query.filter_by(
                user_id=current_user.id, manga_id=manga.id
            ).first()
            if hist:
                last_page = hist.page_number
                hist.page_number = page_num or 1
                hist.total_pages = len(pages)
                hist.updated_at = datetime.utcnow()
            else:
                db.session.add(
                    ReadingHistory(
                        user_id=current_user.id,
                        manga_id=manga.id,
                        page_number=page_num or 1,
                        total_pages=len(pages),
                        updated_at=datetime.utcnow(),
                    )
                )
            db.session.commit()
        except Exception:
            db.session.rollback()

    return render_template(
        "reader.html",
        manga=manga,
        pages=pages,
        current=page_num,
        is_favorited=is_favorited,
        last_page=last_page,
    )
