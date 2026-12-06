import os
from flask import Flask
from .config import Config
from .extensions import db, login_manager


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)

    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)

    from .models import User

    @login_manager.user_loader
    def load_user(uid):
        return User.query.get(int(uid))

    # Blueprints
    from .routes.main import bp as main_bp
    from .routes.auth import bp as auth_bp
    from .routes.reader import bp as reader_bp
    from .routes.admin import bp as admin_bp
    from .routes.api import bp as api_bp

    app.register_blueprint(main_bp)
    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(reader_bp, url_prefix="/read")
    app.register_blueprint(admin_bp, url_prefix="/admin")
    app.register_blueprint(api_bp, url_prefix="/api")

    # Context processors
    from .models import Tag

    @app.context_processor
    def inject_globals():
        try:
            top_tags = Tag.query.filter_by(type="genre").limit(20).all()
        except Exception:
            top_tags = []
        return {"top_tags": top_tags}

    # Scheduler (avoid double-start under Flask debug reloader)
    if app.config.get("SCRAPER_AUTO_START"):
        if not app.debug or os.getenv("WERKZEUG_RUN_MAIN") == "true":
            try:
                from .scraper.scheduler import start_scheduler
                start_scheduler(app)
            except Exception as e:
                app.logger.warning(f"Scheduler not started: {e}")

    return app
