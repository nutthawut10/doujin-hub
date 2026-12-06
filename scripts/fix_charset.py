"""
Fix mojibake when DB/tables were created as latin1 but UTF-8 bytes were stored.
Strategy: convert each text column to VARBINARY, then to utf8mb4 -> reinterprets
existing bytes as UTF-8 (recovers Thai characters) without data loss.
"""
import os
import sys
import pymysql

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.config import Config


# Map of (table, column) -> SQL type to restore after binary cast
COLUMNS = [
    ("users", "username", "VARCHAR(64)"),
    ("users", "email", "VARCHAR(128)"),
    ("users", "password_hash", "VARCHAR(255)"),
    ("series", "name", "VARCHAR(255)"),
    ("series", "slug", "VARCHAR(255)"),
    ("series", "description", "TEXT"),
    ("series", "cover_url", "VARCHAR(512)"),
    ("tags", "name", "VARCHAR(128)"),
    ("tags", "slug", "VARCHAR(160)"),
    ("tags", "type", "VARCHAR(20)"),
    ("manga", "slug", "VARCHAR(255)"),
    ("manga", "title", "VARCHAR(512)"),
    ("manga", "source_url", "VARCHAR(512)"),
    ("manga", "source_id", "VARCHAR(64)"),
    ("manga", "cover_url", "VARCHAR(512)"),
    ("manga", "cover_local", "VARCHAR(512)"),
    ("manga", "description", "TEXT"),
    ("manga", "artist", "VARCHAR(255)"),
    ("manga", "parody", "VARCHAR(255)"),
    ("pages", "image_url", "VARCHAR(512)"),
    ("pages", "local_path", "VARCHAR(512)"),
    ("scrape_logs", "status", "VARCHAR(32)"),
    ("scrape_logs", "message", "TEXT"),
    ("view_logs", "ip", "VARCHAR(64)"),
    ("view_logs", "user_agent", "VARCHAR(255)"),
    ("settings", "value", "TEXT"),
    ("source_links", "slug", "VARCHAR(255)"),
    ("source_links", "url", "VARCHAR(512)"),
    ("source_links", "title", "VARCHAR(512)"),
    ("source_links", "status", "VARCHAR(20)"),
    ("source_links", "error", "VARCHAR(512)"),
]

import re

def to_binary(coltype):
    if coltype.upper() == "TEXT":
        return "BLOB"
    m = re.match(r"VARCHAR\((\d+)\)", coltype, re.I)
    if m:
        return f"VARBINARY({m.group(1)})"
    raise ValueError(f"unsupported coltype: {coltype}")


def main():
    cfg = Config()
    conn = pymysql.connect(
        host=cfg.DB_HOST, port=cfg.DB_PORT,
        user=cfg.DB_USER, password=cfg.DB_PASSWORD,
        database=cfg.DB_NAME, charset="utf8mb4",
    )
    cur = conn.cursor()

    print(f"[*] altering database `{cfg.DB_NAME}` -> utf8mb4")
    try:
        cur.execute(f"ALTER DATABASE `{cfg.DB_NAME}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    except Exception as e:
        print(f"  [warn] {e} (may need cPanel admin)")

    # Get list of existing tables
    cur.execute("SHOW TABLES")
    existing = {r[0] for r in cur.fetchall()}

    for table, col, coltype in COLUMNS:
        if table not in existing:
            continue
        bintype = to_binary(coltype)
        try:
            print(f"[*] {table}.{col}: {coltype} -> {bintype} -> utf8mb4 {coltype}")
            cur.execute(f"ALTER TABLE `{table}` MODIFY `{col}` {bintype}")
            cur.execute(f"ALTER TABLE `{table}` MODIFY `{col}` {coltype} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        except Exception as e:
            print(f"  [err] {table}.{col}: {e}")

    # Convert remaining table default charset
    for table in existing:
        try:
            cur.execute(f"ALTER TABLE `{table}` DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        except Exception as e:
            print(f"  [warn] table default {table}: {e}")

    conn.commit()
    cur.close()
    conn.close()
    print("[OK] done. Restart the Flask app.")


if __name__ == "__main__":
    main()
