"""
Scraper for https://miku-doujin.com/
- Lists latest doujin from homepage and pagination
- Extracts metadata + images from a chapter page
- Auto-groups by genre tag, artist, and series (parsed from title)
"""
import re
import time
import logging
import threading
from datetime import datetime
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from sqlalchemy.exc import OperationalError

from ..extensions import db
from ..models import Manga, Page, Tag, Series, ScrapeLog, SourceLink

log = logging.getLogger(__name__)

# Global lock so scheduler + manual runs don't collide
_SCRAPE_LOCK = threading.Lock()

SCRAPE_PROGRESS = {
    "is_running": False,
    "task": "",
    "current": 0,
    "total": 0,
    "message": "",
    "error": ""
}

SCRAPE_CANCEL_FLAG = False
_PROGRESS_LOCK = threading.Lock()


def set_progress(is_running=False, task=None, current=None, total=None, message=None, error=""):
    """Thread-safe progress updater. Always sets is_running correctly."""
    global SCRAPE_CANCEL_FLAG
    with _PROGRESS_LOCK:
        if not is_running:
            # Reset all fields when stopping
            SCRAPE_PROGRESS["is_running"] = False
            SCRAPE_PROGRESS["task"] = ""
            SCRAPE_PROGRESS["current"] = 0
            SCRAPE_PROGRESS["total"] = 0
            SCRAPE_PROGRESS["message"] = ""
            SCRAPE_PROGRESS["error"] = error
            SCRAPE_CANCEL_FLAG = False
        else:
            # Always mark as running
            SCRAPE_PROGRESS["is_running"] = True
            if task is not None:
                SCRAPE_PROGRESS["task"] = task
            if current is not None:
                SCRAPE_PROGRESS["current"] = current
            if total is not None:
                SCRAPE_PROGRESS["total"] = total
            if message is not None:
                SCRAPE_PROGRESS["message"] = message
            SCRAPE_PROGRESS["error"] = error


def get_progress():
    """Thread-safe progress reader — returns a snapshot dict."""
    with _PROGRESS_LOCK:
        return dict(SCRAPE_PROGRESS)


def cancel_scrape():
    global SCRAPE_CANCEL_FLAG
    SCRAPE_CANCEL_FLAG = True

def cleanup_stuck_jobs(app):
    """Mark any running ScrapeLog as failed (used when restarting server or manually fixing)"""
    with app.app_context():
        stuck = ScrapeLog.query.filter_by(status="running").all()
        for s in stuck:
            s.status = "failed"
            s.message = "Aborted due to server restart or manual cleanup."
            s.finished_at = datetime.utcnow()
        if stuck:
            db.session.commit()
        return len(stuck)


def slugify(text):
    if not text:
        return ""
    s = re.sub(r"[^\w\u0E00-\u0E7F-]+", "-", text, flags=re.UNICODE).strip("-").lower()
    return s[:180] or "x"


# Series detection: parts inside parentheses or brackets that look like a parody
SERIES_RE = re.compile(r"\(([^()]+)\)")
ARTIST_RE = re.compile(r"\[([^\[\]]+)\]")


