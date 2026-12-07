"""
Detached background worker process for DoujinHub Scraper.

Runs every scrape job in an independent OS subprocess (`python -m app.scraper.worker`)
completely decoupled from Gunicorn worker lifecycle and `--timeout`.
Coordinates across all Gunicorn workers via cross-process file locks and the atomic
JSON progress state file in `app.scraper.miku`.
"""
import argparse
import ctypes
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import time

from .miku import (
    JOB_LOCK_PATH,
    _file_lock,
    count_incomplete_manga,
    crawl_all_links,
    fetch_pending_links,
    fetch_selected_links,
    get_progress,
    is_pid_alive,
    repair_incomplete_manga,
    request_cancel,
    retry_failed_links,
    run_scrape,
    set_progress,
)

log = logging.getLogger(__name__)

_TEMP_DIR = tempfile.gettempdir()
WORKER_SPAWN_LOCK_PATH = os.path.join(_TEMP_DIR, "doujinhub_worker_spawn.lock")
WORKER_LOG_PATH = os.path.join(_TEMP_DIR, "doujinhub_scraper_worker.log")
WORKER_LOG_MAX_BYTES = 5 * 1024 * 1024  # 5 MB

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SUPPORTED_MODES = {
    "quick": "ซิงก์ล่าสุด",
    "crawl": "เก็บลิงก์ทั้งหมด",
    "fetch_pending": "ดึงคิวรอ",
    "fetch_selected": "ดึงรายการที่เลือก",
    "repair": "ซ่อมเรื่องไม่สมบูรณ์",
    "retry_failed": "ลองใหม่ที่ล้มเหลว",
    "scheduled_sync": "Auto-Sync อัตโนมัติ",
}


def _rotate_worker_log_if_needed(log_path: str = WORKER_LOG_PATH) -> None:
    """Simple size-based rotation for the worker stdout/stderr log file."""
    try:
        if os.path.exists(log_path) and os.path.getsize(log_path) >= WORKER_LOG_MAX_BYTES:
            backup = f"{log_path}.1"
            try:
                if os.path.exists(backup):
                    os.unlink(backup)
            except OSError:
                pass
            try:
                os.replace(log_path, backup)
            except OSError:
                pass
    except OSError:
        pass


def _is_job_lock_held() -> bool:
    """Non-blocking probe to check whether another process currently holds JOB_LOCK_PATH."""
    with _file_lock(JOB_LOCK_PATH, blocking=False) as acquired:
        return not acquired


def start_background_job(mode: str, **params) -> tuple[bool, str]:
    """Spawn a detached scraper subprocess for `mode` if no scrape job is currently running.

    Returns `(ok: bool, message: str)`.
    """
    mode = (mode or "").strip()
    if mode not in SUPPORTED_MODES:
        return False, f"ไม่รู้จักโหมดการทำงาน: {mode}"

    label = SUPPORTED_MODES[mode]

    # Serialize launch check + subprocess spawn across all Gunicorn workers
    with _file_lock(WORKER_SPAWN_LOCK_PATH, blocking=True):
        # get_progress() performs PID liveness check & auto-recovery for dead workers
        prog = get_progress()
        if prog.get("is_running"):
            pid_info = f" (PID {prog['pid']})" if prog.get("pid") else ""
            return False, f"Scraper กำลังทำงานอยู่{pid_info} กรุณารอให้งานปัจจุบันเสร็จหรือกดหยุดก่อน"

        if _is_job_lock_held():
            return False, "Scraper กำลังทำงานอยู่ในโปรเซสอื่น กรุณารอสักครู่"

        payload = json.dumps(params, ensure_ascii=False)
        cmd = [
            sys.executable,
            "-m",
            "app.scraper.worker",
            "--mode",
            mode,
            "--params",
            payload,
        ]

        env = os.environ.copy()
        env["SCRAPER_AUTO_START"] = "0"
        env["PYTHONUNBUFFERED"] = "1"

        _rotate_worker_log_if_needed(WORKER_LOG_PATH)
        log_fh = None
        try:
            log_fh = open(WORKER_LOG_PATH, "a", encoding="utf-8", errors="replace")
            popen_kwargs = {
                "cwd": _PROJECT_ROOT,
                "env": env,
                "stdin": subprocess.DEVNULL,
                "stdout": log_fh,
                "stderr": subprocess.STDOUT,
            }
            if os.name == "nt":
                flags = subprocess.CREATE_NEW_PROCESS_GROUP
                if hasattr(subprocess, "DETACHED_PROCESS"):
                    flags |= subprocess.DETACHED_PROCESS
                if hasattr(subprocess, "CREATE_NO_WINDOW"):
                    flags |= subprocess.CREATE_NO_WINDOW
                popen_kwargs["creationflags"] = flags
            else:
                popen_kwargs["start_new_session"] = True
                popen_kwargs["close_fds"] = True

            proc = subprocess.Popen(cmd, **popen_kwargs)
        except Exception as exc:
            log.exception("Failed to spawn detached scraper worker (mode=%s): %s", mode, exc)
            return False, f"ไม่สามารถเริ่มโปรเซสพื้นหลังได้: {exc}"
        finally:
            if log_fh is not None:
                try:
                    log_fh.close()
                except OSError:
                    pass

        # Pre-seed progress immediately so UI polls & concurrent workers see the active PID
        set_progress(
            is_running=True,
            pid=proc.pid,
            mode=mode,
            task=label,
            current=0,
            total=0,
            current_title="กำลังเริ่มโปรเซสพื้นหลัง...",
            message=f"เริ่มโปรเซส {label} (PID {proc.pid})...",
            log_entry=("info", f"เริ่มโปรเซสพื้นหลัง {label} (PID {proc.pid})"),
            reset=True,
        )
        return True, f"เริ่มงาน{label}ในพื้นหลังแล้ว (PID {proc.pid})"


