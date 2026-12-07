"""
DB-backed configurable APScheduler with cross-process file locking & cross-worker
config synchronization so only ONE Gunicorn worker runs scheduled scrapes while
EVERY worker can view/edit settings and see the accurate next_run_at timestamp.
"""
import atexit
from contextlib import nullcontext
from datetime import datetime, timezone
import logging
import os
import tempfile

from apscheduler.schedulers.background import BackgroundScheduler
from flask import current_app, has_app_context

from ..extensions import db
from ..models import Setting
from .miku import get_progress
from .worker import start_background_job

try:
    import fcntl  # Linux / POSIX
except ImportError:
    fcntl = None

try:
    import msvcrt  # Windows fallback
except ImportError:
    msvcrt = None

log = logging.getLogger(__name__)

_scheduler = None
_scheduler_app = None
_lock_fd = None
_applied_config_version = None

SCHEDULER_LOCK_PATH = os.path.join(tempfile.gettempdir(), "doujinhub_apscheduler.lock")

_JOB_ID_SCRAPE = "miku_scrape"
_JOB_ID_WATCHER = "miku_config_watcher"

# Setting table keys
KEY_ENABLED = "scraper_auto_enabled"
KEY_INTERVAL_MINUTES = "scraper_interval_minutes"
KEY_PAGES = "scraper_auto_pages"
KEY_AUTO_REPAIR = "scraper_auto_repair"
KEY_REPAIR_LIMIT = "scraper_repair_limit"
KEY_CONCURRENCY = "scraper_concurrency"
KEY_CONFIG_VERSION = "scraper_config_version"
KEY_UPDATED_AT = "scraper_config_updated_at"
KEY_NEXT_RUN_AT = "scraper_next_run_at"

_ALL_SETTING_KEYS = (
    KEY_ENABLED,
    KEY_INTERVAL_MINUTES,
    KEY_PAGES,
    KEY_AUTO_REPAIR,
    KEY_REPAIR_LIMIT,
    KEY_CONCURRENCY,
    KEY_CONFIG_VERSION,
    KEY_UPDATED_AT,
    KEY_NEXT_RUN_AT,
)


# =====================================================================
# Parsing & DB helpers
# =====================================================================

def _parse_bool(val, default=False):
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    return default


def _parse_clamped_int(val, default, min_val, max_val):
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        parsed = default
    return max(min_val, min(max_val, parsed))


def _app_ctx(app=None):
    """Return a context manager ensuring an active Flask app context."""
    if has_app_context():
        return nullcontext()
    target = app or _scheduler_app
    if target is not None:
        return target.app_context()
    raise RuntimeError("Flask application context required for schedule config operations")


def _resolve_app(app=None):
    if app is not None:
        return app
    if has_app_context():
        return current_app._get_current_object()
    return _scheduler_app


def _upsert_settings(kv_pairs):
    """Upsert multiple Setting rows inside an active app context."""
    keys = list(kv_pairs.keys())
    existing = {
        row.key: row
        for row in Setting.query.filter(Setting.key.in_(keys)).all()
    }
    for key, val in kv_pairs.items():
        str_val = "" if val is None else str(val)
        row = existing.get(key)
        if row is None:
            db.session.add(Setting(key=key, value=str_val))
        else:
            row.value = str_val
    db.session.commit()


def _read_settings_map():
    rows = Setting.query.filter(Setting.key.in_(_ALL_SETTING_KEYS)).all()
    return {row.key: row.value for row in rows}


def _format_dt_utc(dt):
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_next_run_at(dt_or_none):
    """Persist next_run_at timestamp to Setting table for cross-worker visibility."""
    formatted = _format_dt_utc(dt_or_none) if isinstance(dt_or_none, datetime) else (dt_or_none or "")
    try:
        _upsert_settings({KEY_NEXT_RUN_AT: formatted or ""})
    except Exception as e:
        db.session.rollback()
        log.debug("Could not persist scraper_next_run_at: %s", e)


# =====================================================================
# Public Schedule Config API
# =====================================================================

def get_schedule_config(app=None) -> dict:
    """Read auto-scheduler configuration from Setting table (with app.config fallbacks)."""
    app_obj = _resolve_app(app)
    default_enabled = bool(app_obj.config.get("SCRAPER_AUTO_START", True)) if app_obj else True
    default_interval = _parse_clamped_int(
        app_obj.config.get("SCRAPER_INTERVAL_MINUTES", 60) if app_obj else 60,
        60,
        5,
        10080,
    )

    raw = {}
    try:
        with _app_ctx(app_obj):
            raw = _read_settings_map()
    except Exception as e:
        log.debug("get_schedule_config DB fallback to defaults: %s", e)

    enabled = _parse_bool(raw.get(KEY_ENABLED), default_enabled)
    interval_minutes = _parse_clamped_int(raw.get(KEY_INTERVAL_MINUTES), default_interval, 5, 10080)
    pages = _parse_clamped_int(raw.get(KEY_PAGES), 2, 1, 20)
    auto_repair = _parse_bool(raw.get(KEY_AUTO_REPAIR), True)
    repair_limit = _parse_clamped_int(raw.get(KEY_REPAIR_LIMIT), 20, 1, 200)
    concurrency = _parse_clamped_int(raw.get(KEY_CONCURRENCY), 4, 1, 6)
    updated_at = (raw.get(KEY_UPDATED_AT) or "").strip()

    next_run_at = (raw.get(KEY_NEXT_RUN_AT) or "").strip() or None
    if not enabled:
        next_run_at = None
    elif next_run_at is None and _scheduler is not None and _scheduler.running:
        job = _scheduler.get_job(_JOB_ID_SCRAPE)
        if job and job.next_run_time:
            next_run_at = _format_dt_utc(job.next_run_time)

    return {
        "enabled": enabled,
        "interval_minutes": interval_minutes,
        "pages": pages,
        "auto_repair": auto_repair,
        "repair_limit": repair_limit,
        "concurrency": concurrency,
        "updated_at": updated_at,
        "next_run_at": next_run_at,
    }


