"""Run a one-off scrape from the command line (foreground or detached background worker)."""
import argparse
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.scraper.miku import (
    crawl_all_links,
    fetch_pending_links,
    repair_incomplete_manga,
    retry_failed_links,
    run_scrape,
)
from app.scraper.worker import start_background_job


def main():
    ap = argparse.ArgumentParser(description="Run DoujinHub scraper from CLI.")
    ap.add_argument(
        "--mode",
        choices=["quick", "crawl", "fetch", "repair", "retry-failed"],
        default="quick",
        help="Scrape mode: quick (default), crawl (sitemap/links), fetch (pending queue), repair (incomplete manga), retry-failed (failed links)",
    )
    ap.add_argument("--pages", type=int, default=2, help="Max listing pages (quick/crawl; 0 = full sitemap for crawl)")
    ap.add_argument("--max-items", type=int, default=None, help="Max items to process (quick/fetch/repair/retry-failed)")
    ap.add_argument("--concurrency", type=int, default=4, help="Concurrent HTTP fetch workers (1-6, default 4)")
    ap.add_argument("--no-stop", action="store_true", help="Do not stop crawl when no new links found")
    ap.add_argument("--background", action="store_true", help="Launch as a detached background worker process")
    ap.add_argument("-v", "--verbose", action="store_true", help="Enable verbose logging")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    concurrency = max(1, min(6, args.concurrency))

    if args.background:
        if args.mode == "crawl":
            ok, msg = start_background_job(
                "crawl",
                max_pages=args.pages if args.pages > 0 else None,
                stop_when_no_new=not args.no_stop,
            )
        elif args.mode == "fetch":
            ok, msg = start_background_job(
                "fetch_pending",
                limit=args.max_items,
                concurrency=concurrency,
            )
        elif args.mode == "repair":
            ok, msg = start_background_job(
                "repair",
                limit=args.max_items or 50,
                concurrency=concurrency,
            )
        elif args.mode == "retry-failed":
            ok, msg = start_background_job(
                "retry_failed",
                limit=args.max_items or 50,
                concurrency=concurrency,
            )
        else:
            ok, msg = start_background_job(
                "quick",
                pages=args.pages,
                max_items=args.max_items,
                concurrency=concurrency,
            )
        print(msg)
        sys.exit(0 if ok else 1)

    os.environ["SCRAPER_AUTO_START"] = "0"
    from app import create_app

    app = create_app()
    if args.mode == "crawl":
        res = crawl_all_links(
            app,
            max_pages=args.pages if args.pages > 0 else None,
            stop_when_no_new=not args.no_stop,
        )
    elif args.mode == "fetch":
        res = fetch_pending_links(app, limit=args.max_items, concurrency=concurrency)
    elif args.mode == "repair":
        res = repair_incomplete_manga(app, limit=args.max_items or 50, concurrency=concurrency)
    elif args.mode == "retry-failed":
        res = retry_failed_links(app, limit=args.max_items or 50, concurrency=concurrency)
    else:
        res = run_scrape(
            app,
            pages=args.pages,
            max_items=args.max_items,
            concurrency=concurrency,
        )
    print(res)


if __name__ == "__main__":
    main()