def _terminate_pid(pid: int) -> bool:
    """Send SIGTERM (POSIX) or TerminateProcess (Windows) to a running worker PID."""
    if not pid or pid <= 0 or pid == os.getpid():
        return False
    if not is_pid_alive(pid):
        return False

    if os.name == "nt":
        PROCESS_TERMINATE = 0x0001
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        if handle:
            try:
                ok = bool(kernel32.TerminateProcess(handle, 1))
                return ok
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(int(pid), signal.SIGTERM)
            return True
        except OSError:
            return False

    try:
        os.kill(int(pid), signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False
    except OSError as exc:
        log.warning("SIGTERM to PID %s failed: %s", pid, exc)
        return False


def force_stop_job() -> bool:
    """Request cancel and terminate the detached scraper worker process if still alive.

    Returns True if an active job was signalled/stopped, False if nothing was running.
    """
    prog = get_progress()
    if not prog.get("is_running"):
        return False

    request_cancel()
    pid = prog.get("pid")
    if pid and pid != os.getpid() and is_pid_alive(pid):
        _terminate_pid(pid)
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline and is_pid_alive(pid):
            time.sleep(0.05)

    set_progress(
        is_running=False,
        message=f"บังคับหยุดงานแล้ว (PID {pid or '-'})",
        log_entry=("warn", f"บังคับหยุดโปรเซสพื้นหลัง (PID {pid or '-'})"),
    )
    return True


def _run_worker_mode(app, mode: str, params: dict) -> dict:
    """Dispatch a single worker mode inside the detached process."""
    if mode == "quick":
        return run_scrape(
            app,
            pages=params.get("pages", 2),
            max_items=params.get("max_items"),
            concurrency=params.get("concurrency", 4),
        )
    if mode == "crawl":
        return crawl_all_links(
            app,
            max_pages=params.get("max_pages"),
            stop_when_no_new=params.get("stop_when_no_new", True),
        )
    if mode == "fetch_pending":
        return fetch_pending_links(
            app,
            limit=params.get("limit"),
            concurrency=params.get("concurrency", 4),
        )
    if mode == "fetch_selected":
        return fetch_selected_links(
            app,
            link_ids=params.get("link_ids") or [],
            concurrency=params.get("concurrency", 4),
        )
    if mode == "repair":
        return repair_incomplete_manga(
            app,
            limit=params.get("limit", 50),
            concurrency=params.get("concurrency", 4),
        )
    if mode == "retry_failed":
        return retry_failed_links(
            app,
            limit=params.get("limit", 50),
            concurrency=params.get("concurrency", 4),
        )
    if mode == "scheduled_sync":
        pages = params.get("pages", 2)
        concurrency = params.get("concurrency", 4)
        auto_repair = bool(params.get("auto_repair", True))
        repair_limit = params.get("repair_limit", 20)

        res = run_scrape(app, pages=pages, concurrency=concurrency)
        log.info("scheduled_sync quick scrape finished: %s", res)

        rep_res = None
        if auto_repair and res.get("status") == "success":
            with app.app_context():
                incomplete = count_incomplete_manga()
            if incomplete > 0:
                log.info(
                    "scheduled_sync auto-repair starting: %d incomplete (limit=%s, concurrency=%s)",
                    incomplete,
                    repair_limit,
                    concurrency,
                )
                rep_res = repair_incomplete_manga(
                    app,
                    limit=repair_limit,
                    concurrency=concurrency,
                )
                log.info("scheduled_sync auto-repair finished: %s", rep_res)
        return {"scrape": res, "repair": rep_res}

    raise ValueError(f"Unsupported worker mode: {mode}")


def _install_signal_handlers():
    def _handle_term(signum, _frame):
        log.warning("Worker PID %s received signal %s — requesting cancel", os.getpid(), signum)
        try:
            request_cancel()
        except Exception:
            pass

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_term)
            except (ValueError, OSError):
                pass


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="DoujinHub detached scraper worker")
    parser.add_argument("--mode", required=True, choices=sorted(SUPPORTED_MODES.keys()))
    parser.add_argument("--params", default="{}", help="JSON-encoded kwargs for the mode")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [pid=%(process)d] %(name)s: %(message)s",
    )
    _install_signal_handlers()

    try:
        params = json.loads(args.params or "{}")
        if not isinstance(params, dict):
            params = {}
    except ValueError as exc:
        log.error("Invalid --params JSON: %s", exc)
        set_progress(is_running=False, error=f"Invalid params JSON: {exc}")
        return 2

    os.environ["SCRAPER_AUTO_START"] = "0"
    from .. import create_app

    exit_code = 0
    try:
        app = create_app()
        res = _run_worker_mode(app, args.mode, params)
        log.info("Worker mode=%s completed: %s", args.mode, res)
    except Exception as exc:
        exit_code = 1
        log.exception("Worker mode=%s crashed: %s", args.mode, exc)
        set_progress(
            is_running=False,
            message=f"เกิดข้อผิดพลาดในโปรเซสพื้นหลัง: {str(exc)[:180]}",
            error=str(exc)[:500],
            log_entry=("err", f"Worker error: {str(exc)[:180]}"),
        )
    finally:
        # Guarantee progress is never left stuck as running by this PID
        try:
            cur = get_progress()
            if cur.get("is_running") and cur.get("pid") == os.getpid():
                set_progress(is_running=False)
        except Exception:
            pass
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
