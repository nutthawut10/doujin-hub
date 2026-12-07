import os
import time
from types import SimpleNamespace
from flask import Flask, g, jsonify, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import func, text
from werkzeug.middleware.proxy_fix import ProxyFix

from .config import Config
from .extensions import db, login_manager, csrf

_APP_START_TIME = time.monotonic()
_TOP_TAGS_CACHE = {"ts": 0.0, "loaded": False, "data": []}
_TOP_TAGS_TTL = 300.0  # 5 minutes


def invalidate_top_tags_cache():
    """Clear the in-memory top-tags cache after tag mutations."""
    _TOP_TAGS_CACHE["ts"] = 0.0
    _TOP_TAGS_CACHE["loaded"] = False
    _TOP_TAGS_CACHE["data"] = []


def ensure_admin_user(app):
    """Ensure the configured admin user (default: nutthawut10) exists with is_admin=True.

    Reads ADMIN_PASSWORD from config/env and never hardcodes credentials.
    Returns a status string: 'created', 'updated', 'exists', or 'skipped'.
    """
    from .models import User

    username = (app.config.get("ADMIN_USERNAME") or "nutthawut10").strip()
    email = (app.config.get("ADMIN_EMAIL") or f"{username}@nutthawut.dev").strip().lower()
    password = app.config.get("ADMIN_PASSWORD") or ""

    existing = User.query.filter_by(username=username).first()
    if existing:
        changed = False
        if not existing.is_admin:
            existing.is_admin = True
            changed = True
        if changed:
            db.session.commit()
            return "updated"
        return "exists"

    if not password:
        return "skipped"

    # Guard against email collision
    if User.query.filter_by(email=email).first():
        email = f"{username}@admin.local"

    admin = User(username=username, email=email, is_admin=True)
    admin.set_password(password)
    db.session.add(admin)
    db.session.commit()
    return "created"


