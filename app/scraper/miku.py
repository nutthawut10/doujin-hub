"""
Scraper for https://miku-doujin.com/
- Lists latest doujin from homepage and pagination
- Extracts metadata + images from a chapter page
- Auto-groups by genre tag, artist, and series (parsed from title)
- Multi-worker safe progress tracking & cancellation via atomic JSON state file
"""
import json
import logging
import os
import random
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup
from sqlalchemy import func
from sqlalchemy.exc import OperationalError

from ..extensions import db
from ..models import Manga, Page, Tag, Series, ScrapeLog, SourceLink

try:
    import fcntl  # POSIX file locking (Linux / Gunicorn production)
except ImportError:
    fcntl = None

try:
    import msvcrt  # Windows file locking fallback
except ImportError:
    msvcrt = None

log = logging.getLogger(__name__)

# Global thread lock + cross-process lock file so scheduler + manual runs
# across multiple Gunicorn workers don't collide.
_SCRAPE_LOCK = threading.Lock()
_PROGRESS_LOCK = threading.Lock()

_TEMP_DIR = tempfile.gettempdir()
STATE_FILE_PATH = os.path.join(_TEMP_DIR, "doujinhub_scrape_progress.json")
STATE_LOCK_PATH = os.path.join(_TEMP_DIR, "doujinhub_scrape_progress.lock")
JOB_LOCK_PATH = os.path.join(_TEMP_DIR, "doujinhub_scrape_job.lock")

_DEFAULT_PROGRESS = {
    "is_running": False,
    "task": "",
    "current": 0,
    "total": 0,
    "message": "",
    "error": "",
    "cancel": False,
    "updated_at": 0.0,
}

# Kept in sync in-memory for backward compatibility
SCRAPE_PROGRESS = {
    "is_running": False,
    "task": "",
    "current": 0,
    "total": 0,
    "message": "",
    "error": "",
}
SCRAPE_CANCEL_FLAG = False


# =====================================================================
# Cross-process file locking & atomic JSON state helpers
# =====================================================================

