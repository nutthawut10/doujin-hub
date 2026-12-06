"""Initialize database: create schema, seed admin user."""
import os
import sys
import pymysql
from urllib.parse import quote_plus

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app
from app.extensions import db
from app.models import User
from app.config import Config


def ensure_database():
    """Create the database if it doesn't exist."""
    cfg = Config()
    try:
        conn = pymysql.connect(
            host=cfg.DB_HOST, port=cfg.DB_PORT,
            user=cfg.DB_USER, password=cfg.DB_PASSWORD,
            charset="utf8mb4",
        )
        with conn.cursor() as c:
            c.execute(f"CREATE DATABASE IF NOT EXISTS `{cfg.DB_NAME}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        conn.commit()
        conn.close()
        print(f"[OK] database `{cfg.DB_NAME}` ready")
    except Exception as e:
        print(f"[WARN] cannot create database (likely no privilege on shared host): {e}")
        print("       continuing - assume the DB already exists.")


def main():
    ensure_database()
    app = create_app()
    with app.app_context():
        db.create_all()
        print("[OK] tables created")
        if not User.query.filter_by(is_admin=True).first():
            u = User(
                username=app.config["ADMIN_USERNAME"],
                email=app.config["ADMIN_EMAIL"],
                is_admin=True,
            )
            u.set_password(app.config["ADMIN_PASSWORD"])
            db.session.add(u)
            db.session.commit()
            print(f"[OK] admin created: {u.username} / {app.config['ADMIN_PASSWORD']}")
        else:
            print("[OK] admin already exists")


if __name__ == "__main__":
    main()