class MikuScraper:
    def __init__(self, base_url="https://miku-doujin.com", user_agent=None, delay=0.7):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": user_agent or "Mozilla/5.0",
            "Accept-Language": "th,en;q=0.8",
            "Referer": self.base_url + "/",
        })
        self.delay = delay

    def get(self, url, **kw):
        for attempt in range(3):
            try:
                r = self.session.get(url, timeout=25, **kw)
                if r.status_code == 200:
                    # Force UTF-8 decoding (miku-doujin serves UTF-8 but sometimes
                    # without charset in Content-Type, which makes requests fall
                    # back to latin-1 -> Thai mojibake).
                    r.encoding = "utf-8"
                    return r
                log.warning("GET %s -> %s", url, r.status_code)
            except requests.RequestException as e:
                log.warning("GET %s err: %s", url, e)
            time.sleep(1 + attempt)
        return None

    # Slugs that are site navigation, not chapter content
    _SKIP_SLUGS = frozenset([
        "genre", "page", "wp-content", "wp-login.php", "category",
        "tag", "author", "feed", "sitemap", "contact", "about", "search",
        "privacy-policy", "terms",
    ])

    # -------- Listing --------
    def parse_listing(self, html):
        """Parse homepage / pagination -> list of chapter URLs."""
        soup = BeautifulSoup(html, "lxml")
        items = []
        seen = set()

        def _try_add(href, title_hint=""):
            if not href or not href.startswith(self.base_url):
                return
            parsed = urlparse(href)
            path = parsed.path.rstrip("/")
            # Remove query string fragments; only keep clean slug paths
            if parsed.query or parsed.fragment:
                return
            slug = path.lstrip("/")
            # Accept both /<slug> and /<category>/<slug> patterns
            # but exclude obvious non-chapter paths
            parts = [p for p in slug.split("/") if p]
            if not parts:
                return
            final_slug = parts[-1]  # last segment is the chapter slug
            if final_slug in self._SKIP_SLUGS:
                return
            if final_slug.startswith("page") and final_slug[4:].isdigit():
                return
            if final_slug in seen:
                return
            seen.add(final_slug)
            # Normalise URL to canonical form
            canonical = f"{self.base_url}/{final_slug}/"
            items.append({"url": canonical, "slug": final_slug, "title": title_hint})

        # Priority 1: standard WordPress article/post link selectors
        for sel in [
            "article a", ".post-title a", ".entry-title a",
            ".item-title a", "h2 a", "h3 a",
            ".thumb a", ".cover a", ".thumbnail a",
        ]:
            for a in soup.select(sel):
                href = a.get("href", "")
                img = a.find("img")
                title = a.get_text(strip=True) or (img.get("alt", "") if img else "")
                _try_add(href, title)

        # Priority 2: fallback – scan ALL anchors for same-domain chapter links
        # (catches themes that don't wrap titles in standard elements)
        if not items:
            for a in soup.select("a[href]"):
                href = a.get("href", "")
                img = a.find("img")
                title = a.get_text(strip=True) or (img.get("alt", "") if img else "")
                _try_add(href, title)

        return items

    def fetch_listing(self, page=1):
        # miku-doujin pagination uses query string: /?page=N
        url = self.base_url + ("/" if page == 1 else f"/?page={page}")
        r = self.get(url)
        if not r:
            return []
        return self.parse_listing(r.text)

    def detect_total_pages(self):
        """Detect total listing pages from homepage pagination."""
        r = self.get(self.base_url + "/")
        if not r:
            return None
        soup = BeautifulSoup(r.text, "lxml")
        nums = []

        # Method 1: <select> dropdown (some themes)
        for opt in soup.select("select option"):
            txt = (opt.get_text(strip=True) or "").strip()
            if txt.isdigit():
                nums.append(int(txt))
            val = opt.get("value", "")
            m = re.search(r"page=(\d+)", val)
            if m:
                nums.append(int(m.group(1)))

        # Method 2: pagination link numbers (.page-numbers, nav-links, etc.)
        for a in soup.select(".page-numbers a, .nav-links a, .pagination a, a.page-link"):
            href = a.get("href", "")
            txt = a.get_text(strip=True)
            if txt.isdigit():
                nums.append(int(txt))
            m = re.search(r"[/?]page[/=](\d+)", href)
            if m:
                nums.append(int(m.group(1)))

        # Method 3: any link whose text is a large number (last-page button)
        for a in soup.select("a[href]"):
            href = a.get("href", "")
            m = re.search(r"[/?]page[/=](\d+)", href)
            if m:
                nums.append(int(m.group(1)))

        return max(nums) if nums else None

    # -------- Detail --------
    def parse_detail(self, html, source_url):
        soup = BeautifulSoup(html, "lxml")

        title_el = soup.select_one("h1.entry-title, h1, .post-title")
        title = title_el.get_text(strip=True) if title_el else ""

        # Description
        desc_el = soup.select_one(".entry-content p, .post-content p, article p")
        description = desc_el.get_text(strip=True) if desc_el else ""

        # Images - real chapter images live under /uploads/<id>/... with class="lazy"
        # exclude ads (/pic/) and thumbnails (/uploads/thumbnail/)
        imgs = []
        for img in soup.find_all("img"):
            src = img.get("data-src") or img.get("data-lazy-src") or img.get("src")
            if not src:
                continue
            src = urljoin(self.base_url, src)
            if "/uploads/" not in src:
                continue
            if "/uploads/thumbnail/" in src:
                continue
            if any(x in src for x in ["smilies", "emoji", "avatar", "logo", "/pic/"]):
                continue
            if src in imgs:
                continue
            imgs.append(src)

        # Genre tags
        genres = []
        for a in soup.select("a[href*='/genre/']"):
            name = a.get_text(strip=True)
            if name and name not in genres:
                genres.append(name)

        # Cover = first image or og:image
        cover = None
        og = soup.find("meta", property="og:image")
        if og and og.get("content"):
            cover = og["content"]
        if not cover and imgs:
            cover = imgs[0]

        # Series & artist from title
        series_name = None
        artist = None
        m = SERIES_RE.search(title or "")
        if m:
            series_name = m.group(1).strip()
        a = ARTIST_RE.search(title or "")
        if a:
            artist = a.group(1).strip()

        # Posted date
        posted_at = None
        time_el = soup.select_one("time[datetime]")
        if time_el and time_el.get("datetime"):
            try:
                posted_at = datetime.fromisoformat(time_el["datetime"].replace("Z", "+00:00")).replace(tzinfo=None)
            except Exception:
                pass

        return {
            "title": title,
            "description": description,
            "cover_url": cover,
            "images": imgs,
            "genres": genres,
            "series": series_name,
            "artist": artist,
            "posted_at": posted_at,
            "source_url": source_url,
        }

    def fetch_detail(self, url):
        r = self.get(url)
        if not r:
            return None
        return self.parse_detail(r.text, url)

    # -------- Persist --------
    def upsert_manga(self, data, slug):
        """Insert or update a Manga from parsed data. Returns (manga, created_bool)."""
        manga = Manga.query.filter_by(slug=slug).first()
        created = False
        if not manga:
            manga = Manga(slug=slug, source_url=data["source_url"], title=data["title"] or slug)
            db.session.add(manga)
            created = True

        manga.title = data["title"] or manga.title
        manga.source_url = data["source_url"]
        manga.cover_url = data.get("cover_url") or manga.cover_url
        manga.description = data.get("description") or manga.description
        manga.artist = data.get("artist") or manga.artist
        manga.parody = data.get("series") or manga.parody
        manga.posted_at = data.get("posted_at") or manga.posted_at
        manga.page_count = len(data.get("images") or [])

        # Series
        if data.get("series"):
            sname = data["series"][:255]
            sslug = slugify(sname) or sname.lower()
            series = Series.query.filter_by(slug=sslug).first()
            if not series:
                series = Series(name=sname, slug=sslug, cover_url=data.get("cover_url"))
                db.session.add(series)
                db.session.flush()
            manga.series_id = series.id

        db.session.flush()

        # Tags (genres)
        existing_tag_ids = {t.id for t in manga.tags}
        tag_objs = []
        for g in data.get("genres") or []:
            gslug = slugify(g) or g.lower()
            tag = Tag.query.filter_by(type="genre", slug=gslug).first()
            if not tag:
                tag = Tag(type="genre", name=g, slug=gslug)
                db.session.add(tag)
                db.session.flush()
            tag_objs.append(tag)
        if data.get("artist"):
            aslug = slugify(data["artist"]) or data["artist"].lower()
            atag = Tag.query.filter_by(type="artist", slug=aslug).first()
            if not atag:
                atag = Tag(type="artist", name=data["artist"], slug=aslug)
                db.session.add(atag)
                db.session.flush()
            tag_objs.append(atag)
        # Replace tag list
        manga.tags = list({t.id: t for t in tag_objs}.values())

        # Pages: only (re)write if count differs
        imgs = data.get("images") or []
        if imgs and manga.pages.count() != len(imgs):
            Page.query.filter_by(manga_id=manga.id).delete(synchronize_session=False)
            db.session.flush()
            for i, src in enumerate(imgs, start=1):
                db.session.add(Page(manga_id=manga.id, page_number=i, image_url=src))

        return manga, created


