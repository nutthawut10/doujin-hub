import math
import time
from datetime import datetime, timezone
from email.utils import format_datetime
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

from flask import Blueprint, Response, abort, current_app, jsonify
from sqlalchemy import desc, func
from sqlalchemy.orm import selectinload

from ..extensions import db
from ..models import Manga, Series, Tag, manga_tags

bp = Blueprint("seo", __name__)

_SEO_CACHE: dict[str, tuple[float, object]] = {}
_SEO_CACHE_TTL = 600.0  # 10 minutes
_SITEMAP_SHARD_SIZE = 5000

_AI_AND_SEARCH_BOTS = (
    "Googlebot",
    "Bingbot",
    "GPTBot",
    "OAI-SearchBot",
    "ChatGPT-User",
    "ClaudeBot",
    "Claude-Web",
    "anthropic-ai",
    "PerplexityBot",
    "Google-Extended",
    "Applebot-Extended",
    "DuckAssistBot",
)

_DISALLOW_PATHS = (
    "/admin/",
    "/auth/",
    "/api/",
    "/read/",
    "/favorites",
    "/history",
)


def invalidate_seo_cache():
    """Clear all in-memory SEO/LLM discovery caches."""
    _SEO_CACHE.clear()


def _site_url() -> str:
    return (current_app.config.get("SITE_URL") or "https://anime.nutthawut.dev").rstrip("/")


def _cache_get(key: str):
    entry = _SEO_CACHE.get(key)
    if entry is None:
        return None
    ts, val = entry
    if time.monotonic() - ts > _SEO_CACHE_TTL:
        _SEO_CACHE.pop(key, None)
        return None
    return val


def _cache_set(key: str, val):
    _SEO_CACHE[key] = (time.monotonic(), val)
    return val


def _iso_utc(dt: datetime | None) -> str:
    if dt is None:
        dt = datetime.now(timezone.utc)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _rfc2822_utc(dt: datetime | None) -> str:
    if dt is None:
        dt = datetime.now(timezone.utc)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return format_datetime(dt, usegmt=True)


def _slug_url(base: str, prefix: str, slug: str) -> str:
    return f"{base}{prefix}{quote(slug or '', safe='')}"


def _xml_response(xml_body: str, mimetype: str = "application/xml; charset=utf-8") -> Response:
    resp = Response(xml_body, status=200, mimetype=mimetype)
    resp.headers["Content-Type"] = mimetype
    return resp


def _text_response(text_body: str) -> Response:
    resp = Response(text_body, status=200, mimetype="text/plain; charset=utf-8")
    resp.headers["Content-Type"] = "text/plain; charset=utf-8"
    return resp


def _live_counts() -> dict[str, int]:
    manga_count = int(
        db.session.query(func.count(Manga.id))
        .filter(Manga.is_published == True)  # noqa: E712
        .scalar()
        or 0
    )
    genre_count = int(
        db.session.query(func.count(Tag.id))
        .filter(Tag.type == "genre")
        .scalar()
        or 0
    )
    artist_count = int(
        db.session.query(func.count(Tag.id))
        .filter(Tag.type == "artist")
        .scalar()
        or 0
    )
    series_count = int(db.session.query(func.count(Series.id)).scalar() or 0)
    return {
        "manga_count": manga_count,
        "genre_count": genre_count,
        "artist_count": artist_count,
        "series_count": series_count,
    }


def _latest_manga_timestamp() -> datetime:
    latest = (
        db.session.query(func.max(func.coalesce(Manga.posted_at, Manga.created_at)))
        .filter(Manga.is_published == True)  # noqa: E712
        .scalar()
    )
    return latest or datetime.now(timezone.utc)


def _format_manga_entry(base: str, manga: Manga, include_views: bool = False) -> str:
    url = _slug_url(base, "/manga/", manga.slug)
    genres = [t.name for t in manga.tags if t.type == "genre"]
    parts = []
    if manga.artist:
        parts.append(f"ศิลปิน/Artist: {manga.artist}")
    if manga.parody:
        parts.append(f"ซีรีส์/Series: {manga.parody}")
    if manga.page_count:
        parts.append(f"{manga.page_count} หน้า/pages")
    if include_views and manga.views:
        parts.append(f"{manga.views} views")
    if genres:
        parts.append("หมวดหมู่/Genres: " + ", ".join(genres[:8]))
    meta = f" — {' | '.join(parts)}" if parts else ""
    return f"- [{manga.title}]({url}){meta}"


