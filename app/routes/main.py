import random
from flask import Blueprint, g, render_template, request, make_response, current_app, redirect, url_for, abort
from flask_login import current_user, login_required
from sqlalchemy import or_, desc, func
from sqlalchemy.orm import joinedload, selectinload

from ..extensions import db
from ..models import Manga, Tag, Series, Favorite, ReadingHistory

bp = Blueprint("main", __name__)


def _escape_like(term: str) -> str:
    """Escape SQL LIKE wildcards (%, _, \\) so user input is matched literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _public_cached_response(html: str, max_age: int = 300):
    """Attach safe Cache-Control headers."""
    resp = make_response(html)
    if not current_user.is_authenticated:
        resp.headers["Cache-Control"] = f"public, max-age={max_age}"
        resp.vary.add("Cookie")
    else:
        resp.headers["Cache-Control"] = "private, no-store"
    return resp


def _get_favorite_ids():
    """Return set of manga IDs favorited by current_user (cached per request)."""
    fav_ids = getattr(g, "_favorite_ids", None)
    if fav_ids is not None:
        return fav_ids
    if not current_user.is_authenticated:
        g._favorite_ids = set()
        return g._favorite_ids
    rows = (
        db.session.query(Favorite.manga_id)
        .filter(Favorite.user_id == current_user.id)
        .all()
    )
    g._favorite_ids = {r[0] for r in rows}
    return g._favorite_ids


@bp.route("/")
def index():
    page = max(1, request.args.get("page", 1, type=int))
    sort = request.args.get("sort", "new")
    if sort not in ("new", "popular"):
        sort = "new"
    per_page = current_app.config.get("PER_PAGE", 24)
    q = Manga.query.filter_by(is_published=True)
    if sort == "popular":
        q = q.order_by(desc(Manga.views), desc(Manga.id))
    else:
        q = q.order_by(desc(Manga.created_at), desc(Manga.id))
    pagination = q.paginate(page=page, per_page=per_page, error_out=False)

    continue_reading = []
    if current_user.is_authenticated and page == 1:
        continue_reading = (
            ReadingHistory.query.options(joinedload(ReadingHistory.manga))
            .join(Manga, ReadingHistory.manga_id == Manga.id)
            .filter(
                ReadingHistory.user_id == current_user.id,
                Manga.is_published == True,  # noqa: E712
            )
            .order_by(desc(ReadingHistory.updated_at))
            .limit(8)
            .all()
        )
    favorite_ids = _get_favorite_ids()
    return _public_cached_response(
        render_template(
            "index.html",
            pagination=pagination,
            sort=sort,
            continue_reading=continue_reading,
            favorite_ids=favorite_ids,
        ),
        max_age=300,
    )


@bp.route("/manga/<slug>")
def detail(slug):
    manga = (
        Manga.query.options(selectinload(Manga.tags), joinedload(Manga.series))
        .filter_by(slug=slug)
        .first_or_404()
    )
    if not manga.is_published and not (current_user.is_authenticated and current_user.is_admin):
        abort(404)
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
    is_favorited = False
    last_page = None
    preview_pages = []
    if current_user.is_authenticated:
        is_favorited = manga.id in _get_favorite_ids()
        hist = ReadingHistory.query.filter_by(
            user_id=current_user.id, manga_id=manga.id
        ).first()
        if hist and hist.page_number:
            last_page = hist.page_number
        preview_pages = manga.pages.limit(16).all()

    return _public_cached_response(
        render_template(
            "detail.html",
            manga=manga,
            related=related,
            is_favorited=is_favorited,
            last_page=last_page,
            preview_pages=preview_pages,
        ),
        max_age=300,
    )


@bp.route("/search")
def search():
    q = (request.args.get("q") or "").strip()[:200]
    page = max(1, request.args.get("page", 1, type=int))
    per_page = current_app.config.get("PER_PAGE", 24)
    query = Manga.query.filter_by(is_published=True)
    if q:
        like = f"%{_escape_like(q)}%"
        query = query.filter(
            or_(
                Manga.title.ilike(like, escape="\\"),
                Manga.artist.ilike(like, escape="\\"),
                Manga.parody.ilike(like, escape="\\"),
            )
        )
    pagination = query.order_by(desc(Manga.created_at), desc(Manga.id)).paginate(
        page=page, per_page=per_page, error_out=False
    )
    return _public_cached_response(
        render_template("search.html", q=q, pagination=pagination),
        max_age=300,
    )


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
        max_age=300,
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
        max_age=300,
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
        max_age=300,
    )


@bp.route("/genres")
def all_genres():
    tags = Tag.query.filter_by(type="genre").order_by(Tag.name.asc()).all()
    return _public_cached_response(render_template("genres.html", tags=tags), max_age=300)


@bp.route("/favorites")
@login_required
def favorites():
    page = max(1, request.args.get("page", 1, type=int))
    per_page = current_app.config.get("PER_PAGE", 24)
    pagination = (
        Manga.query.join(Favorite, Favorite.manga_id == Manga.id)
        .filter(
            Favorite.user_id == current_user.id,
            Manga.is_published == True,  # noqa: E712
        )
        .order_by(desc(Favorite.created_at), desc(Favorite.id))
        .paginate(page=page, per_page=per_page, error_out=False)
    )
    favorite_ids = _get_favorite_ids()
    return render_template("favorites.html", pagination=pagination, favorite_ids=favorite_ids)


@bp.route("/history")
@login_required
def history():
    items = (
        ReadingHistory.query.options(joinedload(ReadingHistory.manga))
        .join(Manga, ReadingHistory.manga_id == Manga.id)
        .filter(
            ReadingHistory.user_id == current_user.id,
            Manga.is_published == True,  # noqa: E712
        )
        .order_by(desc(ReadingHistory.updated_at))
        .limit(60)
        .all()
    )
    return render_template("history.html", items=items)


@bp.route("/random")
@login_required
def random_manga():
    total = (
        db.session.query(func.count(Manga.id))
        .filter(Manga.is_published == True)  # noqa: E712
        .scalar()
        or 0
    )
    if total == 0:
        return redirect(url_for("main.index"))
    offset = random.randrange(total)
    m = (
        Manga.query.filter_by(is_published=True)
        .order_by(Manga.id.asc())
        .offset(offset)
        .limit(1)
        .first()
    )
    if not m:
        return redirect(url_for("main.index"))
    return redirect(url_for("main.detail", slug=m.slug))