def save_schedule_config(data: dict, app=None) -> dict:
    """Persist auto-scheduler configuration to Setting table & live-reschedule if leader."""
    app_obj = _resolve_app(app)
    current = get_schedule_config(app_obj)

    enabled = _parse_bool(data.get("enabled"), current["enabled"]) if "enabled" in data else current["enabled"]
    interval_minutes = _parse_clamped_int(
        data.get("interval_minutes", current["interval_minutes"]),
        current["interval_minutes"],
        5,
        10080,
    )
    pages = _parse_clamped_int(data.get("pages", current["pages"]), current["pages"], 1, 20)
    auto_repair = (
        _parse_bool(data.get("auto_repair"), current["auto_repair"])
        if "auto_repair" in data
        else current["auto_repair"]
    )
    repair_limit = _parse_clamped_int(
        data.get("repair_limit", current["repair_limit"]),
        current["repair_limit"],
        1,
        200,
    )
    concurrency = _parse_clamped_int(
        data.get("concurrency", current["concurrency"]),
        current["concurrency"],
        1,
        6,
    )

    now_iso = _format_dt_utc(datetime.utcnow())

    with _app_ctx(app_obj):
        raw = _read_settings_map()
        prev_ver = _parse_clamped_int(raw.get(KEY_CONFIG_VERSION), 0, 0, 2147483647)
        new_ver = prev_ver + 1

        updates = {
            KEY_ENABLED: "1" if enabled else "0",
            KEY_INTERVAL_MINUTES: str(interval_minutes),
            KEY_PAGES: str(pages),
            KEY_AUTO_REPAIR: "1" if auto_repair else "0",
            KEY_REPAIR_LIMIT: str(repair_limit),
            KEY_CONCURRENCY: str(concurrency),
            KEY_CONFIG_VERSION: str(new_ver),
            KEY_UPDATED_AT: now_iso,
        }
        if not enabled:
            updates[KEY_NEXT_RUN_AT] = ""
        _upsert_settings(updates)

    cfg = {
        "enabled": enabled,
        "interval_minutes": interval_minutes,
        "pages": pages,
        "auto_repair": auto_repair,
        "repair_limit": repair_limit,
        "concurrency": concurrency,
        "updated_at": now_iso,
        "next_run_at": None,
    }

    # If this worker owns the live APScheduler, reschedule immediately
    if _scheduler is not None and _scheduler.running and _scheduler_app is not None:
        _apply_schedule_to_scheduler(_scheduler_app, cfg, version=new_ver)

    return get_schedule_config(app_obj)


# =====================================================================
# Cross-process file locking
# =====================================================================

def _acquire_scheduler_lock():
    """Acquire an exclusive non-blocking file lock for the scheduler process."""
    global _lock_fd
    if _lock_fd is not None:
        return True

    fd = None
    try:
        fd = open(SCHEDULER_LOCK_PATH, "a+b")
        if fcntl is not None:
            try:
                fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fd.close()
                return False
        elif msvcrt is not None:
            fd.seek(0, os.SEEK_END)
            if fd.tell() == 0:
                fd.write(b"\0")
                fd.flush()
            fd.seek(0)
            try:
                msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                fd.close()
                return False

        # Record owning PID for diagnostics
        try:
            fd.seek(0)
            fd.truncate()
            fd.write(f"{os.getpid()}\n".encode("ascii"))
            fd.flush()
        except OSError:
            pass

        _lock_fd = fd
        atexit.register(_release_scheduler_lock)
        return True
    except OSError as e:
        log.warning("Could not open scheduler lock file %s: %s", SCHEDULER_LOCK_PATH, e)
        if fd is not None:
            try:
                fd.close()
            except OSError:
                pass
        return False


