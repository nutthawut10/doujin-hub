"""
APScheduler setup with cross-process file locking so only ONE Gunicorn worker
runs scheduled scrapes in production.
"""
import atexit
import logging
import os
import tempfile

from apscheduler.schedulers.background import BackgroundScheduler

from .miku import run_scrape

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
_lock_fd = None
SCHEDULER_LOCK_PATH = os.path.join(tempfile.gettempdir(), "doujinhub_apscheduler.lock")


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
    global _lock_fd, _scheduler
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:
            pass
        _scheduler = None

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


def start_scheduler(app):
    global _scheduler
    if _scheduler is not None:
        return _scheduler

    if not _acquire_scheduler_lock():
        log.info("Scheduler lock held by another worker (pid=%s skipped)", os.getpid())
        return None

    _scheduler = BackgroundScheduler(daemon=True, timezone="UTC")
    try:
        minutes = max(5, int(app.config.get("SCRAPER_INTERVAL_MINUTES", 60)))
    except (TypeError, ValueError):
        minutes = 60

    def job():
        try:
            res = run_scrape(app, max_pages=2)
            log.info("scheduled scrape: %s", res)
        except Exception as e:
            log.exception("scheduled scrape failed: %s", e)

    _scheduler.add_job(
        job,
        "interval",
        minutes=minutes,
        id="miku_scrape",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    _scheduler.start()
    log.info("Scheduler started in pid=%s, interval=%s minutes", os.getpid(), minutes)
    return _scheduler


def get_scheduler():
    return _scheduler
