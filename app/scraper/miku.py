"""
Scraper for https://miku-doujin.com/
- Lists latest doujin from homepage/pagination and full-site /sitemap.xml
- Extracts metadata + images from single-chapter AND multi-episode series pages
- Scopes metadata strictly inside .sr-card-body (zero sidebar tag pollution)
- Auto-groups by genre tag, artist, character, and series/parody
- Smart 3-way deduplication (Complete -> Skip, Incomplete -> Auto-Repair, New -> Insert)
- Clean HTTP 404/deleted-post handling (marks deleted/polluted links skipped instead of endless retry)
- Bounded concurrent HTTP fetching with per-host rate limiter & circuit breaker
- Multi-worker safe progress tracking, PID liveness auto-recovery & structured recent_logs
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import ctypes
from datetime import datetime, timedelta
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
from sqlalchemy import and_, exists, func, or_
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

RECENT_LOGS_MAX = 30
_AUTO_RECOVER_MSG = "งานหยุดกะทันหัน (auto-recovered)"

_DEFAULT_PROGRESS = {
    "is_running": False,
    "pid": None,
    "mode": "",
    "task": "",
    "current": 0,
    "total": 0,
    "current_title": "",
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
    "recent_logs": [],
    "started_at": 0.0,
    "updated_at": 0.0,
}

# Kept in sync in-memory for backward compatibility
SCRAPE_PROGRESS = {
    "is_running": False,
    "pid": None,
    "mode": "",
    "task": "",
    "current": 0,
    "total": 0,
    "current_title": "",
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
    "recent_logs": [],
}
SCRAPE_CANCEL_FLAG = False


# =====================================================================
# OS PID Liveness Check (POSIX + Windows)
# =====================================================================

def is_pid_alive(pid) -> bool:
    """Return True if an OS process with the given PID is currently alive."""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False

    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
        if not handle:
            err = kernel32.GetLastError()
            return err == ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)

    # POSIX
    try:
        os.kill(pid_int, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False

    # On Linux, treat zombie processes as dead so crashed children auto-recover
    stat_path = f"/proc/{pid_int}/stat"
    if os.path.exists(stat_path):
        try:
            with open(stat_path, "r", encoding="utf-8", errors="ignore") as f:
                stat_txt = f.read()
            rparen = stat_txt.rfind(")")
            if rparen != -1:
                fields = stat_txt[rparen + 2:].split()
                if fields and fields[0] == "Z":
                    return False
        except OSError:
            pass
    return True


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


def _normalize_log_level(level: str) -> str:
    s = str(level or "info").strip().lower()
    if s in ("ok", "success"):
        return "ok"
    if s in ("warn", "warning"):
        return "warn"
    if s in ("err", "error", "danger", "critical"):
        return "err"
    return "info"


def _make_log_entry(level: str, msg: str) -> dict:
    return {
        "ts": datetime.now().strftime("%H:%M:%S"),
        "level": _normalize_log_level(level),
        "msg": str(msg or "")[:240],
    }


def _read_state_unlocked():
    """Read shared JSON state file; returns a fresh dict with defaults."""
    state = dict(_DEFAULT_PROGRESS)
    state["recent_logs"] = []
    try:
        if os.path.exists(STATE_FILE_PATH):
            with open(STATE_FILE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                state.update(data)
                logs = state.get("recent_logs")
                state["recent_logs"] = list(logs[-RECENT_LOGS_MAX:]) if isinstance(logs, list) else []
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
    raw_pid = state.get("pid")
    try:
        pid_val = int(raw_pid) if raw_pid else None
    except (TypeError, ValueError):
        pid_val = None
    logs = state.get("recent_logs")
    logs_copy = list(logs[-RECENT_LOGS_MAX:]) if isinstance(logs, list) else []

    SCRAPE_PROGRESS["is_running"] = bool(state.get("is_running", False))
    SCRAPE_PROGRESS["pid"] = pid_val
    SCRAPE_PROGRESS["mode"] = state.get("mode", "") or ""
    SCRAPE_PROGRESS["task"] = state.get("task", "") or ""
    SCRAPE_PROGRESS["current"] = int(state.get("current", 0) or 0)
    SCRAPE_PROGRESS["total"] = int(state.get("total", 0) or 0)
    SCRAPE_PROGRESS["current_title"] = state.get("current_title", "") or ""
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
    SCRAPE_PROGRESS["recent_logs"] = logs_copy
    SCRAPE_CANCEL_FLAG = cancel_flag


def append_scrape_log(level: str, msg: str):
    """Append a structured log entry to the shared progress ring buffer."""
    entry = _make_log_entry(level, msg)
    with _PROGRESS_LOCK:
        with _file_lock(STATE_LOCK_PATH, blocking=True):
            state = _read_state_unlocked()
            logs = list(state.get("recent_logs") or [])
            logs.append(entry)
            state["recent_logs"] = logs[-RECENT_LOGS_MAX:]
            _write_state_unlocked(state)
            _sync_memory_state(state)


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
    current_title=None,
    pid=None,
    log_entry=None,
    reset=False,
):
    """Thread-safe and multi-worker-safe progress updater."""
    with _PROGRESS_LOCK:
        with _file_lock(STATE_LOCK_PATH, blocking=True):
            state = _read_state_unlocked()
            prev_logs = list(state.get("recent_logs") or [])
            if not is_running:
                final_logs = [] if reset else prev_logs
                if log_entry:
                    final_logs.append(_make_log_entry(log_entry[0], log_entry[1]))
                    final_logs = final_logs[-RECENT_LOGS_MAX:]
                state = dict(_DEFAULT_PROGRESS)
                state["recent_logs"] = final_logs
                if message is not None:
                    state["message"] = str(message)
                state["error"] = error or ""
            else:
                if reset or not state.get("is_running"):
                    state = dict(_DEFAULT_PROGRESS)
                    state["is_running"] = True
                    state["started_at"] = time.time()
                    state["recent_logs"] = []
                    state["pid"] = int(pid) if pid else os.getpid()
                else:
                    state["is_running"] = True
                    if not state.get("started_at"):
                        state["started_at"] = time.time()
                    if pid is not None:
                        state["pid"] = int(pid)
                    elif not state.get("pid"):
                        state["pid"] = os.getpid()

                if mode is not None:
                    state["mode"] = str(mode)
                if task is not None:
                    state["task"] = str(task)
                if current is not None:
                    state["current"] = int(current)
                if total is not None:
                    state["total"] = int(total)
                if current_title is not None:
                    state["current_title"] = str(current_title)[:200]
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
                if log_entry:
                    logs = list(state.get("recent_logs") or [])
                    logs.append(_make_log_entry(log_entry[0], log_entry[1]))
                    state["recent_logs"] = logs[-RECENT_LOGS_MAX:]
                state["error"] = error or ""

                elapsed_sec, speed_per_min, eta_sec = _compute_timing_metrics(state)
                state["elapsed_sec"] = elapsed_sec
                state["speed_per_min"] = speed_per_min
                state["eta_sec"] = eta_sec
                state["cancel_requested"] = bool(state.get("cancel", False))

            _write_state_unlocked(state)
            _sync_memory_state(state)


def get_progress():
    """Thread-safe and multi-worker-safe progress reader with PID liveness auto-recovery."""
    with _PROGRESS_LOCK:
        state = _read_state_unlocked()
        if state.get("is_running") and state.get("pid"):
            dead_pid = state["pid"]
            if not is_pid_alive(dead_pid):
                with _file_lock(STATE_LOCK_PATH, blocking=True):
                    state = _read_state_unlocked()
                    if state.get("is_running") and state.get("pid") == dead_pid and not is_pid_alive(dead_pid):
                        logs = list(state.get("recent_logs") or [])
                        logs.append(_make_log_entry("warn", f"{_AUTO_RECOVER_MSG} (PID {dead_pid} ไม่อยู่แล้ว)"))
                        state["is_running"] = False
                        state["pid"] = None
                        state["cancel"] = False
                        state["cancel_requested"] = False
                        state["message"] = _AUTO_RECOVER_MSG
                        state["recent_logs"] = logs[-RECENT_LOGS_MAX:]
                        _write_state_unlocked(state)
                        log.warning("Auto-recovered dead scraper worker PID %s", dead_pid)
        _sync_memory_state(state)
        snap = dict(SCRAPE_PROGRESS)
        snap["recent_logs"] = list(SCRAPE_PROGRESS["recent_logs"])
        return snap


def cancel_scrape():
    """Signal all workers to cancel the currently running scrape."""
    with _PROGRESS_LOCK:
        with _file_lock(STATE_LOCK_PATH, blocking=True):
            state = _read_state_unlocked()
            state["cancel"] = True
            state["cancel_requested"] = True
            if state.get("is_running"):
                logs = list(state.get("recent_logs") or [])
                logs.append(_make_log_entry("warn", "ได้รับคำสั่งหยุดงาน — กำลังยกเลิกอย่างปลอดภัย..."))
                state["recent_logs"] = logs[-RECENT_LOGS_MAX:]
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
    set_progress(
        is_running=False,
        message="เคลียร์งานที่ค้างเรียบร้อย",
        log_entry=("warn", "ผู้ดูแลระบบเคลียร์งานที่ค้าง (cleanup_stuck)"),
    )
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
    """Build a pooled requests.Session with urllib3 Retry backoff and Cloudflare-safe headers."""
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
        retry = Retry(method_whitelist=frozenset(["GET", "HEAD"]), **retry_kwargs)

    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    headers = {
        "User-Agent": user_agent or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "th,en;q=0.8",
        "Connection": "keep-alive",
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
    # Handle srcset-like strings accidentally passed in (take first URL token)
    if "," in src and " " in src:
        src = src.split(",")[0].strip().split()[0]
    elif " " in src and not src.startswith("http"):
        src = src.split()[0]
    joined = urljoin(base_url, src)
    parsed = urlparse(joined)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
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


def _clean_site_title(raw_title: str) -> str:
    """Normalize whitespace and strip site branding suffixes from titles."""
    t = " ".join((raw_title or "").split())
    t = re.sub(r"\s*[-|–—]\s*miku[- ]?doujin(?:\.com)?\s*$", "", t, flags=re.IGNORECASE)
    return t.strip()


def _parse_iso_datetime(raw: str):
    if not raw:
        return None
    dt_raw = raw.strip()
    try:
        dt = datetime.fromisoformat(dt_raw.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except Exception:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(dt_raw[:19], fmt)
            except ValueError:
                continue
    return None


_THAI_REL_DATE_RE = re.compile(
    r"(\d+)\s*(วินาที|นาที|ชั่วโมง|วัน|สัปดาห์|เดือน|ปี)ที่แล้ว"
)


def _parse_thai_relative_date(text: str):
    """Parse relative Thai date strings like 'อัพเดทเมื่อ 4 วันที่แล้ว' into approximate UTC datetime."""
    if not text:
        return None
    m = _THAI_REL_DATE_RE.search(text)
    if not m:
        return None
    amount = int(m.group(1))
    unit = m.group(2)
    now = datetime.utcnow()
    if unit == "วินาที":
        return now - timedelta(seconds=amount)
    if unit == "นาที":
        return now - timedelta(minutes=amount)
    if unit == "ชั่วโมง":
        return now - timedelta(hours=amount)
    if unit == "วัน":
        return now - timedelta(days=amount)
    if unit == "สัปดาห์":
        return now - timedelta(weeks=amount)
    if unit == "เดือน":
        return now - timedelta(days=amount * 30)
    if unit == "ปี":
        return now - timedelta(days=amount * 365)
    return None


# Series detection: parts inside parentheses or brackets that look like a parody
SERIES_RE = re.compile(r"\(([^()]+)\)")
ARTIST_RE = re.compile(r"\[([^\[\]]+)\]")
_EP_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)")
_SITEMAP_URL_RE = re.compile(
    r"<url>(.*?)</url>",
    re.IGNORECASE | re.DOTALL,
)
_SITEMAP_LOC_RE = re.compile(r"<loc>\s*([^<]+?)\s*</loc>", re.IGNORECASE)
_SITEMAP_LASTMOD_RE = re.compile(r"<lastmod>\s*([^<]+?)\s*</lastmod>", re.IGNORECASE)

# Generic / placeholder taxonomy names on miku-doujin.com to ignore
_IGNORE_TAXONOMY_VALUES = frozenset({
    "unknown",
    "โดจินทั่วไป",
    "ทั่วไป",
    "none",
    "n/a",
    "-",
})


class MikuScraper:
    # Slugs that are site navigation / taxonomies, NOT chapter content
    _SKIP_SLUGS = frozenset([
        "genre", "artist", "story", "language", "character", "member",
        "page", "wp-content", "wp-login.php", "wp-admin", "wp-json",
        "category", "tag", "tags", "author", "feed", "sitemap", "sitemap.xml",
        "contact", "contact-us", "ติดต่อเรา", "about", "search",
        "privacy-policy", "terms", "dmca", "login", "register",
        "bookmarks", "history", "robots.txt",
    ])
    _SKIP_EXTENSIONS = (
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico",
        ".css", ".js", ".xml", ".json", ".pdf", ".zip", ".php", ".txt",
    )
    _IMG_EXCLUDE_SUBSTRS = (
        "/uploads/thumbnail/", "smilies", "emoji", "avatar", "logo",
        "/pic/", "/banner/", "/ads/", "/icon/",
    )

    def __init__(
        self,
        base_url="https://miku-doujin.com",
        user_agent=None,
        delay=0.30,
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
        while True:
            with self._breaker_lock:
                remaining = self._breaker_open_until - time.monotonic()
            if remaining <= 0 or is_cancelled():
                break
            time.sleep(min(0.5, remaining))

        if self.delay <= 0 or is_cancelled():
            return
        jitter = random.uniform(0.02, 0.10)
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
        jitter = random.uniform(0.05, 0.20)
        time.sleep(self.delay + jitter)

    def get_with_status(self, url, **kw):
        """Resilient HTTP GET returning (response_or_None, status_str).

        status_str is one of: 'ok', 'not_found', 'cancelled', 'error'.
        """
        self._wait_for_rate_and_breaker()
        if is_cancelled():
            return None, "cancelled"
        timeout = kw.pop("timeout", self.timeout)
        try:
            r = self.session.get(url, timeout=timeout, **kw)
            if r.status_code == 200:
                self._record_success()
                r.encoding = "utf-8"
                return r, "ok"
            if r.status_code in (404, 410):
                self._record_success()
                log.info("GET %s -> %s Not Found", url, r.status_code)
                return None, "not_found"
            if r.status_code in (403, 429) or r.status_code >= 500:
                self._record_server_error(f"HTTP {r.status_code}")
            log.warning("GET %s -> HTTP %s", url, r.status_code)
            return None, "error"
        except requests.Timeout:
            self._record_server_error("timeout")
            log.warning("GET %s timed out (timeout=%s)", url, timeout)
            return None, "error"
        except requests.RequestException as e:
            self._record_server_error(str(e)[:80])
            log.warning("GET %s network error: %s", url, e)
            return None, "error"
        except Exception as e:
            log.warning("GET %s unexpected error: %s", url, e)
            return None, "error"

    def get(self, url, **kw):
        """Backward-compatible HTTP GET returning Response or None."""
        resp, _ = self.get_with_status(url, **kw)
        return resp

    def _is_valid_manga_url(self, full_url):
        """Validate a same-domain single-segment manga URL and return (slug, canonical_url) or None."""
        parsed = urlparse(full_url)
        if parsed.scheme not in ("http", "https"):
            return None
        if parsed.netloc.lower() != self._base_netloc:
            return None
        if parsed.query or parsed.fragment:
            return None
        parts = [p for p in parsed.path.rstrip("/").split("/") if p]
        # Manga pages on miku-doujin.com are ALWAYS single-segment: /<slug>/
        # Multi-segment paths are taxonomies (/genre/X/, /story/X/, /artist/X/) or episodes (/<slug>/ep-1/)
        if len(parts) != 1:
            return None
        slug = parts[0]
        lower_slug = slug.lower()
        if lower_slug in self._SKIP_SLUGS:
            return None
        if lower_slug.startswith("page") and lower_slug[4:].isdigit():
            return None
        if lower_slug.endswith(self._SKIP_EXTENSIONS):
            return None
        return slug, f"{self.base_url}/{slug}/"

    # -------- Listing & Sitemap --------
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
            valid = self._is_valid_manga_url(full_url)
            if not valid:
                return
            final_slug, canonical = valid

            clean_title = " ".join((title_hint or "").split())[:512]
            if final_slug in seen:
                idx = seen[final_slug]
                if not items[idx]["title"] and clean_title:
                    items[idx]["title"] = clean_title
                return

            seen[final_slug] = len(items)
            items.append({"url": canonical, "slug": final_slug, "title": clean_title})

        # Priority 1: actual miku-doujin.com card container (.inz-col) + standard fallbacks
        for sel in (
            ".inz-col a[href]",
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

        # Priority 2: fallback – scan ALL anchors for same-domain single-segment chapter links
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

    def fetch_sitemap(self):
        """Fetch and parse /sitemap.xml for fast, pollution-free full-site URL discovery.

        Returns list of dicts: {'url', 'slug', 'title', 'lastmod'} sorted newest-first.
        """
        url = f"{self.base_url}/sitemap.xml"
        r, status = self.get_with_status(url, timeout=(15, 45))
        if status != "ok" or not r or not r.text:
            return []

        items = []
        seen = set()
        for m in _SITEMAP_URL_RE.finditer(r.text):
            block = m.group(1)
            loc_m = _SITEMAP_LOC_RE.search(block)
            if not loc_m:
                continue
            loc = loc_m.group(1).strip()
            lm_m = _SITEMAP_LASTMOD_RE.search(block)
            lastmod = lm_m.group(1).strip() if lm_m else ""
            valid = self._is_valid_manga_url(loc)
            if not valid:
                continue
            slug, canonical = valid
            if slug in seen:
                continue
            seen.add(slug)
            items.append({
                "url": canonical,
                "slug": slug,
                "title": "",
                "lastmod": lastmod,
            })

        # Sort newest-first by ISO-8601 lastmod when available
        items.sort(key=lambda x: x["lastmod"] or "", reverse=True)
        return items

    def detect_total_pages(self):
        """Detect total listing pages from homepage pagination."""
        r = self.get(self.base_url + "/")
        if not r:
            return None
        soup = _make_soup(r.text)
        nums = []

        # Method 1: <select> dropdown (miku-doujin.com uses select.form-control option)
        for opt in soup.select("select option"):
            txt = (opt.get_text(strip=True) or "").strip()
            if txt.isdigit():
                nums.append(int(txt))
            val = opt.get("value", "")
            m = re.search(r"page=(\d+)", val)
            if m:
                nums.append(int(m.group(1)))

        # Method 2: pagination link numbers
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

    # -------- Detail & Multi-Episode Parsing --------
    def _extract_page_images(self, soup, page_url):
        """Extract ordered, deduplicated reader page images from a chapter or episode page."""
        imgs = []
        seen_imgs = set()

        def _collect(img_tags):
            for img in img_tags:
                raw_src = (
                    img.get("data-src")
                    or img.get("data-lazy-src")
                    or img.get("data-original")
                    or img.get("src")
                    or img.get("srcset")
                )
                src = _normalize_image_url(raw_src, page_url or self.base_url)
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

        # Priority 1: explicit reader image classes (episode pages use img.page-img, single-chapter uses img.lazy)
        priority_imgs = soup.select("img.page-img, img.lazy")
        if priority_imgs:
            _collect(priority_imgs)
        # Priority 2: any remaining <img> under /uploads/ (handles non-classed templates)
        _collect(soup.find_all("img"))
        return imgs

    def _extract_episode_urls(self, soup, source_url):
        """Extract episode reader URLs from table.table-episode in natural reading order (oldest-first)."""
        raw_links = soup.select("table.table-episode tbody tr td a[href]")
        if not raw_links:
            raw_links = soup.select("table.table-episode a[href]")
        if not raw_links:
            return []

        base = source_url or (self.base_url + "/")
        seen = set()
        eps = []
        for a in raw_links:
            href = (a.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:")):
                continue
            full = urljoin(base, href)
            parsed = urlparse(full)
            if parsed.scheme not in ("http", "https"):
                continue
            if parsed.netloc.lower() != self._base_netloc:
                continue
            norm = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
            if not norm.endswith("/"):
                norm += "/"
            if norm in seen:
                continue
            seen.add(norm)
            eps.append(norm)

        if len(eps) <= 1:
            return eps

        # Site lists episodes newest-first -> reverse first, then sort numerically by ep slug when possible
        eps.reverse()

        def _ep_sort_key(item):
            idx, ep_url = item
            ep_seg = ep_url.rstrip("/").rsplit("/", 1)[-1].lower()
            m = _EP_NUM_RE.search(ep_seg)
            if m:
                try:
                    return (0, float(m.group(1)), idx)
                except ValueError:
                    pass
            return (1, 0.0, idx)

        return [u for _, u in sorted(enumerate(eps), key=_ep_sort_key)]

    def parse_detail(self, html, source_url):
        """Parse detail landing page HTML into metadata, images, and episode_urls."""
        soup = _make_soup(html)
        meta_scope = soup.select_one(".sr-card-body")

        # --- Title ---
        # CRITICAL: Do NOT check generic <h1> first! On miku-doujin.com,
        # <h1 class="card-header"> is the Story/Parody banner (e.g. "โดจินทั่วไป").
        title = ""
        og_title = soup.find("meta", property="og:title")
        if og_title and og_title.get("content"):
            title = _clean_site_title(og_title["content"])
        if not title and meta_scope is not None and meta_scope.parent is not None:
            hdr = meta_scope.parent.select_one(".card-header")
            if hdr:
                title = _clean_site_title(hdr.get_text(" ", strip=True))
        if not title and soup.title and soup.title.string:
            title = _clean_site_title(soup.title.string)
        if not title:
            title_el = soup.select_one("h1.entry-title, h1.post-title, h1, .post-title")
            if title_el:
                candidate = _clean_site_title(title_el.get_text(" ", strip=True))
                if candidate.lower() not in _IGNORE_TAXONOMY_VALUES:
                    title = candidate

        # --- Description ---
        description = ""
        if meta_scope is not None:
            desc_el = meta_scope.select_one("p")
            if desc_el:
                description = " ".join(desc_el.get_text(" ", strip=True).split())
        if not description:
            desc_el = soup.select_one(".entry-content p, .post-content p, article p")
            if desc_el:
                description = " ".join(desc_el.get_text(" ", strip=True).split())
        if not description:
            meta_desc = soup.find("meta", attrs={"name": "description"})
            if meta_desc and meta_desc.get("content"):
                description = meta_desc["content"].strip()

        # --- Images & Episodes ---
        imgs = self._extract_page_images(soup, source_url)
        episode_urls = self._extract_episode_urls(soup, source_url)

        # --- Metadata scoped strictly inside .sr-card-body (zero sidebar pollution!) ---
        genres = []
        seen_genres = set()
        artist = None
        series_name = None
        characters = []
        seen_chars = set()

        if meta_scope is not None:
            for a in meta_scope.select("a[href*='/genre/']"):
                name = " ".join(a.get_text(strip=True).split())
                if name and name.lower() not in _IGNORE_TAXONOMY_VALUES and name.lower() not in seen_genres:
                    seen_genres.add(name.lower())
                    genres.append(name[:128])

            for a in meta_scope.select("a[href*='/artist/']"):
                name = " ".join(a.get_text(strip=True).split())
                if name and name.lower() not in _IGNORE_TAXONOMY_VALUES:
                    artist = name[:255]
                    break

            for a in meta_scope.select("a[href*='/story/']"):
                name = " ".join(a.get_text(strip=True).split())
                if name and name.lower() not in _IGNORE_TAXONOMY_VALUES:
                    series_name = name[:255]
                    break

            for a in meta_scope.select("a[href*='/character/']"):
                name = " ".join(a.get_text(strip=True).split())
                if name and name.lower() not in _IGNORE_TAXONOMY_VALUES and name.lower() not in seen_chars:
                    seen_chars.add(name.lower())
                    characters.append(name[:128])
        else:
            # Fallback for non-standard / fixture HTML without .sr-card-body
            for a in soup.select("a[href*='/genre/'], a[rel='tag'], .genres a"):
                name = " ".join(a.get_text(strip=True).split())
                if name and name.lower() not in _IGNORE_TAXONOMY_VALUES and name.lower() not in seen_genres:
                    seen_genres.add(name.lower())
                    genres.append(name[:128])

        # Fallback artist/series from title brackets/parens ONLY if not found in .sr-card-body
        if not artist:
            a_match = ARTIST_RE.search(title or "")
            if a_match:
                cand = a_match.group(1).strip()[:255]
                if cand and cand.lower() not in _IGNORE_TAXONOMY_VALUES:
                    artist = cand
        if not series_name:
            title_no_brackets = ARTIST_RE.sub("", title or "")
            s_match = SERIES_RE.search(title_no_brackets)
            if s_match:
                cand = s_match.group(1).strip()[:255]
                # Avoid misclassifying "(ArtistName)" in Thai titles as a series
                if cand and cand.lower() not in _IGNORE_TAXONOMY_VALUES:
                    if not artist or cand.lower() not in artist.lower():
                        series_name = cand

        # --- Cover = normalized og:image or first chapter image ---
        cover = None
        og = soup.find("meta", property="og:image")
        if og and og.get("content"):
            cover = _normalize_image_url(og["content"], source_url or self.base_url)
        if not cover and imgs:
            cover = imgs[0]

        # --- Posted date ---
        posted_at = None
        time_el = soup.select_one("time[datetime]")
        if time_el and time_el.get("datetime"):
            posted_at = _parse_iso_datetime(time_el["datetime"])
        if posted_at is None and meta_scope is not None:
            dt_small = meta_scope.select_one(".sr-post-header small")
            if dt_small:
                posted_at = _parse_thai_relative_date(dt_small.get_text(" ", strip=True))

        return {
            "title": title[:512],
            "description": description,
            "cover_url": cover[:512] if cover else None,
            "images": imgs,
            "episode_urls": episode_urls,
            "episodes_fetched": 0,
            "genres": genres,
            "characters": characters,
            "series": series_name,
            "artist": artist,
            "posted_at": posted_at,
            "source_url": source_url,
        }

    def fetch_detail_result(self, url):
        """Pure HTTP fetch + parse (thread-safe, zero DB access).

        Supports both single-chapter pages and multi-episode series pages
        (automatically follows table.table-episode links when landing page has 0 images).
        Returns (detail_dict_or_None, status_str) where status_str is 'ok'|'not_found'|'cancelled'|'error'.
        """
        r, status = self.get_with_status(url)
        if status != "ok" or not r:
            return None, status

        detail = self.parse_detail(r.text, url)

        # Multi-episode series support: landing page has 0 images & an episode table
        if not detail["images"] and detail.get("episode_urls"):
            combined_imgs = []
            seen_imgs = set()
            eps_fetched = 0
            for ep_url in detail["episode_urls"]:
                if is_cancelled():
                    return None, "cancelled"
                ep_resp, ep_status = self.get_with_status(ep_url)
                if ep_status != "ok" or not ep_resp:
                    continue
                eps_fetched += 1
                ep_soup = _make_soup(ep_resp.text)
                for img_url in self._extract_page_images(ep_soup, ep_url):
                    if img_url not in seen_imgs:
                        seen_imgs.add(img_url)
                        combined_imgs.append(img_url)
            detail["images"] = combined_imgs
            detail["episodes_fetched"] = eps_fetched
            if not detail.get("cover_url") and combined_imgs:
                detail["cover_url"] = combined_imgs[0][:512]

        return detail, "ok"

    def fetch_detail(self, url):
        """Backward-compatible wrapper returning detail dict or None."""
        detail, _ = self.fetch_detail_result(url)
        return detail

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
        if imgs:
            manga.is_published = True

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

        # Tags (genres + artist + characters) — batch lookup existing tags to reduce queries
        wanted_tags = []
        for g in data.get("genres") or []:
            gslug = slugify(g) or g.lower()[:160]
            wanted_tags.append(("genre", g[:128], gslug[:160]))
        if data.get("artist"):
            aname = data["artist"][:128]
            aslug = slugify(aname) or aname.lower()[:160]
            wanted_tags.append(("artist", aname, aslug[:160]))
        for ch in data.get("characters") or []:
            cslug = slugify(ch) or ch.lower()[:160]
            wanted_tags.append(("character", ch[:128], cslug[:160]))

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
    """SQLAlchemy filter matching any published Manga with missing pages or missing cover."""
    has_pages = exists().where(Page.manga_id == Manga.id)
    return and_(
        Manga.is_published == True,  # noqa: E712
        or_(
            Manga.page_count.is_(None),
            Manga.page_count <= 0,
            Manga.cover_url.is_(None),
            func.trim(Manga.cover_url) == "",
            ~has_pages,
        ),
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
    """Return exact count of published Manga with page_count <= 0, 0 Page rows, or empty cover_url."""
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
    """Fetch detail pages concurrently in bounded chunks; yields (item, detail_or_None, status_str).

    Workers ONLY execute pure HTTP GET + BeautifulSoup parse (`scraper.fetch_detail_result`).
    All SQLAlchemy DB writes remain serialized on the caller's main thread.
    """
    if not work_items:
        return
    workers = _clamp_concurrency(concurrency)
    if workers == 1 or len(work_items) == 1:
        for item in work_items:
            if is_cancelled():
                break
            detail, status = scraper.fetch_detail_result(item["url"])
            yield item, detail, status
        return

    chunk_size = max(workers * 3, 12)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for start in range(0, len(work_items), chunk_size):
            if is_cancelled():
                break
            chunk = work_items[start:start + chunk_size]
            future_map = {
                pool.submit(scraper.fetch_detail_result, item["url"]): item
                for item in chunk
            }
            for fut in as_completed(future_map):
                item = future_map[fut]
                try:
                    detail, status = fut.result()
                except Exception as ex:
                    log.warning("worker fetch_detail_result failed for %s: %s", item.get("url"), ex)
                    detail, status = None, "error"
                yield item, detail, status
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
        pid=os.getpid(),
        mode="quick",
        task="Quick Sync",
        current=0,
        total=0,
        current_title="",
        message="กำลังเริ่มต้นซิงก์ล่าสุด...",
        log_entry=("info", f"เริ่ม Quick Sync {max_pages} หน้า ({concurrency} threads)"),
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
            work_items = []

            for p in range(1, max_pages + 1):
                if is_cancelled():
                    final_status = "failed"
                    final_message = "Canceled by user"
                    break
                set_progress(
                    is_running=True,
                    skipped=skipped,
                    current_title=f"สแกนหน้ารายการ {p}/{max_pages}",
                    message=f"กำลังสแกนหน้ารายการ {p}/{max_pages}...",
                )
                items = scraper.fetch_listing(p)
                pages_scanned = p
                if not items:
                    log.info("Listing page %d returned 0 items", p)
                    append_scrape_log("warn", f"หน้า {p} ไม่พบรายการ")
                    continue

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

                append_scrape_log(
                    "info",
                    f"หน้า {p}: ใหม่ {page_new}, ซ่อม {page_incomplete}, ข้ามซ้ำ {page_complete}",
                )

                if page_new == 0 and page_incomplete == 0 and page_complete > 0:
                    early_stopped_page = p
                    log.info("all duplicates on page %d — stopping early", p)
                    set_progress(
                        is_running=True,
                        skipped=skipped,
                        message=f"หน้า {p} ซ้ำทั้งหมด — หยุดสแกนเร็ว",
                        log_entry=("info", f"หน้า {p} ซ้ำ 100% — หยุดสแกนอัตโนมัติ"),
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
                message=f"กำลังดึง {total_items} เรื่อง (ข้ามซ้ำ {skipped} เรื่อง)...",
            )

            processed = 0
            if final_status == "success" and work_items:
                for item, detail, status in _iter_concurrent_detail_fetches(
                    scraper, work_items, concurrency=concurrency
                ):
                    if is_cancelled() or status == "cancelled":
                        final_status = "failed"
                        final_message = "Canceled by user"
                        break

                    processed += 1
                    slug = item["slug"]
                    display_title = (detail.get("title") if detail else "") or item.get("title") or slug
                    entry = None

                    if status == "not_found":
                        skipped += 1
                        entry = ("warn", f"404 ไม่พบต้นทาง: {slug}")
                    elif not detail:
                        failed += 1
                        entry = ("err", f"ดึงไม่สำเร็จ: {slug}")
                    else:
                        ok, created, _, err = _persist_manga_with_retry(scraper, detail, slug)
                        img_cnt = len(detail.get("images") or [])
                        ep_cnt = detail.get("episodes_fetched") or 0
                        ep_note = f" ({ep_cnt} ตอน)" if ep_cnt else ""
                        if not ok:
                            failed += 1
                            entry = ("err", f"บันทึกไม่สำเร็จ {slug}: {str(err)[:80]}")
                        elif item["state"] == "incomplete":
                            repaired += 1
                            updated += 1
                            entry = ("ok", f"ซ่อมแล้ว: {display_title[:60]} ({img_cnt} หน้า{ep_note})")
                        elif created:
                            added += 1
                            entry = ("ok", f"เพิ่มใหม่: {display_title[:60]} ({img_cnt} หน้า{ep_note})")
                        else:
                            updated += 1
                            entry = ("ok", f"อัปเดต: {display_title[:60]} ({img_cnt} หน้า{ep_note})")

                    set_progress(
                        is_running=True,
                        current=processed,
                        total=total_items,
                        current_title=display_title[:160],
                        added=added,
                        updated=updated,
                        repaired=repaired,
                        skipped=skipped,
                        failed=failed,
                        message=f"ประมวลผล: {slug[:40]}",
                        log_entry=entry,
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
            set_progress(
                is_running=False,
                message=final_message,
                log_entry=(
                    "ok" if final_status == "success" else "err",
                    f"เสร็จสิ้น Quick Sync: {final_message}",
                ),
            )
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
# Link-only crawl (Sitemap-first + Pagination fallback) + Queue Fetch
# =====================================================================

def crawl_all_links(app, max_pages=None, stop_when_no_new=True):
    """Discover chapter URLs via /sitemap.xml (when unlimited) or pagination, persisting to source_links."""
    if not _SCRAPE_LOCK.acquire(blocking=False):
        return {"discovered": 0, "status": "skipped"}
    try:
        with _file_lock(JOB_LOCK_PATH, blocking=False) as acquired:
            if not acquired:
                return {"discovered": 0, "status": "skipped"}
            return _crawl_all_links_locked(app, max_pages=max_pages, stop_when_no_new=stop_when_no_new)
    finally:
        _SCRAPE_LOCK.release()


def _persist_source_links_batch(items):
    """Bulk-insert new SourceLink rows from item dicts; returns (new_count, skipped_count)."""
    if not items:
        return 0, 0
    slugs = [it["slug"] for it in items]
    existing_rows = SourceLink.query.filter(SourceLink.slug.in_(slugs)).all()
    existing_by_slug = {row.slug: row for row in existing_rows}

    new_in_batch = 0
    skipped_in_batch = 0
    new_objs = []
    for it in items:
        slug = it["slug"]
        existing = existing_by_slug.get(slug)
        if existing:
            skipped_in_batch += 1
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
        new_in_batch += 1

    if new_objs:
        try:
            db.session.add_all(new_objs)
            db.session.commit()
            return new_in_batch, skipped_in_batch
        except Exception as batch_err:
            db.session.rollback()
            log.warning("Batch SourceLink insert failed (%s); falling back to per-item", batch_err)
            saved = 0
            for sl in new_objs:
                try:
                    if not SourceLink.query.filter_by(slug=sl.slug).first():
                        db.session.add(sl)
                        db.session.commit()
                        saved += 1
                except Exception:
                    db.session.rollback()
            return saved, skipped_in_batch
    else:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
        return 0, skipped_in_batch


def _crawl_all_links_locked(app, max_pages=None, stop_when_no_new=True):
    set_progress(
        is_running=True,
        pid=os.getpid(),
        mode="crawl",
        task="Crawl All Links",
        current=0,
        total=0,
        current_title="",
        message="กำลังเตรียมเก็บรายการ URL...",
        log_entry=("info", f"เริ่ม Crawl Links (max_pages={max_pages or 'sitemap/all'})"),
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
        final_status = "success"
        final_message = ""
        used_sitemap = False

        try:
            # Fast path: when full-site crawl (max_pages is None), try /sitemap.xml first!
            if not max_pages:
                set_progress(
                    is_running=True,
                    current_title="กำลังดาวน์โหลด /sitemap.xml",
                    message="กำลังดึงรายการ URL จาก /sitemap.xml...",
                )
                sitemap_items = scraper.fetch_sitemap()
                if sitemap_items:
                    used_sitemap = True
                    total_urls = len(sitemap_items)
                    append_scrape_log("ok", f"พบ {total_urls:,} URL สะอาดจาก /sitemap.xml")
                    chunk_size = 500
                    for start in range(0, total_urls, chunk_size):
                        if is_cancelled():
                            final_status = "failed"
                            final_message = "Canceled by user"
                            break
                        chunk = sitemap_items[start:start + chunk_size]
                        new_cnt, skip_cnt = _persist_source_links_batch(chunk)
                        discovered += new_cnt
                        skipped += skip_cnt
                        done_so_far = min(total_urls, start + len(chunk))
                        set_progress(
                            is_running=True,
                            current=done_so_far,
                            total=total_urls,
                            current_title=f"บันทึก Sitemap {done_so_far:,}/{total_urls:,}",
                            added=discovered,
                            skipped=skipped,
                            message=f"ตรวจสอบแล้ว {done_so_far:,}/{total_urls:,} URL (ใหม่ {discovered:,})",
                        )
                    if final_status == "success":
                        final_message = f"crawl_links via sitemap.xml total={total_urls} new={discovered} skipped={skipped}"

            # Pagination path (when max_pages is specified or sitemap unavailable)
            if not used_sitemap:
                total_pages = None
                if not max_pages:
                    try:
                        total_pages = scraper.detect_total_pages()
                        log.info("detected total pages on miku-doujin: %s", total_pages)
                    except Exception as e:
                        log.warning("detect_total_pages failed: %s", e)
                hard_limit = max_pages or total_pages or 9999
                set_progress(is_running=True, total=hard_limit)

                no_items_streak = 0
                no_new_streak = 0
                while page <= hard_limit:
                    if is_cancelled():
                        final_status = "failed"
                        final_message = "Canceled by user"
                        break
                    set_progress(
                        is_running=True,
                        current=page,
                        total=hard_limit,
                        current_title=f"หน้า {page}/{hard_limit}",
                        added=discovered,
                        skipped=skipped,
                        message=f"กำลังเก็บลิงก์หน้า {page}/{hard_limit}...",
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

                    new_in_page, skip_in_page = _persist_source_links_batch(items)
                    discovered += new_in_page
                    skipped += skip_in_page
                    append_scrape_log(
                        "info",
                        f"หน้า {page}: พบ {len(items)} รายการ (ใหม่ {new_in_page}, ซ้ำ {skip_in_page})",
                    )

                    if stop_when_no_new and new_in_page == 0:
                        no_new_streak += 1
                        if no_new_streak >= 3:
                            append_scrape_log("info", "ไม่มีลิงก์ใหม่ 3 หน้าติดกัน — หยุด Crawl")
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
            set_progress(
                is_running=False,
                message=final_message,
                log_entry=(
                    "ok" if final_status == "success" else "err",
                    f"เสร็จสิ้น Crawl: {final_message}",
                ),
            )
        return {
            "discovered": discovered,
            "skipped": skipped,
            "pages": 0 if used_sitemap else (page - 1),
            "used_sitemap": used_sitemap,
            "status": final_status,
        }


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
        pid=os.getpid(),
        mode=mode,
        task=task_label,
        current=0,
        total=0,
        current_title="",
        message="กำลังเตรียมคิว...",
        log_entry=("info", f"เริ่ม {task_label} (limit={limit or 'all'}, {concurrency} threads)"),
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
            link_rows = [(sl.id, sl.slug, sl.url, sl.title or "") for sl in q.all()]
            total_links = len(link_rows)

            classified = _classify_slugs_bulk([slug for _, slug, _, _ in link_rows])
            work_items = []
            processed = 0

            for sl_id, sl_slug, sl_url, sl_title in link_rows:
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
                        "title": sl_title,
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
                message=f"คิวพร้อมดึง {len(work_items)} รายการ (ข้ามซ้ำสมบูรณ์ {skipped})",
                log_entry=("info", f"คิว {total_links} รายการ: ดึง {len(work_items)}, ข้ามซ้ำ {skipped}"),
            )

            for item, detail, status in _iter_concurrent_detail_fetches(
                scraper, work_items, concurrency=concurrency
            ):
                if is_cancelled() or status == "cancelled":
                    final_status = "failed"
                    final_message = "Canceled by user"
                    break

                processed += 1
                sl_id = item["sl_id"]
                sl_slug = item["slug"]
                display_title = (detail.get("title") if detail else "") or item.get("title") or sl_slug
                entry = None

                if status == "not_found":
                    # Cleanly mark 404/deleted/polluted links as 'skipped' so they aren't endlessly retried
                    skipped += 1
                    try:
                        sl = db.session.get(SourceLink, sl_id)
                        if sl:
                            sl.status = "skipped"
                            sl.error = "HTTP 404 Not Found (deleted/invalid upstream)"
                            sl.fetched_at = datetime.utcnow()
                            db.session.commit()
                    except Exception:
                        db.session.rollback()
                    entry = ("warn", f"404 ข้ามถาวร: {sl_slug}")
                elif not detail:
                    try:
                        sl = db.session.get(SourceLink, sl_id)
                        if sl:
                            sl.status = "failed"
                            sl.error = "HTTP fetch error (transient)"
                            sl.fetched_at = datetime.utcnow()
                            db.session.commit()
                    except Exception:
                        db.session.rollback()
                    failed += 1
                    entry = ("err", f"ดึงไม่สำเร็จ: {sl_slug}")
                else:
                    ok, created, _, last_err = _persist_manga_with_retry(
                        scraper, detail, sl_slug, source_link_id=sl_id
                    )
                    if ok:
                        fetched += 1
                        img_cnt = len(detail.get("images") or [])
                        ep_cnt = detail.get("episodes_fetched") or 0
                        ep_note = f" ({ep_cnt} ตอน)" if ep_cnt else ""
                        if item["state"] == "incomplete":
                            repaired += 1
                            updated += 1
                            entry = ("ok", f"ซ่อมแล้ว: {display_title[:60]} ({img_cnt} หน้า{ep_note})")
                        elif created:
                            added += 1
                            entry = ("ok", f"เพิ่มใหม่: {display_title[:60]} ({img_cnt} หน้า{ep_note})")
                        else:
                            updated += 1
                            entry = ("ok", f"อัปเดต: {display_title[:60]} ({img_cnt} หน้า{ep_note})")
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
                        entry = ("err", f"บันทึกไม่สำเร็จ {sl_slug}: {str(last_err)[:80]}")

                set_progress(
                    is_running=True,
                    current=processed,
                    total=total_links,
                    current_title=display_title[:160],
                    added=added,
                    updated=updated,
                    repaired=repaired,
                    skipped=skipped,
                    failed=failed,
                    message=f"ดึงแล้ว: {sl_slug[:40]}",
                    log_entry=entry,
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
            set_progress(
                is_running=False,
                message=final_message,
                log_entry=(
                    "ok" if final_status == "success" else "err",
                    f"เสร็จสิ้น {task_label}: {final_message}",
                ),
            )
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
        return {"repaired": 0, "updated": 0, "skipped": 0, "failed": 0, "total": 0, "status": "skipped"}
    try:
        with _file_lock(JOB_LOCK_PATH, blocking=False) as acquired:
            if not acquired:
                return {"repaired": 0, "updated": 0, "skipped": 0, "failed": 0, "total": 0, "status": "skipped"}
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
        pid=os.getpid(),
        mode="repair",
        task="Repair Incomplete",
        current=0,
        total=0,
        current_title="",
        message="กำลังค้นหาเรื่องที่ไม่สมบูรณ์...",
        log_entry=("info", f"เริ่มซ่อมเรื่องไม่สมบูรณ์ (limit={limit or 'all'}, {concurrency} threads)"),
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
        skipped = 0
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
                {"manga_id": m.id, "slug": m.slug, "url": m.source_url, "title": m.title or m.slug}
                for m in q.all()
                if m.source_url
            ]
            total_targets = len(targets)

            set_progress(
                is_running=True,
                current=0,
                total=total_targets,
                repaired=0,
                skipped=0,
                failed=0,
                message=f"พบ {total_targets} เรื่องไม่สมบูรณ์ที่ต้องซ่อม",
                log_entry=("info", f"พบเป้าหมายซ่อม {total_targets} เรื่อง"),
            )

            processed = 0
            for item, detail, status in _iter_concurrent_detail_fetches(
                scraper, targets, concurrency=concurrency
            ):
                if is_cancelled() or status == "cancelled":
                    final_status = "failed"
                    final_message = "Canceled by user"
                    break

                processed += 1
                slug = item["slug"]
                manga_id_orig = item["manga_id"]
                display_title = (detail.get("title") if detail else "") or item.get("title") or slug
                entry = None

                if status == "not_found":
                    # Deleted upstream (HTTP 404): hide from storefront & mark SourceLink skipped so it won't loop forever
                    skipped += 1
                    try:
                        m_row = db.session.get(Manga, manga_id_orig)
                        if m_row:
                            m_row.is_published = False
                        sl_row = SourceLink.query.filter_by(slug=slug).first()
                        if sl_row:
                            sl_row.status = "skipped"
                            sl_row.error = "HTTP 404 Not Found (deleted upstream)"
                            sl_row.fetched_at = datetime.utcnow()
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                    entry = ("warn", f"404 ต้นทางถูกลบ (ซ่อนแล้ว): {slug}")
                elif not detail:
                    failed += 1
                    entry = ("err", f"ดึงไม่สำเร็จ: {slug}")
                else:
                    ok, _, manga_id, err = _persist_manga_with_retry(scraper, detail, slug)
                    img_cnt = len(detail.get("images") or [])
                    ep_cnt = detail.get("episodes_fetched") or 0
                    ep_note = f" ({ep_cnt} ตอน)" if ep_cnt else ""
                    if ok and manga_id and not is_manga_incomplete(manga_id):
                        repaired += 1
                        entry = ("ok", f"ซ่อมสำเร็จ: {display_title[:60]} ({img_cnt} หน้า{ep_note})")
                    else:
                        failed += 1
                        reason = err or (f"พบ {img_cnt} หน้า" if ok else "บันทึกไม่สำเร็จ")
                        entry = ("warn", f"ยังไม่สมบูรณ์ {slug}: {str(reason)[:80]}")

                set_progress(
                    is_running=True,
                    current=processed,
                    total=total_targets,
                    current_title=display_title[:160],
                    updated=repaired,
                    repaired=repaired,
                    skipped=skipped,
                    failed=failed,
                    message=f"ซ่อม: {slug[:40]}",
                    log_entry=entry,
                )

            if final_status == "success":
                final_message = (
                    f"repair_incomplete total={total_targets} repaired={repaired} "
                    f"skipped_404={skipped} failed={failed}"
                )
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
            set_progress(
                is_running=False,
                message=final_message,
                log_entry=(
                    "ok" if final_status == "success" else "err",
                    f"เสร็จสิ้นซ่อมเรื่องไม่สมบูรณ์: {final_message}",
                ),
            )
        return {
            "repaired": repaired,
            "updated": repaired,
            "skipped": skipped,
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
    set_progress(is_running=False, reset=True)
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