@contextmanager
def _file_lock(lock_path, blocking=True):
    """Cross-process file lock (fcntl on POSIX, msvcrt on Windows).

    Yields True if lock was acquired, False if non-blocking acquisition failed.
    """
    fd = None
    acquired = False
    try:
        fd = open(lock_path, "a+b")
        if fcntl is not None:
            flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            try:
                fcntl.flock(fd.fileno(), flags)
                acquired = True
            except BlockingIOError:
                acquired = False
        elif msvcrt is not None:
            # Ensure at least 1 byte exists for msvcrt.locking
            fd.seek(0, os.SEEK_END)
            if fd.tell() == 0:
                fd.write(b"\0")
                fd.flush()
            fd.seek(0)
            mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            try:
                msvcrt.locking(fd.fileno(), mode, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            acquired = True
        yield acquired
    finally:
        if fd is not None:
            if acquired:
                try:
                    if fcntl is not None:
                        fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
                    elif msvcrt is not None:
                        fd.seek(0)
                        msvcrt.locking(fd.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            try:
                fd.close()
            except OSError:
                pass


def _read_state_unlocked():
    """Read shared JSON state file; returns a fresh dict with defaults."""
    state = dict(_DEFAULT_PROGRESS)
    try:
        if os.path.exists(STATE_FILE_PATH):
            with open(STATE_FILE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                state.update(data)
    except (OSError, ValueError) as e:
        log.debug("read scrape state fallback to defaults: %s", e)
    return state


def _write_state_unlocked(state):
    """Atomically write JSON state via temp file + os.replace."""
    state["updated_at"] = time.time()
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix="doujinhub_prog_", suffix=".tmp", dir=_TEMP_DIR
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        for _attempt in range(3):
            try:
                os.replace(tmp_path, STATE_FILE_PATH)
                tmp_path = None
                break
            except PermissionError:
                time.sleep(0.02)
        if tmp_path is not None:
            os.replace(tmp_path, STATE_FILE_PATH)
            tmp_path = None
    except OSError as e:
        log.warning("atomic write scrape state failed: %s", e)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _sync_memory_state(state):
    global SCRAPE_CANCEL_FLAG
    for key in ("is_running", "task", "current", "total", "message", "error"):
        SCRAPE_PROGRESS[key] = state.get(key, _DEFAULT_PROGRESS[key])
    SCRAPE_CANCEL_FLAG = bool(state.get("cancel", False))


def set_progress(is_running=False, task=None, current=None, total=None, message=None, error=""):
    """Thread-safe and multi-worker-safe progress updater."""
    with _PROGRESS_LOCK:
        with _file_lock(STATE_LOCK_PATH, blocking=True):
            state = _read_state_unlocked()
            if not is_running:
                state["is_running"] = False
                state["task"] = ""
                state["current"] = 0
                state["total"] = 0
                state["message"] = ""
                state["error"] = error or ""
                state["cancel"] = False
            else:
                state["is_running"] = True
                if task is not None:
                    state["task"] = task
                if current is not None:
                    state["current"] = current
                if total is not None:
                    state["total"] = total
                if message is not None:
                    state["message"] = message
                state["error"] = error or ""
            _write_state_unlocked(state)
            _sync_memory_state(state)


def get_progress():
    """Thread-safe and multi-worker-safe progress reader — returns a snapshot dict."""
    with _PROGRESS_LOCK:
        state = _read_state_unlocked()
        _sync_memory_state(state)
        return {
            "is_running": bool(state.get("is_running", False)),
            "task": state.get("task", ""),
            "current": int(state.get("current", 0) or 0),
            "total": int(state.get("total", 0) or 0),
            "message": state.get("message", ""),
            "error": state.get("error", ""),
        }


def cancel_scrape():
    """Signal all workers to cancel the currently running scrape."""
    with _PROGRESS_LOCK:
        with _file_lock(STATE_LOCK_PATH, blocking=True):
            state = _read_state_unlocked()
            state["cancel"] = True
            _write_state_unlocked(state)
            _sync_memory_state(state)


def is_cancelled():
    """Check cross-process cancel flag."""
    with _PROGRESS_LOCK:
        state = _read_state_unlocked()
        _sync_memory_state(state)
        return bool(state.get("cancel", False))


def cleanup_stuck_jobs(app):
    """Mark any running ScrapeLog as failed and reset shared progress state."""
    set_progress(is_running=False)
    with app.app_context():
        stuck = ScrapeLog.query.filter_by(status="running").all()
        for s in stuck:
            s.status = "failed"
            s.message = "Aborted due to server restart or manual cleanup."
            s.finished_at = datetime.utcnow()
        if stuck:
            db.session.commit()
        return len(stuck)


# =====================================================================
# HTTP Session builder with pooling & retries
# =====================================================================

def create_http_session(user_agent=None, referer=None):
    """Build a pooled requests.Session with urllib3 Retry backoff."""
    session = requests.Session()
    retry_kwargs = dict(
        total=3,
        connect=3,
        read=3,
        backoff_factor=0.6,
        status_forcelist=[429, 500, 502, 503, 504],
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    try:
        retry = Retry(allowed_methods=frozenset(["GET", "HEAD"]), **retry_kwargs)
    except TypeError:
        # Older urllib3 compatibility
        retry = Retry(method_whitelist=frozenset(["GET", "HEAD"]), **retry_kwargs)

    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    headers = {
        "User-Agent": user_agent or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "th,en;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    session.headers.update(headers)
    return session


# =====================================================================
# Parsing utilities
# =====================================================================

def slugify(text):
    if not text:
        return ""
    s = re.sub(r"[^\w\u0E00-\u0E7F-]+", "-", text, flags=re.UNICODE).strip("-").lower()
    return s[:180] or "x"


def _make_soup(html):
    """Parse HTML with lxml, falling back gracefully to html.parser."""
    try:
        return BeautifulSoup(html or "", "lxml")
    except Exception:
        return BeautifulSoup(html or "", "html.parser")


def _normalize_image_url(raw_src, base_url):
    """Clean and normalize an image URL; returns None if invalid/data URI."""
    if not raw_src:
        return None
    src = str(raw_src).strip()
    if not src or src.startswith(("data:", "javascript:", "about:", "#")):
        return None
    # Handle srcset-like strings accidentally passed in
    if " " in src and not src.startswith("http"):
        src = src.split()[0]
    joined = urljoin(base_url, src)
    parsed = urlparse(joined)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    # Strip fragment while preserving path and query
    normalized = urlunparse((
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        parsed.params,
        parsed.query,
        "",
    ))
    return normalized


# Series detection: parts inside parentheses or brackets that look like a parody
SERIES_RE = re.compile(r"\(([^()]+)\)")
ARTIST_RE = re.compile(r"\[([^\[\]]+)\]")


class MikuScraper:
    # Slugs that are site navigation, not chapter content
    _SKIP_SLUGS = frozenset([
        "genre", "page", "wp-content", "wp-login.php", "wp-admin", "wp-json",
        "category", "tag", "author", "feed", "sitemap", "sitemap.xml",
        "contact", "about", "search", "privacy-policy", "terms", "dmca",
        "login", "register", "bookmarks", "history",
    ])
    _SKIP_EXTENSIONS = (
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico",
        ".css", ".js", ".xml", ".json", ".pdf", ".zip", ".php",
    )
    _IMG_EXCLUDE_SUBSTRS = (
        "/uploads/thumbnail/", "smilies", "emoji", "avatar", "logo",
        "/pic/", "/banner/", "/ads/", "/icon/",
    )

    def __init__(self, base_url="https://miku-doujin.com", user_agent=None, delay=0.6, timeout=(10, 25)):
        self.base_url = base_url.rstrip("/")
        self._base_netloc = urlparse(self.base_url).netloc.lower()
        self.delay = max(0.0, float(delay))
        self.timeout = timeout
        self.session = create_http_session(
            user_agent=user_agent,
            referer=self.base_url + "/",
        )

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass

    def sleep_polite(self):
        """Polite rate-limiting delay with jitter; exits early if cancelled."""
        if self.delay <= 0 or is_cancelled():
            return
        jitter = random.uniform(0.05, 0.35)
        time.sleep(self.delay + jitter)

    def get(self, url, **kw):
        """Resilient HTTP GET using pooled session + retry adapter."""
        timeout = kw.pop("timeout", self.timeout)
        try:
            r = self.session.get(url, timeout=timeout, **kw)
            if r.status_code == 200:
                # Force UTF-8 decoding (miku-doujin serves UTF-8 sometimes without charset)
                r.encoding = "utf-8"
                return r
            if r.status_code == 404:
                log.info("GET %s -> 404 Not Found", url)
            else:
                log.warning("GET %s -> HTTP %s", url, r.status_code)
            return None
        except requests.Timeout:
            log.warning("GET %s timed out (timeout=%s)", url, timeout)
            return None
        except requests.RequestException as e:
            log.warning("GET %s network error: %s", url, e)
            return None
        except Exception as e:
            log.warning("GET %s unexpected error: %s", url, e)
            return None

    # -------- Listing --------
    def parse_listing(self, html):
        """Parse homepage / pagination -> deduplicated list of chapter dicts."""
        soup = _make_soup(html)
        items = []
        seen = {}  # slug -> index in items

        def _try_add(href, title_hint=""):
            if not href:
                return
            href = href.strip()
            if not href or href.startswith(("#", "javascript:", "mailto:")):
                return
            full_url = urljoin(self.base_url + "/", href)
            parsed = urlparse(full_url)
            if parsed.scheme not in ("http", "https"):
                return
            if parsed.netloc.lower() != self._base_netloc:
                return
            # Only keep clean slug paths without query/fragment
            if parsed.query or parsed.fragment:
                return
            path = parsed.path.rstrip("/")
            parts = [p for p in path.split("/") if p]
            if not parts:
                return
            # Reject paths rooted in non-chapter sections
            if parts[0].lower() in self._SKIP_SLUGS:
                return
            final_slug = parts[-1]
            lower_slug = final_slug.lower()
            if lower_slug in self._SKIP_SLUGS:
                return
            if lower_slug.startswith("page") and lower_slug[4:].isdigit():
                return
            if lower_slug.endswith(self._SKIP_EXTENSIONS):
                return

            clean_title = " ".join((title_hint or "").split())[:512]
            if final_slug in seen:
                # Upgrade empty title if a later selector had a better title
                idx = seen[final_slug]
                if not items[idx]["title"] and clean_title:
                    items[idx]["title"] = clean_title
                return

            canonical = f"{self.base_url}/{final_slug}/"
            seen[final_slug] = len(items)
            items.append({"url": canonical, "slug": final_slug, "title": clean_title})

        # Priority 1: standard WordPress article/post link selectors
        for sel in (
            "article a[href]", ".post-title a[href]", ".entry-title a[href]",
            ".item-title a[href]", "h2 a[href]", "h3 a[href]",
            ".thumb a[href]", ".cover a[href]", ".thumbnail a[href]",
        ):
            for a in soup.select(sel):
                href = a.get("href", "")
                img = a.find("img")
                title = (
                    a.get("title")
                    or a.get_text(strip=True)
                    or (img.get("alt", "") if img else "")
                )
                _try_add(href, title)

        # Priority 2: fallback – scan ALL anchors for same-domain chapter links
        if not items:
            for a in soup.select("a[href]"):
                href = a.get("href", "")
                img = a.find("img")
                title = (
                    a.get("title")
                    or a.get_text(strip=True)
                    or (img.get("alt", "") if img else "")
                )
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
        soup = _make_soup(r.text)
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
            m = re.search(r"[/?&]page[/=](\d+)", href)
            if m:
                nums.append(int(m.group(1)))

        # Method 3: any link with a page query/path parameter
        for a in soup.select("a[href]"):
            href = a.get("href", "")
            m = re.search(r"[/?&]page[/=](\d+)", href)
            if m:
                nums.append(int(m.group(1)))

        return max(nums) if nums else None

    # -------- Detail --------
    def parse_detail(self, html, source_url):
        soup = _make_soup(html)

        # Title (defensive cascade)
        title = ""
        title_el = soup.select_one("h1.entry-title, h1.post-title, h1, .post-title")
        if title_el:
            title = " ".join(title_el.get_text(strip=True).split())
        if not title:
            og_title = soup.find("meta", property="og:title")
            if og_title and og_title.get("content"):
                title = " ".join(og_title["content"].split())
        if not title and soup.title and soup.title.string:
            title = " ".join(soup.title.string.split())

        # Description (defensive cascade)
        description = ""
        desc_el = soup.select_one(".entry-content p, .post-content p, article p")
        if desc_el:
            description = desc_el.get_text(strip=True)
        if not description:
            meta_desc = soup.find("meta", attrs={"name": "description"})
            if meta_desc and meta_desc.get("content"):
                description = meta_desc["content"].strip()

        # Images - real chapter images live under /uploads/<id>/...
        # exclude ads (/pic/) and thumbnails (/uploads/thumbnail/)
        imgs = []
        seen_imgs = set()
        for img in soup.find_all("img"):
            raw_src = (
                img.get("data-src")
                or img.get("data-lazy-src")
                or img.get("data-original")
                or img.get("src")
            )
            src = _normalize_image_url(raw_src, source_url or self.base_url)
            if not src:
                continue
            low = src.lower()
            if "/uploads/" not in low:
                continue
            if any(ex in low for ex in self._IMG_EXCLUDE_SUBSTRS):
                continue
            if src in seen_imgs:
                continue
            seen_imgs.add(src)
            imgs.append(src)

        # Genre tags (defensive selectors)
        genres = []
        seen_genres = set()
        for a in soup.select("a[href*='/genre/'], a[rel='tag'], .genres a"):
            name = " ".join(a.get_text(strip=True).split())
            if name and name.lower() not in seen_genres:
                seen_genres.add(name.lower())
                genres.append(name[:128])

        # Cover = normalized og:image or first chapter image
        cover = None
        og = soup.find("meta", property="og:image")
        if og and og.get("content"):
            cover = _normalize_image_url(og["content"], source_url or self.base_url)
        if not cover and imgs:
            cover = imgs[0]

        # Series & artist from title
        series_name = None
        artist = None
        m = SERIES_RE.search(title or "")
        if m:
            series_name = m.group(1).strip()[:255] or None
        a = ARTIST_RE.search(title or "")
        if a:
            artist = a.group(1).strip()[:255] or None

        # Posted date
        posted_at = None
        time_el = soup.select_one("time[datetime]")
        if time_el and time_el.get("datetime"):
            dt_raw = time_el["datetime"].strip()
            try:
                posted_at = datetime.fromisoformat(dt_raw.replace("Z", "+00:00")).replace(tzinfo=None)
            except Exception:
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                    try:
                        posted_at = datetime.strptime(dt_raw[:19], fmt)
                        break
                    except ValueError:
                        continue

        return {
            "title": title[:512],
            "description": description,
            "cover_url": cover[:512] if cover else None,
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
        manga = Manga.query.filter(
            (Manga.slug == slug) | (Manga.source_url == data["source_url"])
        ).first()
        created = False
        if not manga:
            manga = Manga(slug=slug, source_url=data["source_url"], title=data["title"] or slug)
            db.session.add(manga)
            created = True

        manga.title = (data["title"] or manga.title or slug)[:512]
        manga.source_url = data["source_url"]
        manga.cover_url = data.get("cover_url") or manga.cover_url
        manga.description = data.get("description") or manga.description
        manga.artist = data.get("artist") or manga.artist
        manga.parody = data.get("series") or manga.parody
        manga.posted_at = data.get("posted_at") or manga.posted_at
        imgs = data.get("images") or []
        if imgs or created:
            manga.page_count = len(imgs)

        # Series
        if data.get("series"):
            sname = data["series"][:255]
            sslug = slugify(sname) or sname.lower()[:180]
            series = Series.query.filter(
                (Series.slug == sslug) | (Series.name == sname)
            ).first()
            if not series:
                series = Series(name=sname, slug=sslug, cover_url=data.get("cover_url"))
                db.session.add(series)
                db.session.flush()
            manga.series_id = series.id

        db.session.flush()

        # Tags (genres + artist) — batch lookup existing tags to reduce queries
        wanted_tags = []  # list of (type, name, slug)
        for g in data.get("genres") or []:
            gslug = slugify(g) or g.lower()[:160]
            wanted_tags.append(("genre", g[:128], gslug[:160]))
        if data.get("artist"):
            aname = data["artist"][:128]
            aslug = slugify(aname) or aname.lower()[:160]
            wanted_tags.append(("artist", aname, aslug[:160]))

        # Deduplicate wanted tags by (type, slug)
        uniq_wanted = {}
        for ttype, tname, tslug in wanted_tags:
            uniq_wanted.setdefault((ttype, tslug), tname)

        tag_objs = []
        if uniq_wanted:
            slugs_needed = list({tslug for _, tslug in uniq_wanted})
            existing_tags = Tag.query.filter(Tag.slug.in_(slugs_needed)).all()
            existing_map = {(t.type, t.slug): t for t in existing_tags}
            for (ttype, tslug), tname in uniq_wanted.items():
                tag = existing_map.get((ttype, tslug))
                if not tag:
                    tag = Tag(type=ttype, name=tname, slug=tslug)
                    db.session.add(tag)
                    db.session.flush()
                    existing_map[(ttype, tslug)] = tag
                tag_objs.append(tag)
        manga.tags = tag_objs

        # Pages: only (re)write if count differs; batch add
        if imgs:
            current_page_count = (
                db.session.query(func.count(Page.id))
                .filter(Page.manga_id == manga.id)
                .scalar()
                or 0
            )
            if current_page_count != len(imgs):
                Page.query.filter_by(manga_id=manga.id).delete(synchronize_session=False)
                db.session.flush()
                db.session.add_all([
                    Page(manga_id=manga.id, page_number=i, image_url=src[:512])
                    for i, src in enumerate(imgs, start=1)
                ])

        return manga, created


# =====================================================================
# Helpers for safe DB finalization
# =====================================================================

def _finalize_scrape_log(log_id, status, items_added=None, items_updated=None, message=None):
    """Safely update ScrapeLog even after a prior session rollback."""
    try:
        log_row = db.session.get(ScrapeLog, log_id)
        if not log_row:
            return
        log_row.status = status
        if items_added is not None:
            log_row.items_added = items_added
        if items_updated is not None:
            log_row.items_updated = items_updated
        if message is not None:
            log_row.message = str(message)[:1000]
        log_row.finished_at = datetime.utcnow()
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        log.exception("Failed to finalize ScrapeLog #%s: %s", log_id, e)


def _get_complete_slugs(slugs):
    """Return set of slugs that already exist in Manga with all pages stored."""
    if not slugs:
        return set()
    rows = (
        db.session.query(
            Manga.slug,
            Manga.page_count,
            func.count(Page.id).label("stored_pages"),
        )
        .outerjoin(Page, Page.manga_id == Manga.id)
        .filter(Manga.slug.in_(list(slugs)))
        .group_by(Manga.id, Manga.slug, Manga.page_count)
        .all()
    )
    return {
        slug for slug, page_count, stored_pages in rows
        if page_count and stored_pages == page_count
    }


# =====================================================================
# Scrape jobs
# =====================================================================

def run_scrape(app, max_pages=2, max_items=None):
    """Run scrape inside app context. Multi-thread and multi-worker safe."""
    if not _SCRAPE_LOCK.acquire(blocking=False):
        log.info("scrape already running in this process, skip")
        return {"added": 0, "updated": 0, "status": "skipped"}
    try:
        with _file_lock(JOB_LOCK_PATH, blocking=False) as acquired:
            if not acquired:
                log.info("scrape already running in another worker, skip")
                return {"added": 0, "updated": 0, "status": "skipped"}
            return _run_scrape_locked(app, max_pages=max_pages, max_items=max_items)
    finally:
        _SCRAPE_LOCK.release()


def _run_scrape_locked(app, max_pages=2, max_items=None):
    set_progress(is_running=True, task="Quick Scrape", current=0, total=0, message="Initializing...")
    with app.app_context():
        log_row = ScrapeLog(status="running", started_at=datetime.utcnow())
        db.session.add(log_row)
        db.session.commit()
        log_id = log_row.id

        added = 0
        updated = 0
        failed = 0
        final_status = "success"
        final_message = ""

        scraper = MikuScraper(
            base_url=app.config["SCRAPER_BASE_URL"],
            user_agent=app.config["SCRAPER_USER_AGENT"],
        )
        try:
            collected = []
            for p in range(1, max_pages + 1):
                if is_cancelled():
                    final_status = "failed"
                    final_message = "Canceled by user"
                    break
                set_progress(is_running=True, message=f"Fetching listing page {p}/{max_pages}...")
                items = scraper.fetch_listing(p)
                collected.extend(items)
                scraper.sleep_polite()

            # Deduplicate by slug (preserving order)
            uniq = {}
            for it in collected:
                slug = it["slug"]
                if slug not in uniq:
                    uniq[slug] = it

            # Bulk-skip slugs already completely stored in DB before fetching detail pages
            complete_slugs = _get_complete_slugs(uniq.keys())
            pending_items = [
                (slug, item) for slug, item in uniq.items()
                if slug not in complete_slugs
            ]
            if max_items:
                pending_items = pending_items[:max_items]

            total_items = len(pending_items)
            set_progress(is_running=True, current=0, total=total_items, message=f"Found {total_items} new/incomplete items")

            processed = 0
            for slug, item in pending_items:
                if is_cancelled():
                    final_status = "failed"
                    final_message = "Canceled by user"
                    break

                processed += 1
                set_progress(is_running=True, current=processed, total=total_items, message=f"Processing: {slug[:35]}")

                detail = scraper.fetch_detail(item["url"])
                if not detail:
                    failed += 1
                    scraper.sleep_polite()
                    continue

                # Per-item transaction with deadlock retry & clean rollback on error
                saved = False
                item_failed = False
                for attempt in range(3):
                    try:
                        _, created = scraper.upsert_manga(detail, slug)
                        db.session.commit()
                        saved = True
                        if created:
                            added += 1
                        else:
                            updated += 1
                        break
                    except OperationalError as oe:
                        db.session.rollback()
                        if "1213" in str(oe) or "deadlock" in str(oe).lower():
                            log.warning("deadlock on %s, retry %d", slug, attempt + 1)
                            time.sleep(0.5 + attempt)
                            continue
                        log.error("DB OperationalError on %s: %s", slug, oe)
                        item_failed = True
                        failed += 1
                        break
                    except Exception as ex:
                        db.session.rollback()
                        log.error("Failed to save %s: %s", slug, ex)
                        item_failed = True
                        failed += 1
                        break
                if not saved and not item_failed:
                    log.error("giving up on %s after deadlocks", slug)
                    failed += 1

                scraper.sleep_polite()

            if final_status == "success":
                final_message = f"pages={max_pages} processed={processed} failed={failed}"
        except Exception as e:
            db.session.rollback()
            final_status = "failed"
            final_message = str(e)[:1000]
            log.exception("scrape failed")
        finally:
            scraper.close()
            _finalize_scrape_log(
                log_id,
                status=final_status,
                items_added=added,
                items_updated=updated,
                message=final_message,
            )
            set_progress(is_running=False)
        return {"added": added, "updated": updated, "failed": failed, "status": final_status}


# =====================================================================
# Link-only crawl + on-demand fetch from SourceLink queue
# =====================================================================

def crawl_all_links(app, max_pages=None, stop_when_no_new=True):
    """Walk listing pages and persist link list to source_links (slug+url+title)."""
    if not _SCRAPE_LOCK.acquire(blocking=False):
        return {"discovered": 0, "status": "skipped"}
    try:
        with _file_lock(JOB_LOCK_PATH, blocking=False) as acquired:
            if not acquired:
                return {"discovered": 0, "status": "skipped"}
            return _crawl_all_links_locked(app, max_pages=max_pages, stop_when_no_new=stop_when_no_new)
    finally:
        _SCRAPE_LOCK.release()


def _crawl_all_links_locked(app, max_pages=None, stop_when_no_new=True):
    set_progress(is_running=True, task="Crawl All Links", current=0, total=0, message="Detecting pages...")
    with app.app_context():
        log_row = ScrapeLog(status="running", started_at=datetime.utcnow(), message="crawl_links")
        db.session.add(log_row)
        db.session.commit()
        log_id = log_row.id

        scraper = MikuScraper(
            base_url=app.config["SCRAPER_BASE_URL"],
            user_agent=app.config["SCRAPER_USER_AGENT"],
        )
        discovered = 0
        page = 1
        no_items_streak = 0
        no_new_streak = 0
        final_status = "success"
        final_message = ""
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
            while page <= hard_limit:
                if is_cancelled():
                    final_status = "failed"
                    final_message = "Canceled by user"
                    break
                set_progress(is_running=True, current=page, total=hard_limit, message=f"Crawling page {page}...")
                items = scraper.fetch_listing(page)
                if not items:
                    no_items_streak += 1
                    if no_items_streak >= 3:
                        log.info("3 consecutive empty pages — stopping crawl")
                        break
                    page += 1
                    scraper.sleep_polite()
                    continue
                no_items_streak = 0

                # Bulk lookup existing SourceLinks for this page
                page_slugs = [it["slug"] for it in items]
                existing_rows = SourceLink.query.filter(SourceLink.slug.in_(page_slugs)).all()
                existing_by_slug = {row.slug: row for row in existing_rows}

                new_in_page = 0
                new_objs = []
                for it in items:
                    slug = it["slug"]
                    existing = existing_by_slug.get(slug)
                    if existing:
                        if not existing.title and it.get("title"):
                            existing.title = it["title"][:512]
                        continue
                    sl = SourceLink(
                        slug=slug,
                        url=it["url"][:512],
                        title=(it.get("title") or "")[:512],
                        status="pending",
                    )
                    new_objs.append(sl)
                    existing_by_slug[slug] = sl
                    new_in_page += 1

                if new_objs:
                    try:
                        db.session.add_all(new_objs)
                        db.session.commit()
                        discovered += new_in_page
                    except Exception as batch_err:
                        db.session.rollback()
                        log.warning("Batch insert failed on page %d (%s); falling back to per-item", page, batch_err)
                        for sl in new_objs:
                            try:
                                if not SourceLink.query.filter_by(slug=sl.slug).first():
                                    db.session.add(sl)
                                    db.session.commit()
                                    discovered += 1
                            except Exception:
                                db.session.rollback()
                else:
                    # Commit any title backfills
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()

                log.info(
                    "crawl page %d: items=%d new=%d total_discovered=%d",
                    page, len(items), new_in_page, discovered,
                )
                if stop_when_no_new and new_in_page == 0:
                    no_new_streak += 1
                    if no_new_streak >= 3:
                        log.info("stop_when_no_new: 3 consecutive pages with no new links")
                        break
                else:
                    no_new_streak = 0
                page += 1
                scraper.sleep_polite()

            if final_status == "success":
                final_message = f"crawl_links pages={page - 1}/{total_pages or '?'} new={discovered}"
        except Exception as e:
            db.session.rollback()
            final_status = "failed"
            final_message = f"crawl_links: {e}"[:1000]
            log.exception("crawl_links failed")
        finally:
            scraper.close()
            _finalize_scrape_log(
                log_id,
                status=final_status,
                items_added=discovered,
                message=final_message,
            )
            set_progress(is_running=False)
        return {"discovered": discovered, "pages": page - 1, "status": final_status}


def fetch_links(app, link_ids=None, limit=50):
    """Fetch detail + images for SourceLink rows. If link_ids None: take pending."""
    if not _SCRAPE_LOCK.acquire(blocking=False):
        return {"fetched": 0, "status": "skipped"}
    try:
        with _file_lock(JOB_LOCK_PATH, blocking=False) as acquired:
            if not acquired:
                return {"fetched": 0, "status": "skipped"}
            return _fetch_links_locked(app, link_ids=link_ids, limit=limit)
    finally:
        _SCRAPE_LOCK.release()


def _fetch_links_locked(app, link_ids=None, limit=50):
    set_progress(is_running=True, task="Fetch Links", current=0, total=0, message="Preparing queue...")
    with app.app_context():
        log_row = ScrapeLog(status="running", started_at=datetime.utcnow(), message="fetch_links")
        db.session.add(log_row)
        db.session.commit()
        log_id = log_row.id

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
        # Snapshot lightweight tuples so session rollbacks never expire/detach loop objects
        link_rows = [(sl.id, sl.slug, sl.url) for sl in q.all()]

        fetched = 0
        failed = 0
        final_status = "success"
        final_message = ""
        total_links = len(link_rows)
        set_progress(is_running=True, current=0, total=total_links, message=f"Queued {total_links} links")

        try:
            for idx, (sl_id, sl_slug, sl_url) in enumerate(link_rows, 1):
                if is_cancelled():
                    final_status = "failed"
                    final_message = "Canceled by user"
                    break

                set_progress(is_running=True, current=idx, total=total_links, message=f"Fetching: {sl_slug[:35]}")
                detail = scraper.fetch_detail(sl_url)
                if not detail:
                    try:
                        sl = db.session.get(SourceLink, sl_id)
                        if sl:
                            sl.status = "failed"
                            sl.error = "fetch_detail returned None"
                            sl.fetched_at = datetime.utcnow()
                            db.session.commit()
                    except Exception:
                        db.session.rollback()
                    failed += 1
                    scraper.sleep_polite()
                    continue

                saved = False
                last_err = None
                for attempt in range(3):
                    try:
                        m, _ = scraper.upsert_manga(detail, sl_slug)
                        db.session.flush()
                        sl = db.session.get(SourceLink, sl_id)
                        if sl:
                            sl.manga_id = m.id
                            sl.status = "fetched"
                            sl.fetched_at = datetime.utcnow()
                            sl.error = None
                        db.session.commit()
                        fetched += 1
                        saved = True
                        break
                    except OperationalError as oe:
                        db.session.rollback()
                        last_err = str(oe)
                        if "1213" in last_err or "deadlock" in last_err.lower():
                            log.warning("deadlock fetching %s, retry %d", sl_slug, attempt + 1)
                            time.sleep(0.5 + attempt)
                            continue
                        break
                    except Exception as ex:
                        db.session.rollback()
                        last_err = str(ex)
                        break

                if not saved:
                    failed += 1
                    try:
                        sl = db.session.get(SourceLink, sl_id)
                        if sl:
                            sl.status = "failed"
                            sl.error = (last_err or "Unknown error")[:500]
                            sl.fetched_at = datetime.utcnow()
                            db.session.commit()
                    except Exception:
                        db.session.rollback()

                scraper.sleep_polite()

            if final_status == "success":
                final_message = f"fetch_links ok={fetched} failed={failed}"
        except Exception as e:
            db.session.rollback()
            final_status = "failed"
            final_message = f"fetch_links: {e}"[:1000]
            log.exception("fetch_links failed")
        finally:
            scraper.close()
            _finalize_scrape_log(
                log_id,
                status=final_status,
                items_added=fetched,
                items_updated=failed,
                message=final_message,
            )
            set_progress(is_running=False)
        return {"fetched": fetched, "failed": failed, "status": final_status}


def reset_all_data(app):
    """Wipe scraped data (manga, pages, tags, series, links, favorites, history). Keeps users."""
    set_progress(is_running=False)
    tables = [
        "favorites",
        "reading_history",
        "view_logs",
        "manga_tags",
        "pages",
        "source_links",
        "manga",
        "tags",
        "series",
        "scrape_logs",
    ]
    with app.app_context():
        from sqlalchemy import text
        dialect = db.engine.dialect.name
        if dialect == "mysql":
            try:
                db.session.execute(text("SET FOREIGN_KEY_CHECKS=0"))
                for t in tables:
                    db.session.execute(text(f"TRUNCATE TABLE `{t}`"))
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            finally:
                try:
                    db.session.execute(text("SET FOREIGN_KEY_CHECKS=1"))
                    db.session.commit()
                except Exception:
                    db.session.rollback()
        else:
            try:
                for t in tables:
                    db.session.execute(text(f'DELETE FROM "{t}"'))
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
        return {"status": "ok"}
