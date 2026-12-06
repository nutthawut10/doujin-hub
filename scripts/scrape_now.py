"""Run a one-off scrape from the command line."""
import os
import sys
import argparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app
from app.scraper.miku import run_scrape


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=2)
    ap.add_argument("--max-items", type=int, default=None)
    args = ap.parse_args()
    app = create_app()
    res = run_scrape(app, max_pages=args.pages, max_items=args.max_items)
    print(res)


if __name__ == "__main__":
    main()
