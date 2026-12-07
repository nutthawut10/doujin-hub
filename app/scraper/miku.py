"""
Scraper for https://miku-doujin.com/
- Lists latest doujin from homepage and pagination
- Extracts metadata + images from a chapter page
- Auto-groups by genre tag, artist, and series (parsed from title)
- Smart 3-way deduplication (Complete -> Skip, Incomplete -> Auto-Repair, New -> Insert)
- Bounded concurrent HTTP fetching with per-host rate limiter & circuit breaker
- Multi-worker safe progress tracking & cancellation via atomic JSON state file
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime
import json
import logging
import os
import random
import re
import tempfile
import threading
import time
from urllib.parse import urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup
import requests
from requests.adapters import HTTPAdapter
from sqlalchemy import exists, func, or_
from sqlalchemy.exc import OperationalError
from urllib3.util.retry import Retry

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
    "mode": "",
    "task": "",
    "current": 0,
    "total": 0,
    "added": 0,
    "updated": 0,
    "repaired": 0,
    "skipped": 0,
    "failed": 0,
    "speed_per_min": 0.0,
    "eta_sec": None,
    "elapsed_sec": 0.0,
    "message": "",
    "error": "",
    "cancel": False,
    "cancel_requested": False,
    "started_at": 0.0,
    "updated_at": 0.0,
}

# Kept in sync in-memory for backward compatibility
SCRAPE_PROGRESS = {
    "is_running": False,
    "mode": "",
    "task": "",
    "current": 0,
    "total": 0,
    "added": 0,
    "updated": 0,
    "repaired": 0,
    "skipped": 0,
    "failed": 0,
    "speed_per_min": 0.0,
    "eta_sec": None,
    "elapsed_sec": 0.0,
    "message": "",
    "error": "",
    "cancel_requested": False,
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


def _compute_timing_metrics(state):
    """Compute elapsed_sec, speed_per_min, and eta_sec from live state."""
    if not state.get("is_running"):
        return 0.0, 0.0, None
    started_at = float(state.get("started_at") or 0.0)
    if started_at <= 0.0:
        return 0.0, 0.0, None
    elapsed_sec = round(max(0.0, time.time() - started_at), 1)
    current = int(state.get("current") or 0)
    total = int(state.get("total") or 0)
    if current > 0 and elapsed_sec >= 0.5:
        speed_per_min = round((current / elapsed_sec) * 60.0, 1)
        if total > current and speed_per_min > 0:
            eta_sec = int(round(((total - current) / speed_per_min) * 60.0))
        elif total > 0 and current >= total:
            eta_sec = 0
        else:
            eta_sec = None
    else:
        speed_per_min = 0.0
        eta_sec = None
    return elapsed_sec, speed_per_min, eta_sec


def _sync_memory_state(state):
    global SCRAPE_CANCEL_FLAG
    elapsed_sec, speed_per_min, eta_sec = _compute_timing_metrics(state)
    cancel_flag = bool(state.get("cancel", False) or state.get("cancel_requested", False))
    SCRAPE_PROGRESS["is_running"] = bool(state.get("is_running", False))
    SCRAPE_PROGRESS["mode"] = state.get("mode", "") or ""
    SCRAPE_PROGRESS["task"] = state.get("task", "") or ""
    SCRAPE_PROGRESS["current"] = int(state.get("current", 0) or 0)
    SCRAPE_PROGRESS["total"] = int(state.get("total", 0) or 0)
    SCRAPE_PROGRESS["added"] = int(state.get("added", 0) or 0)
    SCRAPE_PROGRESS["updated"] = int(state.get("updated", 0) or 0)
    SCRAPE_PROGRESS["repaired"] = int(state.get("repaired", 0) or 0)
    SCRAPE_PROGRESS["skipped"] = int(state.get("skipped", 0) or 0)
    SCRAPE_PROGRESS["failed"] = int(state.get("failed", 0) or 0)
    SCRAPE_PROGRESS["speed_per_min"] = speed_per_min
    SCRAPE_PROGRESS["eta_sec"] = eta_sec
    SCRAPE_PROGRESS["elapsed_sec"] = elapsed_sec
    SCRAPE_PROGRESS["message"] = state.get("message", "") or ""
    SCRAPE_PROGRESS["error"] = state.get("error", "") or ""
    SCRAPE_PROGRESS["cancel_requested"] = cancel_flag
    SCRAPE_CANCEL_FLAG = cancel_flag


def set_progress(
    is_running=False,
    task=None,
    current=None,
    total=None,
    message=None,
    error="",
    mode=None,
    added=None,
    updated=None,
    repaired=None,
    skipped=None,
    failed=None,
    reset=False,
):
    """Thread-safe and multi-worker-safe progress updater."""
    with _PROGRESS_LOCK:
        with _file_lock(STATE_LOCK_PATH, blocking=True):
            state = _read_state_unlocked()
            if not is_running:
                state = dict(_DEFAULT_PROGRESS)
                state["error"] = error or ""
            else:
                if reset or not state.get("is_running"):
                    state = dict(_DEFAULT_PROGRESS)
                    state["is_running"] = True
                    state["started_at"] = time.time()
                else:
                    state["is_running"] = True
                    if not state.get("started_at"):
                        state["started_at"] = time.time()
                if mode is not None:
                    state["mode"] = str(mode)
                if task is not None:
                    state["task"] = str(task)
                if current is not None:
                    state["current"] = int(current)
                if total is not None:
                    state["total"] = int(total)
                if added is not None:
                    state["added"] = int(added)
                if updated is not None:
                    state["updated"] = int(updated)
                if repaired is not None:
                    state["repaired"] = int(repaired)
                if skipped is not None:
                    state["skipped"] = int(skipped)
                if failed is not None:
                    state["failed"] = int(failed)
                if message is not None:
                    state["message"] = str(message)
                state["error"] = error or ""

                elapsed_sec, speed_per_min, eta_sec = _compute_timing_metrics(state)
                state["elapsed_sec"] = elapsed_sec
                state["speed_per_min"] = speed_per_min
                state["eta_sec"] = eta_sec
                state["cancel_requested"] = bool(state.get("cancel", False))

            _write_state_unlocked(state)
            _sync_memory_state(state)


def get_progress():
    """Thread-safe and multi-worker-safe progress reader — returns a snapshot dict."""
    with _PROGRESS_LOCK:
        state = _read_state_unlocked()
        _sync_memory_state(state)
        return dict(SCRAPE_PROGRESS)


def cancel_scrape():
    """Signal all workers to cancel the currently running scrape."""
    with _PROGRESS_LOCK:
        with _file_lock(STATE_LOCK_PATH, blocking=True):
            state = _read_state_unlocked()
            state["cancel"] = True
            state["cancel_requested"] = True
            _write_state_unlocked(state)
            _sync_memory_state(state)


def request_cancel():
    """Alias for cancel_scrape() per shared admin-UI contract."""
    cancel_scrape()


def is_cancelled():
    """Check cross-process cancel flag."""
    with _PROGRESS_LOCK:
        state = _read_state_unlocked()
        _sync_memory_state(state)
        return bool(state.get("cancel", False) or state.get("cancel_requested", False))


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


def _clamp_concurrency(concurrency, default=4):
    try:
        val = int(concurrency)
    except (TypeError, ValueError):
        val = default
    return max(1, min(6, val))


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

    def __init__(
        self,
        base_url="https://miku-doujin.com",
        user_agent=None,
        delay=0.35,
        timeout=(10, 25),
        breaker_threshold=5,
        breaker_cooldown=15.0,
    ):
        self.base_url = base_url.rstrip("/")
        self._base_netloc = urlparse(self.base_url).netloc.lower()
        self.delay = max(0.0, float(delay))
        self.timeout = timeout
        self.session = create_http_session(
            user_agent=user_agent,
            referer=self.base_url + "/",
        )
        # Thread-safe per-host rate limiter + circuit breaker state
        self._rate_lock = threading.Lock()
        self._next_allowed_ts = 0.0
        self._breaker_lock = threading.Lock()
        self._consecutive_errors = 0
        self._breaker_trips = 0
        self._breaker_open_until = 0.0
        self._breaker_threshold = max(1, int(breaker_threshold))
        self._breaker_cooldown = max(0.0, float(breaker_cooldown))

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass

    def _wait_for_rate_and_breaker(self):
        """Coordinate polite per-host pacing and circuit-breaker cooldown across threads."""
        # 1) Circuit breaker cooldown check
        while True:
            with self._breaker_lock:
                remaining = self._breaker_open_until - time.monotonic()
            if remaining <= 0 or is_cancelled():
                break
            time.sleep(min(0.5, remaining))

        # 2) Polite per-host slot reservation (sleep happens outside lock)
        if self.delay <= 0 or is_cancelled():
            return
        jitter = random.uniform(0.02, 0.12)
        interval = self.delay + jitter
        with self._rate_lock:
            now = time.monotonic()
            if now < self._next_allowed_ts:
                wait_for = self._next_allowed_ts - now
                self._next_allowed_ts += interval
            else:
                wait_for = 0.0
                self._next_allowed_ts = now + interval
        if wait_for > 0 and not is_cancelled():
            time.sleep(wait_for)

    def _record_success(self):
        with self._breaker_lock:
            self._consecutive_errors = 0

    def _record_server_error(self, reason=""):
        with self._breaker_lock:
            self._consecutive_errors += 1
            if self._consecutive_errors >= self._breaker_threshold:
                self._breaker_trips += 1
                cooldown = (
                    min(60.0, self._breaker_cooldown * self._breaker_trips)
                    if self.delay > 0
                    else 0.0
                )
                self._breaker_open_until = time.monotonic() + cooldown
                self._consecutive_errors = 0
                log.warning(
                    "Circuit breaker tripped (%s); cooling down %.1fs (trip #%d)",
                    reason,
                    cooldown,
                    self._breaker_trips,
                )

    def sleep_polite(self):
        """Polite rate-limiting delay with jitter; exits early if cancelled."""
        if self.delay <= 0 or is_cancelled():
            return
        jitter = random.uniform(0.05, 0.25)
        time.sleep(self.delay + jitter)

    def get(self, url, **kw):
        """Resilient HTTP GET using pooled session, per-host rate limiter, and circuit breaker."""
        self._wait_for_rate_and_breaker()
        if is_cancelled():
            return None
        timeout = kw.pop("timeout", self.timeout)
        try:
            r = self.session.get(url, timeout=timeout, **kw)
            if r.status_code == 200:
                self._record_success()
                # Force UTF-8 decoding (miku-doujin serves UTF-8 sometimes without charset)
                r.encoding = "utf-8"
                return r
            if r.status_code == 404:
                self._record_success()
                log.info("GET %s -> 404 Not Found", url)
                return None
            if r.status_code == 429 or r.status_code >= 500:
                self._record_server_error(f"HTTP {r.status_code}")
            log.warning("GET %s -> HTTP %s", url, r.status_code)
            return None
        except requests.Timeout:
            self._record_server_error("timeout")
            log.warning("GET %s timed out (timeout=%s)", url, timeout)
            return None
        except requests.RequestException as e:
            self._record_server_error(str(e)[:80])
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
        """Pure HTTP fetch + BeautifulSoup parse (thread-safe, zero DB access)."""
        r = self.get(url)
        if not r:
            return None
        return self.parse_detail(r.text, url)

    # -------- Persist (main thread only) --------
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
# Smart 3-Way Deduplication & Incomplete Detection Helpers
# =====================================================================

def _incomplete_manga_filter():
    """SQLAlchemy filter matching any Manga with missing pages or missing cover."""
    has_pages = exists().where(Page.manga_id == Manga.id)
    return or_(
        Manga.page_count.is_(None),
        Manga.page_count <= 0,
        Manga.cover_url.is_(None),
        func.trim(Manga.cover_url) == "",
        ~has_pages,
    )


def is_manga_incomplete(manga_id_or_row):
    """Return True if the Manga has page_count <= 0, 0 Page rows, or empty cover_url."""
    if isinstance(manga_id_or_row, Manga):
        manga = manga_id_or_row
    else:
        manga = db.session.get(Manga, int(manga_id_or_row))
    if not manga:
        return True
    if (manga.page_count or 0) <= 0:
        return True
    if not (manga.cover_url or "").strip():
        return True
    actual_pages = (
        db.session.query(func.count(Page.id))
        .filter(Page.manga_id == manga.id)
        .scalar()
        or 0
    )
    return actual_pages == 0


def count_incomplete_manga():
    """Return exact count of Manga with page_count <= 0, 0 Page rows, or empty cover_url."""
    return int(
        db.session.query(func.count(Manga.id))
        .filter(_incomplete_manga_filter())
        .scalar()
        or 0
    )


def _classify_slugs_bulk(slugs):
    """Bulk-classify slugs into 'new', 'incomplete', or 'complete'.

    Returns dict: slug -> {"state": "new"|"incomplete"|"complete", "manga_id": int|None}.
    Uses a single LEFT JOIN + GROUP BY query per chunk (zero N+1 queries).
    """
    slug_list = list(dict.fromkeys(slugs))
    result = {s: {"state": "new", "manga_id": None} for s in slug_list}
    if not slug_list:
        return result

    chunk_size = 500
    for i in range(0, len(slug_list), chunk_size):
        chunk = slug_list[i:i + chunk_size]
        rows = (
            db.session.query(
                Manga.slug,
                Manga.id,
                Manga.page_count,
                Manga.cover_url,
                func.count(Page.id).label("actual_pages"),
            )
            .outerjoin(Page, Page.manga_id == Manga.id)
            .filter(Manga.slug.in_(chunk))
            .group_by(Manga.id, Manga.slug, Manga.page_count, Manga.cover_url)
            .all()
        )
        for slug, manga_id, page_count, cover_url, actual_pages in rows:
            is_complete = (
                (page_count or 0) > 0
                and (actual_pages or 0) > 0
                and bool((cover_url or "").strip())
            )
            result[slug] = {
                "state": "complete" if is_complete else "incomplete",
                "manga_id": manga_id,
            }
    return result


def _get_complete_slugs(slugs):
    """Backward-compatible helper returning set of slugs that are Complete Duplicates."""
    classified = _classify_slugs_bulk(slugs)
    return {s for s, info in classified.items() if info["state"] == "complete"}


def _iter_concurrent_detail_fetches(scraper, work_items, concurrency=4):
    """Fetch detail pages concurrently in bounded chunks; yields (item, detail_or_None).

    Workers ONLY execute pure HTTP GET + BeautifulSoup parse (`scraper.fetch_detail`).
    All SQLAlchemy DB writes remain serialized on the caller's main thread.
    """
    if not work_items:
        return
    workers = _clamp_concurrency(concurrency)
    if workers == 1 or len(work_items) == 1:
        for item in work_items:
            if is_cancelled():
                break
            yield item, scraper.fetch_detail(item["url"])
        return

    chunk_size = max(workers * 3, 12)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for start in range(0, len(work_items), chunk_size):
            if is_cancelled():
                break
            chunk = work_items[start:start + chunk_size]
            future_map = {
                pool.submit(scraper.fetch_detail, item["url"]): item
                for item in chunk
            }
            for fut in as_completed(future_map):
                item = future_map[fut]
                try:
                    detail = fut.result()
                except Exception as ex:
                    log.warning("worker fetch_detail failed for %s: %s", item.get("url"), ex)
                    detail = None
                yield item, detail
                if is_cancelled():
                    for pending_fut in future_map:
                        pending_fut.cancel()
                    break


# =====================================================================
# Helpers for safe DB finalization & per-item persistence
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


def _persist_manga_with_retry(scraper, detail, slug, source_link_id=None):
    """Commit upsert_manga (and optional SourceLink update) with deadlock retry.

    Returns (ok_bool, created_bool, manga_id_or_None, error_str_or_None).
    """
    last_err = None
    for attempt in range(3):
        try:
            manga, created = scraper.upsert_manga(detail, slug)
            db.session.flush()
            manga_id = manga.id
            if source_link_id is not None:
                sl = db.session.get(SourceLink, source_link_id)
                if sl:
                    sl.manga_id = manga_id
                    sl.status = "fetched"
                    sl.fetched_at = datetime.utcnow()
                    sl.error = None
            db.session.commit()
            return True, created, manga_id, None
        except OperationalError as oe:
            db.session.rollback()
            last_err = str(oe)
            if "1213" in last_err or "deadlock" in last_err.lower():
                log.warning("deadlock on %s, retry %d", slug, attempt + 1)
                time.sleep(0.5 + attempt)
                continue
            log.error("DB OperationalError on %s: %s", slug, oe)
            return False, False, None, last_err
        except Exception as ex:
            db.session.rollback()
            last_err = str(ex)
            log.error("Failed to save %s: %s", slug, ex)
            return False, False, None, last_err
    return False, False, None, last_err or "deadlock retries exhausted"


# =====================================================================
# Scrape jobs
# =====================================================================

def run_scrape(app, max_pages=None, max_items=None, pages=None, concurrency=4):
    """Run smart quick-sync scrape inside app context. Multi-thread and multi-worker safe.

    Accepts either `pages` or legacy `max_pages` (default 2).
    """
    effective_pages = pages if pages is not None else (max_pages if max_pages is not None else 2)
    try:
        effective_pages = max(1, int(effective_pages))
    except (TypeError, ValueError):
        effective_pages = 2
    effective_concurrency = _clamp_concurrency(concurrency)

    if not _SCRAPE_LOCK.acquire(blocking=False):
        log.info("scrape already running in this process, skip")
        return {
            "added": 0, "updated": 0, "repaired": 0,
            "skipped": 0, "failed": 0, "status": "skipped",
        }
    try:
        with _file_lock(JOB_LOCK_PATH, blocking=False) as acquired:
            if not acquired:
                log.info("scrape already running in another worker, skip")
                return {
                    "added": 0, "updated": 0, "repaired": 0,
                    "skipped": 0, "failed": 0, "status": "skipped",
                }
            return _run_scrape_locked(
                app,
                max_pages=effective_pages,
                max_items=max_items,
                concurrency=effective_concurrency,
            )
    finally:
        _SCRAPE_LOCK.release()


def _run_scrape_locked(app, max_pages=2, max_items=None, concurrency=4):
    set_progress(
        is_running=True,
        mode="quick",
        task="Quick Sync",
        current=0,
        total=0,
        message="Initializing...",
        reset=True,
    )
    with app.app_context():
        log_row = ScrapeLog(status="running", started_at=datetime.utcnow())
        db.session.add(log_row)
        db.session.commit()
        log_id = log_row.id

        added = 0
        updated = 0
        repaired = 0
        skipped = 0
        failed = 0
        early_stopped_page = None
        pages_scanned = 0
        final_status = "success"
        final_message = ""

        scraper = MikuScraper(
            base_url=app.config["SCRAPER_BASE_URL"],
            user_agent=app.config["SCRAPER_USER_AGENT"],
        )
        try:
            seen_slugs = set()
            work_items = []  # dicts: {slug, url, title, state}

            for p in range(1, max_pages + 1):
                if is_cancelled():
                    final_status = "failed"
                    final_message = "Canceled by user"
                    break
                set_progress(
                    is_running=True,
                    skipped=skipped,
                    message=f"Scanning listing page {p}/{max_pages}...",
                )
                items = scraper.fetch_listing(p)
                pages_scanned = p
                if not items:
                    log.info("Listing page %d returned 0 items", p)
                    continue

                # Deduplicate within this page and across earlier pages
                page_unique = []
                for it in items:
                    slug = it["slug"]
                    if slug not in seen_slugs:
                        seen_slugs.add(slug)
                        page_unique.append(it)

                if not page_unique:
                    continue

                classified = _classify_slugs_bulk([it["slug"] for it in page_unique])
                page_new = 0
                page_incomplete = 0
                page_complete = 0

                for it in page_unique:
                    slug = it["slug"]
                    state = classified[slug]["state"]
                    if state == "complete":
                        page_complete += 1
                        skipped += 1
                    elif state == "incomplete":
                        page_incomplete += 1
                        work_items.append({
                            "slug": slug,
                            "url": it["url"],
                            "title": it.get("title", ""),
                            "state": "incomplete",
                        })
                    else:
                        page_new += 1
                        work_items.append({
                            "slug": slug,
                            "url": it["url"],
                            "title": it.get("title", ""),
                            "state": "new",
                        })

                if page_new == 0 and page_incomplete == 0 and page_complete > 0:
                    early_stopped_page = p
                    log.info("all duplicates on page %d — stopping early", p)
                    set_progress(
                        is_running=True,
                        skipped=skipped,
                        message=f"All duplicates on page {p} — stopping early",
                    )
                    break

            if max_items:
                work_items = work_items[:max_items]

            total_items = len(work_items)
            set_progress(
                is_running=True,
                current=0,
                total=total_items,
                added=added,
                updated=updated,
                repaired=repaired,
                skipped=skipped,
                failed=failed,
                message=f"Fetching {total_items} new/incomplete items (skipped {skipped} complete)...",
            )

            processed = 0
            if final_status == "success" and work_items:
                for item, detail in _iter_concurrent_detail_fetches(
                    scraper, work_items, concurrency=concurrency
                ):
                    if is_cancelled():
                        final_status = "failed"
                        final_message = "Canceled by user"
                        break

                    processed += 1
                    slug = item["slug"]
                    if not detail:
                        failed += 1
                    else:
                        ok, created, _, _ = _persist_manga_with_retry(scraper, detail, slug)
                        if not ok:
                            failed += 1
                        elif item["state"] == "incomplete":
                            repaired += 1
                            updated += 1
                        elif created:
                            added += 1
                        else:
                            updated += 1

                    set_progress(
                        is_running=True,
                        current=processed,
                        total=total_items,
                        added=added,
                        updated=updated,
                        repaired=repaired,
                        skipped=skipped,
                        failed=failed,
                        message=f"Processed: {slug[:35]}",
                    )

            if final_status == "success":
                early_note = f" early_stop=page_{early_stopped_page}" if early_stopped_page else ""
                final_message = (
                    f"pages={pages_scanned}/{max_pages} added={added} repaired={repaired} "
                    f"skipped={skipped} failed={failed}{early_note}"
                )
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
        return {
            "added": added,
            "updated": updated,
            "repaired": repaired,
            "skipped": skipped,
            "failed": failed,
            "early_stopped": early_stopped_page is not None,
            "status": final_status,
        }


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
    set_progress(
        is_running=True,
        mode="crawl",
        task="Crawl All Links",
        current=0,
        total=0,
        message="Detecting pages...",
        reset=True,
    )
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
        skipped = 0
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
                set_progress(
                    is_running=True,
                    current=page,
                    total=hard_limit,
                    added=discovered,
                    skipped=skipped,
                    message=f"Crawling page {page}/{hard_limit}...",
                )
                items = scraper.fetch_listing(page)
                if not items:
                    no_items_streak += 1
                    if no_items_streak >= 3:
                        log.info("3 consecutive empty pages — stopping crawl")
                        break
                    page += 1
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
                        skipped += 1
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


def fetch_pending_links(app, limit=50, concurrency=4):
    """Fetch detail + images for pending SourceLink rows (with 3-way dedup & concurrency)."""
    return fetch_links(
        app,
        link_ids=None,
        limit=limit,
        concurrency=concurrency,
        mode="fetch_pending",
        task_label="Fetch Pending Links",
    )


def fetch_selected_links(app, link_ids, concurrency=4):
    """Fetch detail + images for specifically selected SourceLink IDs."""
    return fetch_links(
        app,
        link_ids=link_ids,
        limit=None,
        concurrency=concurrency,
        mode="fetch_selected",
        task_label="Fetch Selected Links",
    )


def fetch_links(app, link_ids=None, limit=50, concurrency=4, mode=None, task_label=None):
    """Fetch detail + images for SourceLink rows. If link_ids None: take pending."""
    if not _SCRAPE_LOCK.acquire(blocking=False):
        return {
            "fetched": 0, "added": 0, "updated": 0, "repaired": 0,
            "skipped": 0, "failed": 0, "status": "skipped",
        }
    try:
        with _file_lock(JOB_LOCK_PATH, blocking=False) as acquired:
            if not acquired:
                return {
                    "fetched": 0, "added": 0, "updated": 0, "repaired": 0,
                    "skipped": 0, "failed": 0, "status": "skipped",
                }
            return _fetch_links_locked(
                app,
                link_ids=link_ids,
                limit=limit,
                concurrency=_clamp_concurrency(concurrency),
                mode=mode or ("fetch_selected" if link_ids else "fetch_pending"),
                task_label=task_label or ("Fetch Selected Links" if link_ids else "Fetch Pending Links"),
            )
    finally:
        _SCRAPE_LOCK.release()


def _fetch_links_locked(
    app,
    link_ids=None,
    limit=50,
    concurrency=4,
    mode="fetch_pending",
    task_label="Fetch Pending Links",
):
    set_progress(
        is_running=True,
        mode=mode,
        task=task_label,
        current=0,
        total=0,
        message="Preparing queue...",
        reset=True,
    )
    with app.app_context():
        log_row = ScrapeLog(status="running", started_at=datetime.utcnow(), message=mode)
        db.session.add(log_row)
        db.session.commit()
        log_id = log_row.id

        scraper = MikuScraper(
            base_url=app.config["SCRAPER_BASE_URL"],
            user_agent=app.config["SCRAPER_USER_AGENT"],
        )

        fetched = 0
        added = 0
        updated = 0
        repaired = 0
        skipped = 0
        failed = 0
        final_status = "success"
        final_message = ""

        try:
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
            total_links = len(link_rows)

            # Smart 3-way dedup before issuing HTTP requests
            classified = _classify_slugs_bulk([slug for _, slug, _ in link_rows])
            work_items = []
            processed = 0

            for sl_id, sl_slug, sl_url in link_rows:
                info = classified[sl_slug]
                if info["state"] == "complete":
                    skipped += 1
                    processed += 1
                    try:
                        sl = db.session.get(SourceLink, sl_id)
                        if sl:
                            sl.status = "fetched"
                            sl.manga_id = info["manga_id"]
                            sl.fetched_at = datetime.utcnow()
                            sl.error = None
                    except Exception:
                        db.session.rollback()
                else:
                    work_items.append({
                        "sl_id": sl_id,
                        "slug": sl_slug,
                        "url": sl_url,
                        "state": info["state"],
                    })

            if skipped > 0:
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            set_progress(
                is_running=True,
                current=processed,
                total=total_links,
                added=added,
                updated=updated,
                repaired=repaired,
                skipped=skipped,
                failed=failed,
                message=f"Queued {len(work_items)} to fetch ({skipped} complete skipped)",
            )

            for item, detail in _iter_concurrent_detail_fetches(
                scraper, work_items, concurrency=concurrency
            ):
                if is_cancelled():
                    final_status = "failed"
                    final_message = "Canceled by user"
                    break

                processed += 1
                sl_id = item["sl_id"]
                sl_slug = item["slug"]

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
                else:
                    ok, created, _, last_err = _persist_manga_with_retry(
                        scraper, detail, sl_slug, source_link_id=sl_id
                    )
                    if ok:
                        fetched += 1
                        if item["state"] == "incomplete":
                            repaired += 1
                            updated += 1
                        elif created:
                            added += 1
                        else:
                            updated += 1
                    else:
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

                set_progress(
                    is_running=True,
                    current=processed,
                    total=total_links,
                    added=added,
                    updated=updated,
                    repaired=repaired,
                    skipped=skipped,
                    failed=failed,
                    message=f"Fetched: {sl_slug[:35]}",
                )

            if final_status == "success":
                final_message = (
                    f"{mode} added={added} repaired={repaired} skipped={skipped} failed={failed}"
                )
        except Exception as e:
            db.session.rollback()
            final_status = "failed"
            final_message = f"{mode}: {e}"[:1000]
            log.exception("%s failed", mode)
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
        return {
            "fetched": fetched,
            "added": added,
            "updated": updated,
            "repaired": repaired,
            "skipped": skipped,
            "failed": failed,
            "status": final_status,
        }


# =====================================================================
# Repair Incomplete Manga & Retry Failed Links
# =====================================================================

def repair_incomplete_manga(app, limit=50, concurrency=4):
    """Find incomplete Manga in DB, re-fetch their source_url concurrently, and restore pages/cover."""
    if not _SCRAPE_LOCK.acquire(blocking=False):
        return {"repaired": 0, "updated": 0, "failed": 0, "total": 0, "status": "skipped"}
    try:
        with _file_lock(JOB_LOCK_PATH, blocking=False) as acquired:
            if not acquired:
                return {"repaired": 0, "updated": 0, "failed": 0, "total": 0, "status": "skipped"}
            return _repair_incomplete_manga_locked(
                app,
                limit=limit,
                concurrency=_clamp_concurrency(concurrency),
            )
    finally:
        _SCRAPE_LOCK.release()


def _repair_incomplete_manga_locked(app, limit=50, concurrency=4):
    set_progress(
        is_running=True,
        mode="repair",
        task="Repair Incomplete",
        current=0,
        total=0,
        message="Scanning incomplete manga...",
        reset=True,
    )
    with app.app_context():
        log_row = ScrapeLog(status="running", started_at=datetime.utcnow(), message="repair_incomplete")
        db.session.add(log_row)
        db.session.commit()
        log_id = log_row.id

        scraper = MikuScraper(
            base_url=app.config["SCRAPER_BASE_URL"],
            user_agent=app.config["SCRAPER_USER_AGENT"],
        )

        repaired = 0
        failed = 0
        total_targets = 0
        final_status = "success"
        final_message = ""

        try:
            q = (
                Manga.query
                .filter(_incomplete_manga_filter())
                .order_by(Manga.id.desc())
            )
            if limit:
                q = q.limit(int(limit))
            targets = [
                {"manga_id": m.id, "slug": m.slug, "url": m.source_url}
                for m in q.all()
                if m.source_url
            ]
            total_targets = len(targets)

            set_progress(
                is_running=True,
                current=0,
                total=total_targets,
                repaired=0,
                failed=0,
                message=f"Found {total_targets} incomplete manga to repair",
            )

            processed = 0
            for item, detail in _iter_concurrent_detail_fetches(
                scraper, targets, concurrency=concurrency
            ):
                if is_cancelled():
                    final_status = "failed"
                    final_message = "Canceled by user"
                    break

                processed += 1
                slug = item["slug"]
                if not detail:
                    failed += 1
                else:
                    ok, _, manga_id, _ = _persist_manga_with_retry(scraper, detail, slug)
                    if ok and manga_id and not is_manga_incomplete(manga_id):
                        repaired += 1
                    else:
                        failed += 1

                set_progress(
                    is_running=True,
                    current=processed,
                    total=total_targets,
                    updated=repaired,
                    repaired=repaired,
                    failed=failed,
                    message=f"Repairing: {slug[:35]}",
                )

            if final_status == "success":
                final_message = f"repair_incomplete total={total_targets} repaired={repaired} failed={failed}"
        except Exception as e:
            db.session.rollback()
            final_status = "failed"
            final_message = f"repair_incomplete: {e}"[:1000]
            log.exception("repair_incomplete failed")
        finally:
            scraper.close()
            _finalize_scrape_log(
                log_id,
                status=final_status,
                items_added=0,
                items_updated=repaired,
                message=final_message,
            )
            set_progress(is_running=False)
        return {
            "repaired": repaired,
            "updated": repaired,
            "failed": failed,
            "total": total_targets,
            "status": final_status,
        }


def retry_failed_links(app, limit=50, concurrency=4):
    """Reset up to `limit` failed SourceLink rows to pending and fetch them concurrently."""
    with app.app_context():
        q = (
            SourceLink.query
            .filter(SourceLink.status == "failed")
            .order_by(SourceLink.id.asc())
        )
        if limit:
            q = q.limit(int(limit))
        failed_rows = q.all()
        if not failed_rows:
            return {
                "reset": 0,
                "fetched": 0,
                "added": 0,
                "updated": 0,
                "repaired": 0,
                "skipped": 0,
                "failed": 0,
                "status": "success",
            }
        reset_ids = []
        for sl in failed_rows:
            sl.status = "pending"
            sl.error = None
            reset_ids.append(sl.id)
        db.session.commit()

    res = fetch_links(
        app,
        link_ids=reset_ids,
        limit=None,
        concurrency=_clamp_concurrency(concurrency),
        mode="retry_failed",
        task_label="Retry Failed Links",
    )
    res["reset"] = len(reset_ids)
    return res


def reset_all_data(app):
    """Wipe scraped data (manga, pages, tags, series, links, favorites, history). Keeps users & settings."""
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