@bp.route("/robots.txt")
def robots_txt():
    base = _site_url()
    lines = [
        "# DoujinHub robots.txt — Search & AI/LLM Discovery Policy",
        f"# LLM discovery: {base}/llms.txt",
        f"# Full LLM index: {base}/llms-full.txt",
        "",
        "User-agent: *",
        "Allow: /",
    ]
    for path in _DISALLOW_PATHS:
        lines.append(f"Disallow: {path}")

    for bot in _AI_AND_SEARCH_BOTS:
        lines.append("")
        lines.append(f"User-agent: {bot}")
        lines.append("Allow: /")
        for path in _DISALLOW_PATHS:
            lines.append(f"Disallow: {path}")

    lines.append("")
    lines.append(f"Sitemap: {base}/sitemap.xml")
    lines.append(f"# LLM discovery: {base}/llms.txt")
    lines.append("")
    return _text_response("\n".join(lines))


@bp.route("/sitemap.xml")
def sitemap_index():
    base = _site_url()
    cache_key = f"sitemap_index:{base}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return _xml_response(cached)

    total = int(
        db.session.query(func.count(Manga.id))
        .filter(Manga.is_published == True)  # noqa: E712
        .scalar()
        or 0
    )
    shards = max(1, math.ceil(total / _SITEMAP_SHARD_SIZE))
    lastmod = _iso_utc(_latest_manga_timestamp())

    entries = [
        f"  <sitemap><loc>{xml_escape(base + '/sitemap-static.xml')}</loc><lastmod>{lastmod}</lastmod></sitemap>",
        f"  <sitemap><loc>{xml_escape(base + '/sitemap-taxonomies.xml')}</loc><lastmod>{lastmod}</lastmod></sitemap>",
    ]
    for idx in range(1, shards + 1):
        loc = f"{base}/sitemap-manga-{idx}.xml"
        entries.append(
            f"  <sitemap><loc>{xml_escape(loc)}</loc><lastmod>{lastmod}</lastmod></sitemap>"
        )

    xml_body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(entries)
        + "\n</sitemapindex>\n"
    )
    return _xml_response(_cache_set(cache_key, xml_body))


@bp.route("/sitemap-static.xml")
def sitemap_static():
    base = _site_url()
    cache_key = f"sitemap_static:{base}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return _xml_response(cached)

    lastmod = _iso_utc(_latest_manga_timestamp())
    static_urls = (
        (f"{base}/", "hourly", "1.0"),
        (f"{base}/genres", "daily", "0.8"),
    )
    entries = []
    for loc, changefreq, priority in static_urls:
        entries.append(
            "  <url>"
            f"<loc>{xml_escape(loc)}</loc>"
            f"<lastmod>{lastmod}</lastmod>"
            f"<changefreq>{changefreq}</changefreq>"
            f"<priority>{priority}</priority>"
            "</url>"
        )

    xml_body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(entries)
        + "\n</urlset>\n"
    )
    return _xml_response(_cache_set(cache_key, xml_body))