def run_scrape(app, max_pages=2, max_items=None):
    """Run scrape inside app context. Returns dict with stats."""
    if not _SCRAPE_LOCK.acquire(blocking=False):
        log.info("scrape already running, skip")
        return {"added": 0, "updated": 0, "status": "skipped"}
    try:
        return _run_scrape_locked(app, max_pages=max_pages, max_items=max_items)
    finally:
        _SCRAPE_LOCK.release()


def _run_scrape_locked(app, max_pages=2, max_items=None):
    set_progress(is_running=True, task="Quick Scrape", message="Initializing...")
    with app.app_context():
        log_row = ScrapeLog(status="running", started_at=datetime.utcnow())
        db.session.add(log_row)
        db.session.commit()
        added = 0
        updated = 0
        scraper = MikuScraper(
            base_url=app.config["SCRAPER_BASE_URL"],
            user_agent=app.config["SCRAPER_USER_AGENT"],
        )
        try:
            collected = []
            for p in range(1, max_pages + 1):
                set_progress(is_running=True, message=f"Fetching page {p}/{max_pages}...")
                items = scraper.fetch_listing(p)
                collected.extend(items)
                time.sleep(scraper.delay)
            # de-dup by slug
            uniq = {it["slug"]: it for it in collected}
            count = 0
            total_items = min(max_items, len(uniq)) if max_items else len(uniq)
            set_progress(is_running=True, total=total_items)
            for slug, item in uniq.items():
                if SCRAPE_CANCEL_FLAG:
                    log_row.message = "Canceled by user"
                    log_row.status = "failed"
                    break
                if max_items and count >= max_items:
                    break
                # skip already cached fully
                existing = Manga.query.filter_by(slug=slug).first()
                if existing and existing.page_count and existing.pages.count() == existing.page_count:
                    continue
                detail = scraper.fetch_detail(item["url"])
                if not detail:
                    continue
                # Retry on transient deadlocks
                for attempt in range(3):
                    try:
                        _, created = scraper.upsert_manga(detail, slug)
                        db.session.commit()
                        break
                    except OperationalError as oe:
                        db.session.rollback()
                        if "1213" in str(oe) or "deadlock" in str(oe).lower():
                            log.warning("deadlock on %s, retry %d", slug, attempt + 1)
                            time.sleep(0.5 + attempt)
                            continue
                        raise
                else:
                    log.error("giving up on %s after deadlocks", slug)
                    continue
                if created:
                    added += 1
                else:
                    updated += 1
                count += 1
                set_progress(is_running=True, current=count, message=f"Processed: {slug[:30]}")
                time.sleep(scraper.delay)

            if not SCRAPE_CANCEL_FLAG:
                log_row.status = "success"
                log_row.items_added = added
                log_row.items_updated = updated
                log_row.message = f"pages={max_pages} processed={count}"
        except Exception as e:
            db.session.rollback()
            log_row.status = "failed"
            log_row.message = str(e)[:1000]
            log.exception("scrape failed")
        finally:
            log_row.finished_at = datetime.utcnow()
            db.session.commit()
            set_progress(is_running=False)
        return {"added": added, "updated": updated, "status": log_row.status}


