import logging
from apscheduler.schedulers.background import BackgroundScheduler

from .miku import run_scrape

log = logging.getLogger(__name__)
_scheduler = None


def start_scheduler(app):
    global _scheduler
    if _scheduler:
        return _scheduler
    _scheduler = BackgroundScheduler(daemon=True, timezone="UTC")
    minutes = max(5, int(app.config.get("SCRAPER_INTERVAL_MINUTES", 60)))

    def job():
        try:
            res = run_scrape(app, max_pages=2)
            log.info("scheduled scrape: %s", res)
        except Exception as e:
            log.exception("scheduled scrape failed: %s", e)

    _scheduler.add_job(job, "interval", minutes=minutes, id="miku_scrape", replace_existing=True)
    _scheduler.start()
    log.info("Scheduler started, interval=%s minutes", minutes)
    return _scheduler


def get_scheduler():
    return _scheduler