@bp.route("/sitemap-taxonomies.xml")
def sitemap_taxonomies():
    base = _site_url()
    cache_key = f"sitemap_taxonomies:{base}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return _xml_response(cached)

    entries = []

    genres = (
        db.session.query(Tag.slug, Tag.created_at)
        .filter(Tag.type == "genre")
        .order_by(Tag.id.asc())
        .all()
    )
    for slug, created_at in genres:
        loc = _slug_url(base, "/genre/", slug)
        entries.append(
            "  <url>"
            f"<loc>{xml_escape(loc)}</loc>"
            f"<lastmod>{_iso_utc(created_at)}</lastmod>"
            "<changefreq>daily</changefreq>"
            "<priority>0.8</priority>"
            "</url>"
        )

    artists = (
        db.session.query(Tag.slug, Tag.created_at)
        .filter(Tag.type == "artist")
        .order_by(Tag.id.asc())
        .all()
    )
    for slug, created_at in artists:
        loc = _slug_url(base, "/artist/", slug)
        entries.append(
            "  <url>"
            f"<loc>{xml_escape(loc)}</loc>"
            f"<lastmod>{_iso_utc(created_at)}</lastmod>"
            "<changefreq>weekly</changefreq>"
            "<priority>0.6</priority>"
            "</url>"
        )

    series_rows = (
        db.session.query(Series.slug, Series.created_at)
        .order_by(Series.id.asc())
        .all()
    )
    for slug, created_at in series_rows:
        loc = _slug_url(base, "/series/", slug)
        entries.append(
            "  <url>"
            f"<loc>{xml_escape(loc)}</loc>"
            f"<lastmod>{_iso_utc(created_at)}</lastmod>"
            "<changefreq>daily</changefreq>"
            "<priority>0.7</priority>"
            "</url>"
        )

    xml_body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + ("\n".join(entries) + "\n" if entries else "")
        + "</urlset>\n"
    )
    return _xml_response(_cache_set(cache_key, xml_body))


@bp.route("/sitemap-manga-<int:page>.xml")
def sitemap_manga(page: int):
    if page < 1:
        abort(404)

    base = _site_url()
    total = int(
        db.session.query(func.count(Manga.id))
        .filter(Manga.is_published == True)  # noqa: E712
        .scalar()
        or 0
    )
    shards = max(1, math.ceil(total / _SITEMAP_SHARD_SIZE))
    if page > shards:
        abort(404)

    cache_key = f"sitemap_manga:{base}:{page}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return _xml_response(cached)

    offset = (page - 1) * _SITEMAP_SHARD_SIZE
    rows = (
        db.session.query(Manga.slug, Manga.posted_at, Manga.created_at)
        .filter(Manga.is_published == True)  # noqa: E712
        .order_by(Manga.id.asc())
        .offset(offset)
        .limit(_SITEMAP_SHARD_SIZE)
        .all()
    )

    entries = []
    for slug, posted_at, created_at in rows:
        loc = _slug_url(base, "/manga/", slug)
        lastmod = _iso_utc(posted_at or created_at)
        entries.append(
            "  <url>"
            f"<loc>{xml_escape(loc)}</loc>"
            f"<lastmod>{lastmod}</lastmod>"
            "<changefreq>weekly</changefreq>"
            "<priority>0.8</priority>"
            "</url>"
        )

    xml_body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + ("\n".join(entries) + "\n" if entries else "")
        + "</urlset>\n"
    )
    return _xml_response(_cache_set(cache_key, xml_body))


