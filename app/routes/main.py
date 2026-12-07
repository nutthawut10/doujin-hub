from flask import Blueprint, render_template, request, make_response, current_app
from flask_login import current_user
from sqlalchemy import or_, desc
from sqlalchemy.orm import joinedload, selectinload

from ..models import Manga, Tag, Series

bp = Blueprint("main", __name__)


def _public_cached_response(html: str, max_age: int = 60):
    """Attach safe Cache-Control for anonymous visitors only."""
    resp = make_response(html)
    if not current_user.is_authenticated:
        resp.headers["Cache-Control"] = f"public, max-age={max_age}"
    else:
        resp.headers["Cache-Control"] = "private, no-cache"
    return resp


@bp.route("/")
def index():
    page = max(1, request.args.get("page", 1, type=int))
    sort = request.args.get("sort", "new")
    per_page = current_app.config.get("PER_PAGE", 24)
    q = Manga.query.filter_by(is_published=True)
    if sort == "popular":
        q = q.order_by(desc(Manga.views), desc(Manga.id))
    else:
        q = q.order_by(desc(Manga.created_at), desc(Manga.id))
    pagination = q.paginate(page=page, per_page=per_page, error_out=False)
    return _public_cached_response(render_template("index.html", pagination=pagination, sort=sort), max_age=60)


@bp.route("/manga/<slug>")
def detail(slug):
    manga = (
        Manga.query.options(selectinload(Manga.tags), joinedload(Manga.series))
        .filter_by(slug=slug)
        .first_or_404()
    )
    related = []
    if manga.series_id:
        related = (
            Manga.query.filter(
                Manga.series_id == manga.series_id,
                Manga.id != manga.id,
                Manga.is_published == True,  # noqa: E712
            )
            .order_by(desc(Manga.created_at))
            .limit(8)
            .all()
        )
    if len(related) < 8 and manga.tags:
        tag_ids = [t.id for t in manga.tags]
        exclude_ids = [manga.id] + [r.id for r in related]
        more = (
            Manga.query.join(Manga.tags)
            .filter(
                Tag.id.in_(tag_ids),
                ~Manga.id.in_(exclude_ids),
                Manga.is_published == True,  # noqa: E712
            )
            .distinct()
            .order_by(desc(Manga.created_at))
            .limit(8 - len(related))
            .all()
        )
        related.extend(more)
    return _public_cached_response(render_template("detail.html", manga=manga, related=related), max_age=60)


@bp.route("/search")
def search():
    q = (request.args.get("q") or "").strip()
    page = max(1, request.args.get("page", 1, type=int))
    per_page = current_app.config.get("PER_PAGE", 24)
    query = Manga.query.filter_by(is_published=True)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Manga.title.ilike(like), Manga.artist.ilike(like), Manga.parody.ilike(like)))
    pagination = query.order_by(desc(Manga.created_at)).paginate(page=page, per_page=per_page, error_out=False)
    return render_template("search.html", q=q, pagination=pagination)


@bp.route("/genre/<slug>")
def genre(slug):
    tag = Tag.query.filter_by(type="genre", slug=slug).first_or_404()
    page = max(1, request.args.get("page", 1, type=int))
    per_page = current_app.config.get("PER_PAGE", 24)
    pagination = (
        Manga.query.join(Manga.tags)
        .filter(Tag.id == tag.id, Manga.is_published == True)  # noqa: E712
        .order_by(desc(Manga.created_at))
        .paginate(page=page, per_page=per_page, error_out=False)
    )
    return _public_cached_response(
        render_template("tag.html", tag=tag, pagination=pagination, kind="genre"),
        max_age=60,
    )


@bp.route("/artist/<slug>")
def artist(slug):
    tag = Tag.query.filter_by(type="artist", slug=slug).first_or_404()
    page = max(1, request.args.get("page", 1, type=int))
    per_page = current_app.config.get("PER_PAGE", 24)
    pagination = (
        Manga.query.join(Manga.tags)
        .filter(Tag.id == tag.id, Manga.is_published == True)  # noqa: E712
        .order_by(desc(Manga.created_at))
        .paginate(page=page, per_page=per_page, error_out=False)
    )
    return _public_cached_response(
        render_template("tag.html", tag=tag, pagination=pagination, kind="artist"),
        max_age=60,
    )


@bp.route("/series/<slug>")
def series(slug):
    s = Series.query.filter_by(slug=slug).first_or_404()
    page = max(1, request.args.get("page", 1, type=int))
    per_page = current_app.config.get("PER_PAGE", 24)
    pagination = (
        Manga.query.filter_by(series_id=s.id, is_published=True)
        .order_by(desc(Manga.created_at))
        .paginate(page=page, per_page=per_page, error_out=False)
    )
    return _public_cached_response(
        render_template("series.html", series=s, pagination=pagination),
        max_age=60,
    )


@bp.route("/genres")
def all_genres():
    tags = Tag.query.filter_by(type="genre").order_by(Tag.name.asc()).all()
    return _public_cached_response(render_template("genres.html", tags=tags), max_age=300)
