"""Run a one-off scrape from the command line."""
import argparse
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app
from app.scraper.miku import run_scrape, crawl_all_links, fetch_links


def main():
    ap = argparse.ArgumentParser(description="Run DoujinHub scraper from CLI.")
    ap.add_argument(
        "--mode",
        choices=["quick", "crawl", "fetch"],
        default="quick",
        help="Scrape mode: quick (default), crawl (links only), fetch (pending queue)",
    )
    ap.add_argument("--pages", type=int, default=2, help="Max listing pages (quick/crawl)")
    ap.add_argument("--max-items", type=int, default=None, help="Max items to process (quick/fetch)")
    ap.add_argument("--no-stop", action="store_true", help="Do not stop crawl when no new links found")
    ap.add_argument("-v", "--verbose", action="store_true", help="Enable verbose logging")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    app = create_app()
    if args.mode == "crawl":
        res = crawl_all_links(
            app,
            max_pages=args.pages if args.pages > 0 else None,
            stop_when_no_new=not args.no_stop,
        )
    elif args.mode == "fetch":
        res = fetch_links(app, link_ids=None, limit=args.max_items)
    else:
        res = run_scrape(app, max_pages=args.pages, max_items=args.max_items)
    print(res)


if __name__ == "__main__":
    main()