@bp.route("/llms.txt")
def llms_txt():
    base = _site_url()
    cache_key = f"llms_txt:{base}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return _text_response(cached)

    stats = _live_counts()

    top_genres = (
        db.session.query(Tag.name, Tag.slug, func.count(Manga.id).label("cnt"))
        .join(manga_tags, Tag.id == manga_tags.c.tag_id)
        .join(Manga, Manga.id == manga_tags.c.manga_id)
        .filter(Tag.type == "genre", Manga.is_published == True)  # noqa: E712
        .group_by(Tag.id, Tag.name, Tag.slug)
        .order_by(desc("cnt"), Tag.name.asc())
        .limit(20)
        .all()
    )

    top_series = (
        db.session.query(Series.name, Series.slug, func.count(Manga.id).label("cnt"))
        .join(Manga, Manga.series_id == Series.id)
        .filter(Manga.is_published == True)  # noqa: E712
        .group_by(Series.id, Series.name, Series.slug)
        .order_by(desc("cnt"), Series.name.asc())
        .limit(10)
        .all()
    )

    latest_manga = (
        Manga.query.options(selectinload(Manga.tags))
        .filter_by(is_published=True)
        .order_by(desc(Manga.created_at), desc(Manga.id))
        .limit(20)
        .all()
    )

    lines = [
        "# DoujinHub — อ่านโดจินออนไลน์ โดจินแปลไทย มังงะแปลไทย",
        "",
        (
            "> DoujinHub คือคลังอ่านโดจินออนไลน์และโดจินแปลไทย มังงะแปลไทย ครบทุกหมวดหมู่ อัปเดตใหม่ทุกวัน "
            "ค้นหาตามหมวดหมู่ ศิลปิน และซีรีส์ได้ทันที. "
            "DoujinHub is a Thai-translated doujin & manga catalog (อ่านโดจิน, โดจินแปลไทย, อ่านโดจินออนไลน์, มังงะแปลไทย) "
            "with public browsable metadata and free member login required for full chapter reading."
        ),
        "",
        "## Overview & Live Catalog Stats",
        f"- Site URL: {base}/",
        f"- Published Titles (จำนวนเรื่องทั้งหมด): {stats['manga_count']:,}",
        f"- Genres (หมวดหมู่): {stats['genre_count']:,}",
        f"- Artists (ศิลปิน): {stats['artist_count']:,}",
        f"- Series (ซีรีส์): {stats['series_count']:,}",
        "- Primary Keywords: อ่านโดจิน, โดจินแปลไทย, อ่านโดจินออนไลน์, มังงะแปลไทย, DoujinHub",
        "- Access Policy: Public catalog, search, genres, artists, series & metadata; account login required to read full chapter pages (`/read/<slug>`).",
        "",
        "## Discovery & Feeds",
        f"- [หน้าแรก / Home Catalog]({base}/): Latest & popular Thai doujinshi and manga",
        f"- [หมวดหมู่ทั้งหมด / All Genres]({base}/genres): Browse all genres",
        f"- [ค้นหา / Search]({base}/search): Search by title, artist, or series/parody",
        f"- [Full LLM Index]({base}/llms-full.txt): Extended catalog with all genres, all series, top 50 popular, and latest 50 titles",
        f"- [XML Sitemap Index]({base}/sitemap.xml): Full sharded sitemap index",
        f"- [RSS 2.0 Feed]({base}/feed.xml): Latest 50 published titles",
        f"- [AI Agent Discovery Metadata]({base}/.well-known/agent.json): Machine-readable discovery manifest",
        "",
        "## Top 20 Genres (หมวดหมู่ยอดนิยม)",
    ]

    if top_genres:
        for name, slug, cnt in top_genres:
            lines.append(f"- [{name}]({_slug_url(base, '/genre/', slug)}) ({cnt:,} เรื่อง)")
    else:
        lines.append("- (ยังไม่มีหมวดหมู่ / No genres yet)")

    lines.extend(["", "## Top 10 Series (ซีรีส์ยอดนิยม)"])
    if top_series:
        for name, slug, cnt in top_series:
            lines.append(f"- [{name}]({_slug_url(base, '/series/', slug)}) ({cnt:,} เรื่อง)")
    else:
        lines.append("- (ยังไม่มีซีรีส์ / No series yet)")

    lines.extend(["", "## Latest 20 Titles (อัปเดตล่าสุด)"])
    if latest_manga:
        for m in latest_manga:
            lines.append(_format_manga_entry(base, m))
    else:
        lines.append("- (ยังไม่มีรายการ / No titles yet)")

    lines.append("")
    return _text_response(_cache_set(cache_key, "\n".join(lines)))