def _release_scheduler_lock():
    """Release scheduler file lock and stop scheduler cleanly on process exit."""
    global _lock_fd, _scheduler, _scheduler_app, _applied_config_version
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:
            pass
        _scheduler = None
    _scheduler_app = None
    _applied_config_version = None

    if _lock_fd is not None:
        try:
            if fcntl is not None:
                fcntl.flock(_lock_fd.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:
                _lock_fd.seek(0)
                msvcrt.locking(_lock_fd.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        try:
            _lock_fd.close()
        except OSError:
            pass
        _lock_fd = None


# =====================================================================
# Scheduled job execution & dynamic reschedule
# =====================================================================

def _run_scheduled_scrape(app):
    """Trigger one scheduled auto-sync (+ optional auto-repair) via the detached worker.

    Coordinates cleanly with the cross-process worker lock so it never collides with
    a manual background job or blocks Gunicorn worker threads.
    """
    try:
        cfg = get_schedule_config(app)
        if not cfg["enabled"]:
            log.info("scheduled scrape skipped (disabled in DB settings)")
            return

        prog = get_progress()
        if prog.get("is_running"):
            log.info(
                "scheduled scrape skipped (worker already running: mode=%s pid=%s)",
                prog.get("mode"),
                prog.get("pid"),
            )
            return

        ok, msg = start_background_job(
            "scheduled_sync",
            pages=cfg["pages"],
            concurrency=cfg["concurrency"],
            auto_repair=cfg["auto_repair"],
            repair_limit=cfg["repair_limit"],
        )
        if ok:
            log.info("scheduled scrape launched detached worker: %s", msg)
        else:
            log.info("scheduled scrape skipped by worker lock: %s", msg)
    except Exception as e:
        log.exception("scheduled scrape trigger failed: %s", e)
    finally:
        # Refresh next_run_at in DB after trigger
        if _scheduler is not None and _scheduler.running:
            job = _scheduler.get_job(_JOB_ID_SCRAPE)
            with app.app_context():
                _write_next_run_at(job.next_run_time if job else None)


def _apply_schedule_to_scheduler(app, cfg, version=None):
    """Add, reschedule, or remove the auto-scrape job and persist next_run_at."""
    global _applied_config_version
    if _scheduler is None:
        return

    if cfg["enabled"]:
        job = _scheduler.add_job(
            _run_scheduled_scrape,
            "interval",
            minutes=cfg["interval_minutes"],
            args=[app],
            id=_JOB_ID_SCRAPE,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        next_run = job.next_run_time
        log.info(
            "Auto-scrape scheduled: every %d min, pages=%d, concurrency=%d, auto_repair=%s, next=%s",
            cfg["interval_minutes"],
            cfg["pages"],
            cfg["concurrency"],
            cfg["auto_repair"],
            _format_dt_utc(next_run),
        )
    else:
        if _scheduler.get_job(_JOB_ID_SCRAPE) is not None:
            _scheduler.remove_job(_JOB_ID_SCRAPE)
        next_run = None
        log.info("Auto-scrape paused/disabled via DB settings")

    if version is not None:
        _applied_config_version = version

    with app.app_context():
        _write_next_run_at(next_run)


def _watch_schedule_config(app):
    """Lightweight 30s watcher on leader worker to sync settings saved by other workers."""
    global _applied_config_version
    if _scheduler is None or not _scheduler.running:
        return
    try:
        with app.app_context():
            row = db.session.get(Setting, KEY_CONFIG_VERSION)
            db_ver = _parse_clamped_int(row.value if row else 0, 0, 0, 2147483647)

            if _applied_config_version is None or db_ver != _applied_config_version:
                cfg = get_schedule_config(app)
                _apply_schedule_to_scheduler(app, cfg, version=db_ver)
            else:
                # Keep scraper_next_run_at accurate in DB
                job = _scheduler.get_job(_JOB_ID_SCRAPE)
                expected = _format_dt_utc(job.next_run_time) if (job and job.next_run_time) else ""
                nr_row = db.session.get(Setting, KEY_NEXT_RUN_AT)
                current_nr = (nr_row.value or "") if nr_row else ""
                if expected != current_nr:
                    _write_next_run_at(expected)
    except Exception as e:
        try:
            with app.app_context():
                db.session.rollback()
        except Exception:
            pass
        log.debug("schedule config watcher error: %s", e)


def start_scheduler(app):
    """Start the leader APScheduler with DB-backed config & 30s cross-worker config watcher."""
    global _scheduler, _scheduler_app, _applied_config_version
    if _scheduler is not None:
        return _scheduler

    if not _acquire_scheduler_lock():
        log.info("Scheduler lock held by another worker (pid=%s skipped)", os.getpid())
        return None

    _scheduler_app = app
    _scheduler = BackgroundScheduler(daemon=True, timezone="UTC")

    try:
        with app.app_context():
            ver_row = db.session.get(Setting, KEY_CONFIG_VERSION)
            initial_ver = _parse_clamped_int(ver_row.value if ver_row else 0, 0, 0, 2147483647)
    except Exception:
        initial_ver = 0

    cfg = get_schedule_config(app)
    _scheduler.start()
    _apply_schedule_to_scheduler(app, cfg, version=initial_ver)

    _scheduler.add_job(
        _watch_schedule_config,
        "interval",
        seconds=30,
        args=[app],
        id=_JOB_ID_WATCHER,
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    log.info(
        "Scheduler started in pid=%s (enabled=%s, interval=%d min, watcher=30s)",
        os.getpid(),
        cfg["enabled"],
        cfg["interval_minutes"],
    )
    return _scheduler


def get_scheduler():
    return _scheduler