def build_health_payload():
    """Run DB health probe and return (payload_dict, http_status)."""
    from .models import Manga

    uptime_sec = round(time.monotonic() - _APP_START_TIME, 1)
    try:
        db.session.execute(text("SELECT 1"))
        manga_count = int(db.session.query(func.count(Manga.id)).scalar() or 0)
        return (
            {
                "status": "ok",
                "db": "ok",
                "manga_count": manga_count,
                "uptime_sec": uptime_sec,
            },
            200,
        )
    except Exception:
        db.session.rollback()
        return (
            {
                "status": "degraded",
                "db": "error",
                "manga_count": None,
                "uptime_sec": uptime_sec,
            },
            503,
        )


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)

    # Trust reverse-proxy headers (Nginx) for scheme, host, and client IP
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)

    from .models import User, Tag, Favorite, ReadingHistory  # noqa: F401

    @login_manager.user_loader
    def load_user(uid):
        try:
            return db.session.get(User, int(uid))
        except Exception:
            return None

    # Blueprints
    from .routes.main import bp as main_bp
    from .routes.auth import bp as auth_bp
    from .routes.reader import bp as reader_bp
    from .routes.admin import bp as admin_bp
    from .routes.api import bp as api_bp
    from .routes.seo import bp as seo_bp

    app.register_blueprint(main_bp)
    app.register_blueprint(seo_bp)
    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(reader_bp, url_prefix="/read")
    app.register_blueprint(admin_bp, url_prefix="/admin")
    app.register_blueprint(api_bp, url_prefix="/api")

    # Health check endpoint for web monitoring
    @app.route("/health")
    def health():
        payload, status_code = build_health_payload()
        resp = jsonify(payload)
        resp.headers["Cache-Control"] = "no-store"
        return resp, status_code

    # Public indexable catalog & SEO endpoints vs strict login-to-read gate
    _public_catalog_endpoints = frozenset({
        "main.index",
        "main.detail",
        "main.all_genres",
        "main.genre",
        "main.artist",
        "main.series",
        "main.search",
    })
    _public_endpoints = _public_catalog_endpoints | frozenset({
        "auth.login",
        "auth.register",
        "auth.logout",
        "static",
        "health",
        "api.api_health",
    })

    @app.before_request
    def require_login_everywhere():
        if request.path in ("/health", "/api/health"):
            return None
        endpoint = request.endpoint or ""
        if endpoint in _public_endpoints or endpoint.startswith("seo.") or endpoint.startswith("auth."):
            return None
        if current_user.is_authenticated:
            return None
        if request.path.startswith("/api/") or request.path == "/api":
            resp = jsonify({"error": "authentication required"})
            resp.headers["Cache-Control"] = "no-store"
            return resp, 401
        next_target = request.full_path if request.query_string else request.path
        return redirect(url_for("auth.login", next=next_target))

    # Initialize CSRFProtect after require_login_everywhere so unauthenticated
    # API POSTs receive 401 instead of 400 CSRF errors, while public auth forms
    # and all authenticated POSTs remain strictly CSRF-protected.
    csrf.init_app(app)

    # Security & caching headers
    @app.after_request
    def add_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), interest-cohort=()",
        )
        is_https = (
            request.is_secure
            or request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https"
        )
        if is_https:
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
        endpoint = request.endpoint or ""
        if request.path.startswith("/static/"):
            if "Cache-Control" not in response.headers:
                response.headers["Cache-Control"] = "public, max-age=604800"
        elif request.path in ("/health", "/api/health"):
            response.headers["Cache-Control"] = "no-store"
        elif current_user.is_authenticated:
            response.headers["Cache-Control"] = "private, no-store"
        elif (
            response.status_code == 200
            and (endpoint.startswith("seo.") or endpoint in _public_catalog_endpoints)
        ):
            response.headers["Cache-Control"] = "public, max-age=300"
            if endpoint in _public_catalog_endpoints:
                response.vary.add("Cookie")
        else:
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "text/html" in content_type or "application/json" in content_type:
                response.headers["Cache-Control"] = "private, no-store"
        return response

    # Context processors (with lightweight 5-minute TTL cache)
    @app.context_processor
    def inject_globals():
        now = time.monotonic()
        if not _TOP_TAGS_CACHE["loaded"] or (now - _TOP_TAGS_CACHE["ts"] > _TOP_TAGS_TTL):
            try:
                rows = (
                    db.session.query(Tag.id, Tag.name, Tag.slug, Tag.type)
                    .filter(Tag.type == "genre")
                    .limit(20)
                    .all()
                )
                _TOP_TAGS_CACHE["data"] = [
                    SimpleNamespace(id=r[0], name=r[1], slug=r[2], type=r[3]) for r in rows
                ]
                _TOP_TAGS_CACHE["ts"] = now
                _TOP_TAGS_CACHE["loaded"] = True
            except Exception:
                db.session.rollback()

        fav_ids = getattr(g, "_favorite_ids", None)
        if fav_ids is None:
            fav_ids = set()
            if current_user.is_authenticated:
                try:
                    fav_rows = (
                        db.session.query(Favorite.manga_id)
                        .filter(Favorite.user_id == current_user.id)
                        .all()
                    )
                    fav_ids = {r[0] for r in fav_rows}
                except Exception:
                    db.session.rollback()
                    fav_ids = set()
            g._favorite_ids = fav_ids

        return {
            "top_tags": _TOP_TAGS_CACHE["data"],
            "favorite_ids": fav_ids,
            "site_url": (app.config.get("SITE_URL") or "https://anime.nutthawut.dev").rstrip("/"),
            "google_site_verification": app.config.get("GOOGLE_SITE_VERIFICATION") or "",
            "bing_site_verification": app.config.get("BING_SITE_VERIFICATION") or "",
        }

    # Custom error handlers
    @app.errorhandler(400)
    def bad_request_error(error):
        if request.path.startswith("/api/") or request.path == "/api":
            desc_msg = getattr(error, "description", None) or "bad request"
            return jsonify({"error": str(desc_msg)}), 400
        return error

    @app.errorhandler(403)
    def forbidden_error(error):
        if request.path.startswith("/api/") or request.path == "/api":
            return jsonify({"error": "forbidden"}), 403
        return render_template("errors/403.html"), 403

    @app.errorhandler(404)
    def not_found_error(error):
        if request.path.startswith("/api/") or request.path == "/api":
            return jsonify({"error": "not found"}), 404
        return render_template("errors/404.html"), 404

    @app.errorhandler(500)
    def internal_error(error):
        db.session.rollback()
        if request.path.startswith("/api/") or request.path == "/api":
            return jsonify({"error": "internal server error"}), 500
        return render_template("errors/500.html"), 500

    # Ensure configured admin user exists on startup (non-fatal if DB unavailable)
    if app.config.get("ADMIN_PASSWORD"):
        try:
            with app.app_context():
                ensure_admin_user(app)
        except Exception as e:
            app.logger.debug(f"Admin bootstrap skipped: {e}")

    # Scheduler (avoid double-start under Flask debug reloader)
    if app.config.get("SCRAPER_AUTO_START"):
        if not app.debug or os.getenv("WERKZEUG_RUN_MAIN") == "true":
            try:
                from .scraper.scheduler import start_scheduler
                start_scheduler(app)
            except Exception as e:
                app.logger.warning(f"Scheduler not started: {e}")

    return app