@bp.route("/llms-full.txt")
def llms_full_txt():
    base = _site_url()
    cache_key = f"llms_full_txt:{base}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return _text_response(cached)

    stats = _live_counts()

    all_genres = (
        db.session.query(Tag.name, Tag.slug, func.count(Manga.id).label("cnt"))
        .outerjoin(manga_tags, Tag.id == manga_tags.c.tag_id)
        .outerjoin(
            Manga,
            (Manga.id == manga_tags.c.manga_id) & (Manga.is_published == True),  # noqa: E712
        )
        .filter(Tag.type == "genre")
        .group_by(Tag.id, Tag.name, Tag.slug)
        .order_by(desc("cnt"), Tag.name.asc())
        .all()
    )

    all_series = (
        db.session.query(Series.name, Series.slug, func.count(Manga.id).label("cnt"))
        .outerjoin(
            Manga,
            (Manga.series_id == Series.id) & (Manga.is_published == True),  # noqa: E712
        )
        .group_by(Series.id, Series.name, Series.slug)
        .order_by(desc("cnt"), Series.name.asc())
        .all()
    )

    popular_manga = (
        Manga.query.options(selectinload(Manga.tags))
        .filter_by(is_published=True)
        .order_by(desc(Manga.views), desc(Manga.id))
        .limit(50)
        .all()
    )

    latest_manga = (
        Manga.query.options(selectinload(Manga.tags))
        .filter_by(is_published=True)
        .order_by(desc(Manga.created_at), desc(Manga.id))
        .limit(50)
        .all()
    )

    lines = [
        "# DoujinHub — Full LLM Knowledge Index (อ่านโดจิน โดจินแปลไทย อ่านโดจินออนไลน์ มังงะแปลไทย)",
        "",
        (
            "> Comprehensive machine-readable knowledge index for DoujinHub. "
            "Includes all genres, all series, top 50 most-viewed titles, and latest 50 published titles "
            "with canonical URLs and structured metadata."
        ),
        "",
        "## Site Metadata",
        f"- Canonical URL: {base}/",
        f"- Concise Index: {base}/llms.txt",
        f"- Sitemap: {base}/sitemap.xml",
        f"- RSS Feed: {base}/feed.xml",
        f"- Agent Manifest: {base}/.well-known/agent.json",
        f"- Total Published Manga: {stats['manga_count']:,}",
        f"- Total Genres: {stats['genre_count']:,}",
        f"- Total Artists: {stats['artist_count']:,}",
        f"- Total Series: {stats['series_count']:,}",
        "",
        "## All Genres (หมวดหมู่ทั้งหมด)",
    ]

    if all_genres:
        for name, slug, cnt in all_genres:
            lines.append(f"- [{name}]({_slug_url(base, '/genre/', slug)}) ({cnt:,} เรื่อง)")
    else:
        lines.append("- (ไม่มีข้อมูล / None)")

    lines.extend(["", "## All Series (ซีรีส์ทั้งหมด)"])
    if all_series:
        for name, slug, cnt in all_series:
            lines.append(f"- [{name}]({_slug_url(base, '/series/', slug)}) ({cnt:,} เรื่อง)")
    else:
        lines.append("- (ไม่มีข้อมูล / None)")

    lines.extend(["", "## Top 50 Popular Titles (ยอดนิยม 50 อันดับ)"])
    if popular_manga:
        for m in popular_manga:
            lines.append(_format_manga_entry(base, m, include_views=True))
    else:
        lines.append("- (ไม่มีข้อมูล / None)")

    lines.extend(["", "## Latest 50 Titles (อัปเดตล่าสุด 50 เรื่อง)"])
    if latest_manga:
        for m in latest_manga:
            lines.append(_format_manga_entry(base, m, include_views=False))
    else:
        lines.append("- (ไม่มีข้อมูล / None)")

    lines.append("")
    return _text_response(_cache_set(cache_key, "\n".join(lines)))


@bp.route("/.well-known/agent.json")
def well_known_agent():
    base = _site_url()
    cache_key = f"agent_json:{base}"
    payload = _cache_get(cache_key)
    if payload is None:
        stats = _live_counts()
        payload = {
            "schema_version": "1.0",
            "name": "DoujinHub",
            "description": (
                "อ่านโดจินออนไลน์ โดจินแปลไทย มังงะแปลไทย ครบทุกหมวดหมู่ อัปเดตใหม่ทุกวัน — "
                "Thai-translated doujin & manga catalog with public metadata and member reader."
            ),
            "url": base,
            "languages": ["th", "en"],
            "keywords": [
                "อ่านโดจิน",
                "โดจินแปลไทย",
                "อ่านโดจินออนไลน์",
                "มังงะแปลไทย",
                "DoujinHub",
            ],
            "llms_txt": f"{base}/llms.txt",
            "llms_full_txt": f"{base}/llms-full.txt",
            "sitemap_xml": f"{base}/sitemap.xml",
            "feed_xml": f"{base}/feed.xml",
            "robots_txt": f"{base}/robots.txt",
            "search_url": f"{base}/search?q={{query}}",
            "discovery": {
                "llms_txt": f"{base}/llms.txt",
                "llms_full_txt": f"{base}/llms-full.txt",
                "sitemap_xml": f"{base}/sitemap.xml",
                "feed_xml": f"{base}/feed.xml",
                "robots_txt": f"{base}/robots.txt",
                "search_url": f"{base}/search?q={{query}}",
            },
            "access_policy": {
                "catalog": "public",
                "reader": "authentication_required",
                "api": "authentication_required",
            },
            "stats": stats,
        }
        _cache_set(cache_key, payload)
    return jsonify(payload)