# =====================================================================
# New: link-only crawl + on-demand fetch from SourceLink queue
# =====================================================================

def crawl_all_links(app, max_pages=None, stop_when_no_new=True):
    """Walk listing pages and persist link list to source_links (slug+url+title)."""
    if not _SCRAPE_LOCK.acquire(blocking=False):
        return {"discovered": 0, "status": "skipped"}
    try:
        set_progress(is_running=True, task="Crawl All Links", message="Detecting pages...")
        with app.app_context():
            log_row = ScrapeLog(status="running", started_at=datetime.utcnow(),
                                message="crawl_links")
            db.session.add(log_row)
            db.session.commit()
            scraper = MikuScraper(
                base_url=app.config["SCRAPER_BASE_URL"],
                user_agent=app.config["SCRAPER_USER_AGENT"],
            )
            discovered = 0
            page = 1
            no_items_streak = 0   # pages that returned 0 links at all
            no_new_streak = 0     # pages where all links were already known
            # Auto-detect site's total pages if no explicit max
            total_pages = None
            if not max_pages:
                try:
                    total_pages = scraper.detect_total_pages()
                    log.info("detected total pages on miku-doujin: %s", total_pages)
                except Exception as e:
                    log.warning("detect_total_pages failed: %s", e)
            hard_limit = max_pages or total_pages or 9999
            set_progress(is_running=True, total=hard_limit)
            try:
                while True:
                    if SCRAPE_CANCEL_FLAG:
                        log_row.message = "Canceled by user"
                        log_row.status = "failed"
                        break
                    set_progress(is_running=True, current=page, message=f"Crawling page {page}...")
                    if page > hard_limit:
                        break
                    items = scraper.fetch_listing(page)
                    if not items:
                        no_items_streak += 1
                        if no_items_streak >= 3:
                            log.info("3 consecutive empty pages — stopping crawl")
                            break
                        page += 1
                        time.sleep(scraper.delay)
                        continue
                    else:
                        no_items_streak = 0
                    new_in_page = 0
                    for it in items:
                        existing = SourceLink.query.filter_by(slug=it["slug"]).first()
                        if existing:
                            # update title if missing
                            if not existing.title and it.get("title"):
                                existing.title = it["title"][:512]
                            continue
                        sl = SourceLink(
                            slug=it["slug"],
                            url=it["url"],
                            title=(it.get("title") or "")[:512],
                            status="pending",
                        )
                        db.session.add(sl)
                        new_in_page += 1
                        discovered += 1
                    db.session.commit()
                    log.info("crawl page %d: items=%d new=%d total_discovered=%d",
                             page, len(items), new_in_page, discovered)
                    if stop_when_no_new and new_in_page == 0:
                        no_new_streak += 1
                        if no_new_streak >= 3:
                            log.info("stop_when_no_new: 3 consecutive pages with no new links")
                            break
                    else:
                        no_new_streak = 0
                    page += 1
                    time.sleep(scraper.delay)
                if not SCRAPE_CANCEL_FLAG:
                    log_row.status = "success"
                    log_row.items_added = discovered
                    log_row.message = f"crawl_links pages={page-1}/{total_pages or '?'} new={discovered}"
            except Exception as e:
                db.session.rollback()
                log_row.status = "failed"
                log_row.message = f"crawl_links: {e}"[:1000]
                log.exception("crawl_links failed")
            finally:
                log_row.finished_at = datetime.utcnow()
                db.session.commit()
                set_progress(is_running=False)
            return {"discovered": discovered, "pages": page - 1, "status": log_row.status}
    finally:
        _SCRAPE_LOCK.release()


