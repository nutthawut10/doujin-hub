"""Initialize database: create schema, ensure indexes, and seed admin user."""
import os
import sys
import pymysql
from sqlalchemy import inspect, text

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app, ensure_admin_user
from app.extensions import db
from app.config import Config


def ensure_database():
    """Create the database if it doesn't exist."""
    cfg = Config()
    try:
        conn = pymysql.connect(
            host=cfg.DB_HOST,
            port=cfg.DB_PORT,
            user=cfg.DB_USER,
            password=cfg.DB_PASSWORD,
            charset="utf8mb4",
        )
        with conn.cursor() as c:
            c.execute(
                f"CREATE DATABASE IF NOT EXISTS `{cfg.DB_NAME}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        conn.commit()
        conn.close()
        print(f"[OK] database `{cfg.DB_NAME}` ready")
    except Exception as e:
        print(f"[WARN] cannot create database (likely no privilege on shared host): {e}")
        print("       continuing - assume the DB already exists.")


def ensure_indexes():
    """Ensure hot-column indexes exist on pre-existing tables."""
    inspector = inspect(db.engine)
    desired = [
        ("manga", "ix_manga_posted_at", "CREATE INDEX ix_manga_posted_at ON manga (posted_at)"),
        ("manga", "ix_manga_views", "CREATE INDEX ix_manga_views ON manga (views)"),
        ("manga", "ix_manga_is_published", "CREATE INDEX ix_manga_is_published ON manga (is_published)"),
        ("manga", "ix_manga_series_id", "CREATE INDEX ix_manga_series_id ON manga (series_id)"),
        ("manga", "ix_manga_pub_created", "CREATE INDEX ix_manga_pub_created ON manga (is_published, created_at)"),
        ("manga", "ix_manga_pub_views", "CREATE INDEX ix_manga_pub_views ON manga (is_published, views)"),
        ("tags", "ix_tags_type", "CREATE INDEX ix_tags_type ON tags (type)"),
        ("scrape_logs", "ix_scrape_logs_started_at", "CREATE INDEX ix_scrape_logs_started_at ON scrape_logs (started_at)"),
        ("favorites", "ix_favorites_user_id", "CREATE INDEX ix_favorites_user_id ON favorites (user_id)"),
        ("favorites", "ix_favorites_manga_id", "CREATE INDEX ix_favorites_manga_id ON favorites (manga_id)"),
        ("favorites", "ix_favorite_user_created", "CREATE INDEX ix_favorite_user_created ON favorites (user_id, created_at)"),
        ("reading_history", "ix_reading_history_user_id", "CREATE INDEX ix_reading_history_user_id ON reading_history (user_id)"),
        ("reading_history", "ix_reading_history_manga_id", "CREATE INDEX ix_reading_history_manga_id ON reading_history (manga_id)"),
        ("reading_history", "ix_reading_history_updated_at", "CREATE INDEX ix_reading_history_updated_at ON reading_history (updated_at)"),
        ("reading_history", "ix_history_user_updated", "CREATE INDEX ix_history_user_updated ON reading_history (user_id, updated_at)"),
    ]
    for table, idx_name, ddl in desired:
        try:
            existing = {i["name"] for i in inspector.get_indexes(table)}
            if idx_name not in existing:
                db.session.execute(text(ddl))
                db.session.commit()
                print(f"[OK] created index {idx_name} on {table}")
        except Exception as e:
            db.session.rollback()
            print(f"[WARN] index {idx_name} on {table} skipped: {e}")


def main():
    ensure_database()
    app = create_app()
    with app.app_context():
        db.create_all()
        print("[OK] tables created")
        ensure_indexes()

        username = app.config.get("ADMIN_USERNAME", "nutthawut10")
        status = ensure_admin_user(app)
        if status == "created":
            print(f"[OK] admin user `{username}` created")
        elif status == "updated":
            print(f"[OK] existing user `{username}` promoted to admin")
        elif status == "exists":
            print(f"[OK] admin user `{username}` already exists")
        else:
            print(
                f"[WARN] ADMIN_PASSWORD is not set in environment; "
                f"skipped creating admin `{username}`. Set ADMIN_PASSWORD in .env and re-run."
            )


if __name__ == "__main__":
    main()
