from datetime import datetime
from werkzeug.security import generate_password_hash, check_password_hash
from flask_login import UserMixin
from .extensions import db


manga_tags = db.Table(
    "manga_tags",
    db.Column("manga_id", db.Integer, db.ForeignKey("manga.id", ondelete="CASCADE"), primary_key=True),
    db.Column("tag_id", db.Integer, db.ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True),
)


class User(db.Model, UserMixin):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False)
    email = db.Column(db.String(128), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def set_password(self, raw):
        self.password_hash = generate_password_hash(raw)

    def check_password(self, raw):
        return check_password_hash(self.password_hash, raw)


class Series(db.Model):
    __tablename__ = "series"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), unique=True, nullable=False)
    slug = db.Column(db.String(255), unique=True, nullable=False)
    description = db.Column(db.Text)
    cover_url = db.Column(db.String(512))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    manga = db.relationship("Manga", backref="series", lazy="dynamic")


class Tag(db.Model):
    __tablename__ = "tags"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(128), nullable=False)
    slug = db.Column(db.String(160), nullable=False)
    type = db.Column(db.String(20), default="genre", index=True)  # genre / artist / parody / character / language
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint("type", "slug", name="uq_tag_type_slug"),)


class Manga(db.Model):
    __tablename__ = "manga"
    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(255), unique=True, nullable=False, index=True)
    title = db.Column(db.String(512), nullable=False)
    source_url = db.Column(db.String(512), unique=True, nullable=False)
    source_id = db.Column(db.String(64), index=True)
    cover_url = db.Column(db.String(512))
    cover_local = db.Column(db.String(512))
    description = db.Column(db.Text)
    artist = db.Column(db.String(255), index=True)
    parody = db.Column(db.String(255), index=True)
    series_id = db.Column(db.Integer, db.ForeignKey("series.id", ondelete="SET NULL"), index=True)
    page_count = db.Column(db.Integer, default=0)
    views = db.Column(db.Integer, default=0, index=True)
    is_cached = db.Column(db.Boolean, default=False)
    is_published = db.Column(db.Boolean, default=True, index=True)
    posted_at = db.Column(db.DateTime, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.Index("ix_manga_pub_created", "is_published", "created_at"),
        db.Index("ix_manga_pub_views", "is_published", "views"),
    )

    pages = db.relationship("Page", backref="manga", lazy="dynamic", cascade="all, delete-orphan", order_by="Page.page_number")
    tags = db.relationship("Tag", secondary=manga_tags, backref=db.backref("manga", lazy="dynamic"))


class Page(db.Model):
    __tablename__ = "pages"
    id = db.Column(db.Integer, primary_key=True)
    manga_id = db.Column(db.Integer, db.ForeignKey("manga.id", ondelete="CASCADE"), nullable=False, index=True)
    page_number = db.Column(db.Integer, nullable=False)
    image_url = db.Column(db.String(512), nullable=False)
    local_path = db.Column(db.String(512))

    __table_args__ = (db.UniqueConstraint("manga_id", "page_number", name="uq_page"),)


class ViewLog(db.Model):
    __tablename__ = "view_logs"
    id = db.Column(db.Integer, primary_key=True)
    manga_id = db.Column(db.Integer, db.ForeignKey("manga.id", ondelete="CASCADE"), index=True)
    ip = db.Column(db.String(64))
    user_agent = db.Column(db.String(255))
    viewed_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class ScrapeLog(db.Model):
    __tablename__ = "scrape_logs"
    id = db.Column(db.Integer, primary_key=True)
    started_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    finished_at = db.Column(db.DateTime)
    status = db.Column(db.String(32), default="running")  # running / success / failed
    items_added = db.Column(db.Integer, default=0)
    items_updated = db.Column(db.Integer, default=0)
    message = db.Column(db.Text)


class SourceLink(db.Model):
    __tablename__ = "source_links"
    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(255), unique=True, nullable=False, index=True)
    url = db.Column(db.String(512), unique=True, nullable=False)
    title = db.Column(db.String(512))
    status = db.Column(db.String(20), default="pending", index=True)  # pending / fetched / failed / skipped
    discovered_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    fetched_at = db.Column(db.DateTime)
    manga_id = db.Column(db.Integer, db.ForeignKey("manga.id", ondelete="SET NULL"))
    error = db.Column(db.String(512))


class Favorite(db.Model):
    __tablename__ = "favorites"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    manga_id = db.Column(db.Integer, db.ForeignKey("manga.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    __table_args__ = (
        db.UniqueConstraint("user_id", "manga_id", name="uq_favorite_user_manga"),
        db.Index("ix_favorite_user_created", "user_id", "created_at"),
    )

    manga = db.relationship(
        "Manga",
        backref=db.backref("favorites", cascade="all, delete-orphan", passive_deletes=True),
        lazy="joined",
    )
    user = db.relationship(
        "User",
        backref=db.backref("favorites", cascade="all, delete-orphan", passive_deletes=True),
    )


class ReadingHistory(db.Model):
    __tablename__ = "reading_history"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    manga_id = db.Column(db.Integer, db.ForeignKey("manga.id", ondelete="CASCADE"), nullable=False, index=True)
    page_number = db.Column(db.Integer, default=1, nullable=False)
    total_pages = db.Column(db.Integer, default=0, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, index=True)

    __table_args__ = (
        db.UniqueConstraint("user_id", "manga_id", name="uq_history_user_manga"),
        db.Index("ix_history_user_updated", "user_id", "updated_at"),
    )

    manga = db.relationship(
        "Manga",
        backref=db.backref("reading_histories", cascade="all, delete-orphan", passive_deletes=True),
        lazy="joined",
    )
    user = db.relationship(
        "User",
        backref=db.backref("reading_histories", cascade="all, delete-orphan", passive_deletes=True),
    )


class Setting(db.Model):
    __tablename__ = "settings"
    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text)
