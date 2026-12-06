from flask import Blueprint, render_template, request, abort
from sqlalchemy import or_, desc

from ..extensions import db
from ..models import Manga, Tag, Series

bp = Blueprint("main", __name__)


@bp.route("/")
def index():
    page = request.args.get("page", 1, type=int)
    sort = request.args.get("sort", "new")
    q = Manga.query.filter_by(is_published=True)
    if sort == "popular":
        q = q.order_by(desc(Manga.views))
    else:
        q = q.order_by(desc(Manga.created_at))
    pagination = q.paginate(page=page, per_page=24, error_out=False)
    return render_template("index.html", pagination=pagination, sort=sort)


@bp.route("/manga/<slug>")
def detail(slug):
    manga = Manga.query.filter_by(slug=slug).first_or_404()
    related = []
    if manga.series_id:
        related = Manga.query.filter(Manga.series_id == manga.series_id, Manga.id != manga.id).limit(8).all()
    if len(related) < 8 and manga.tags:
        tag_ids = [t.id for t in manga.tags]
        more = (
            Manga.query.join(Manga.tags)
            .filter(Tag.id.in_(tag_ids), Manga.id != manga.id)
            .distinct()
            .limit(8 - len(related))
            .all()
        )
        related.extend(more)
    return render_template("detail.html", manga=manga, related=related)


@bp.route("/search")
def search():
    q = (request.args.get("q") or "").strip()
    page = request.args.get("page", 1, type=int)
    query = Manga.query.filter_by(is_published=True)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Manga.title.ilike(like), Manga.artist.ilike(like), Manga.parody.ilike(like)))
    pagination = query.order_by(desc(Manga.created_at)).paginate(page=page, per_page=24, error_out=False)
    return render_template("search.html", q=q, pagination=pagination)


@bp.route("/genre/<slug>")
def genre(slug):
    tag = Tag.query.filter_by(type="genre", slug=slug).first_or_404()
    page = request.args.get("page", 1, type=int)
    pagination = (
        Manga.query.join(Manga.tags)
        .filter(Tag.id == tag.id, Manga.is_published == True)  # noqa: E712
        .order_by(desc(Manga.created_at))
        .paginate(page=page, per_page=24, error_out=False)
    )
    return render_template("tag.html", tag=tag, pagination=pagination, kind="genre")


@bp.route("/artist/<slug>")
def artist(slug):
    tag = Tag.query.filter_by(type="artist", slug=slug).first_or_404()
    page = request.args.get("page", 1, type=int)
    pagination = (
        Manga.query.join(Manga.tags)
        .filter(Tag.id == tag.id, Manga.is_published == True)  # noqa: E712
        .order_by(desc(Manga.created_at))
        .paginate(page=page, per_page=24, error_out=False)
    )
    return render_template("tag.html", tag=tag, pagination=pagination, kind="artist")


@bp.route("/series/<slug>")
def series(slug):
    s = Series.query.filter_by(slug=slug).first_or_404()
    page = request.args.get("page", 1, type=int)
    pagination = (
        Manga.query.filter_by(series_id=s.id, is_published=True)
        .order_by(desc(Manga.created_at))
        .paginate(page=page, per_page=24, error_out=False)
    )
    return render_template("series.html", series=s, pagination=pagination)


@bp.route("/genres")
def all_genres():
    tags = Tag.query.filter_by(type="genre").order_by(Tag.name.asc()).all()
    return render_template("genres.html", tags=tags)