def fetch_links(app, link_ids=None, limit=50):
    """Fetch detail + images for SourceLink rows. If link_ids None: take pending."""
    if not _SCRAPE_LOCK.acquire(blocking=False):
        return {"fetched": 0, "status": "skipped"}
    try:
        set_progress(is_running=True, task="Fetch Links", message="Preparing queue...")
        with app.app_context():
            log_row = ScrapeLog(status="running", started_at=datetime.utcnow(),
                                message="fetch_links")
            db.session.add(log_row)
            db.session.commit()
            scraper = MikuScraper(
                base_url=app.config["SCRAPER_BASE_URL"],
                user_agent=app.config["SCRAPER_USER_AGENT"],
            )
            q = SourceLink.query
            if link_ids:
                q = q.filter(SourceLink.id.in_(link_ids))
            else:
                q = q.filter(SourceLink.status == "pending")
            q = q.order_by(SourceLink.discovered_at.asc())
            if limit:
                q = q.limit(limit)
            links = q.all()
            fetched = 0
            failed = 0
            set_progress(is_running=True, total=len(links))
            try:
                for idx, sl in enumerate(links, 1):
                    if SCRAPE_CANCEL_FLAG:
                        log_row.message = "Canceled by user"
                        log_row.status = "failed"
                        break
                    set_progress(is_running=True, current=idx, message=f"Fetching: {sl.slug[:30]}")
                    detail = scraper.fetch_detail(sl.url)
                    if not detail:
                        sl.status = "failed"
                        sl.error = "fetch_detail returned None"
                        sl.fetched_at = datetime.utcnow()
                        db.session.commit()
                        failed += 1
                        continue
                    for attempt in range(3):
                        try:
                            m, _ = scraper.upsert_manga(detail, sl.slug)
                            db.session.flush()
                            sl.manga_id = m.id
                            sl.status = "fetched"
                            sl.fetched_at = datetime.utcnow()
                            sl.error = None
                            db.session.commit()
                            fetched += 1
                            break
                        except OperationalError as oe:
                            db.session.rollback()
                            if "1213" in str(oe) or "deadlock" in str(oe).lower():
                                time.sleep(0.5 + attempt)
                                continue
                            sl.status = "failed"
                            sl.error = str(oe)[:500]
                            sl.fetched_at = datetime.utcnow()
                            db.session.commit()
                            failed += 1
                            break
                        except Exception as ex:
                            db.session.rollback()
                            sl.status = "failed"
                            sl.error = str(ex)[:500]
                            sl.fetched_at = datetime.utcnow()
                            db.session.commit()
                            failed += 1
                            break
                    time.sleep(scraper.delay)
                if not SCRAPE_CANCEL_FLAG:
                    log_row.status = "success"
                    log_row.items_added = fetched
                    log_row.items_updated = failed
                    log_row.message = f"fetch_links ok={fetched} failed={failed}"
            except Exception as e:
                db.session.rollback()
                log_row.status = "failed"
                log_row.message = f"fetch_links: {e}"[:1000]
                log.exception("fetch_links failed")
            finally:
                log_row.finished_at = datetime.utcnow()
                db.session.commit()
                set_progress(is_running=False)
            return {"fetched": fetched, "failed": failed, "status": log_row.status}
    finally:
        _SCRAPE_LOCK.release()


def reset_all_data(app):
    """Wipe scraped data (manga, pages, tags, series, links). Keeps users."""
    with app.app_context():
        from sqlalchemy import text
        db.session.execute(text("SET FOREIGN_KEY_CHECKS=0"))
        for t in ["view_logs", "manga_tags", "pages", "manga", "source_links",
                  "tags", "series", "scrape_logs"]:
            try:
                db.session.execute(text(f"TRUNCATE TABLE `{t}`"))
            except Exception as e:
                log.warning("truncate %s: %s", t, e)
        db.session.execute(text("SET FOREIGN_KEY_CHECKS=1"))
        db.session.commit()
        return {"status": "ok"}