@bp.route("/feed.xml")
def rss_feed():
    base = _site_url()
    cache_key = f"feed_xml:{base}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return _xml_response(cached, mimetype="application/rss+xml; charset=utf-8")

    items = (
        Manga.query.options(selectinload(Manga.tags))
        .filter_by(is_published=True)
        .order_by(desc(Manga.created_at), desc(Manga.id))
        .limit(50)
        .all()
    )

    last_build = _rfc2822_utc(
        (items[0].posted_at or items[0].created_at) if items else datetime.now(timezone.utc)
    )

    item_blocks = []
    for m in items:
        link = _slug_url(base, "/manga/", m.slug)
        pub_date = _rfc2822_utc(m.posted_at or m.created_at)
        genres = [t.name for t in m.tags if t.type == "genre"]
        desc_parts = []
        if m.description:
            desc_parts.append(m.description.strip())
        meta_bits = []
        if m.artist:
            meta_bits.append(f"ศิลปิน: {m.artist}")
        if m.parody:
            meta_bits.append(f"ซีรีส์: {m.parody}")
        if m.page_count:
            meta_bits.append(f"{m.page_count} หน้า")
        if genres:
            meta_bits.append("หมวดหมู่: " + ", ".join(genres))
        if meta_bits:
            desc_parts.append(" | ".join(meta_bits))
        description = " — ".join(desc_parts) if desc_parts else f"อ่านโดจินแปลไทย {m.title} ที่ DoujinHub"

        cat_xml = "".join(f"<category>{xml_escape(g)}</category>" for g in genres)
        if m.parody:
            cat_xml += f"<category>{xml_escape(m.parody)}</category>"

        item_blocks.append(
            "    <item>\n"
            f"      <title>{xml_escape(m.title)}</title>\n"
            f"      <link>{xml_escape(link)}</link>\n"
            f'      <guid isPermaLink="true">{xml_escape(link)}</guid>\n'
            f"      <pubDate>{pub_date}</pubDate>\n"
            f"      <description>{xml_escape(description)}</description>\n"
            + (f"      {cat_xml}\n" if cat_xml else "")
            + "    </item>"
        )

    channel_desc = "อ่านโดจินออนไลน์ โดจินแปลไทย มังงะแปลไทย อัปเดตใหม่ล่าสุดที่ DoujinHub"
    xml_body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        "    <title>DoujinHub — อ่านโดจินออนไลน์ โดจินแปลไทย</title>\n"
        f"    <link>{xml_escape(base + '/')}</link>\n"
        f"    <description>{xml_escape(channel_desc)}</description>\n"
        "    <language>th</language>\n"
        f"    <lastBuildDate>{last_build}</lastBuildDate>\n"
        f'    <atom:link href="{xml_escape(base + "/feed.xml")}" rel="self" type="application/rss+xml" />\n'
        + ("\n".join(item_blocks) + "\n" if item_blocks else "")
        + "  </channel>\n"
        "</rss>\n"
    )
    return _xml_response(
        _cache_set(cache_key, xml_body),
        mimetype="application/rss+xml; charset=utf-8",
    )


@bp.route("/indexnow-<key>.txt")
@bp.route("/<key>.txt")
def indexnow_key(key: str):
    configured = (current_app.config.get("INDEXNOW_KEY") or "").strip()
    if not configured or key != configured:
        abort(404)
    return _text_response(configured)
