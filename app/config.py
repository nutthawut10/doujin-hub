import os
from urllib.parse import quote_plus
from dotenv import load_dotenv

load_dotenv()


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


class Config:
    SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-in-production")

    DB_HOST = os.getenv("DB_HOST", "localhost")
    DB_PORT = _env_int("DB_PORT", 3306)
    DB_USER = os.getenv("DB_USER", "root")
    DB_PASSWORD = os.getenv("DB_PASSWORD", "")
    DB_NAME = os.getenv("DB_NAME", "doujin")

    SQLALCHEMY_DATABASE_URI = os.getenv("DATABASE_URL") or (
        f"mysql+pymysql://{DB_USER}:{quote_plus(DB_PASSWORD)}"
        f"@{DB_HOST}:{DB_PORT}/{DB_NAME}?charset=utf8mb4"
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = (
        {
            "pool_pre_ping": True,
            "pool_recycle": 280,
            "pool_size": _env_int("DB_POOL_SIZE", 10),
            "max_overflow": _env_int("DB_MAX_OVERFLOW", 20),
        }
        if SQLALCHEMY_DATABASE_URI.startswith("mysql")
        else {"pool_pre_ping": True}
    )

    # Security & Cookie settings
    _COOKIE_SECURE = os.getenv("COOKIE_SECURE", "0") == "1"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = _COOKIE_SECURE
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = "Lax"
    REMEMBER_COOKIE_SECURE = _COOKIE_SECURE
    WTF_CSRF_TIME_LIMIT = 3600
    MAX_CONTENT_LENGTH = 16 * 1024 * 1024  # 16 MB
    SEND_FILE_MAX_AGE_DEFAULT = 86400 * 7  # 7 days

    SCRAPER_BASE_URL = os.getenv("SCRAPER_BASE_URL", "https://miku-doujin.com").rstrip("/")
    SCRAPER_USER_AGENT = os.getenv(
        "SCRAPER_USER_AGENT",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    )
    SCRAPER_INTERVAL_MINUTES = _env_int("SCRAPER_INTERVAL_MINUTES", 60)
    SCRAPER_AUTO_START = os.getenv("SCRAPER_AUTO_START", "1") == "1"

    # Admin account (set ADMIN_PASSWORD in .env — never hardcode real passwords in source)
    ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "nutthawut10")
    ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
    ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "nutthawut10@nutthawut.dev")

    # SEO & Discovery
    SITE_URL = os.getenv("SITE_URL", "https://anime.nutthawut.dev").rstrip("/")
    GOOGLE_SITE_VERIFICATION = os.getenv("GOOGLE_SITE_VERIFICATION", "").strip()
    BING_SITE_VERIFICATION = os.getenv("BING_SITE_VERIFICATION", "").strip()
    INDEXNOW_KEY = os.getenv("INDEXNOW_KEY", "").strip()

    UPLOAD_FOLDER = os.path.join(os.path.dirname(os.path.dirname(__file__)), "app", "static", "uploads")
    PER_PAGE = 24
