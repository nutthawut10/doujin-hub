import re
import time
import threading
from urllib.parse import urlparse

from flask import Blueprint, render_template, request, redirect, url_for, flash
from flask_login import login_user, logout_user, login_required, current_user
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..models import User

bp = Blueprint("auth", __name__)

USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,32}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

# Lightweight in-memory sliding-window rate limiter (10 attempts / 5 minutes per IP)
RATE_LIMIT_MAX_ATTEMPTS = 10
RATE_LIMIT_WINDOW_SEC = 300
_rate_lock = threading.Lock()
_rate_buckets: dict[tuple[str, str], list[float]] = {}


def _get_client_ip() -> str:
    return (request.remote_addr or "unknown").strip()


def _check_rate_limit(action: str) -> tuple[bool, int]:
    """Record an attempt for (action, ip) and return (allowed, retry_after_sec)."""
    now = time.monotonic()
    cutoff = now - RATE_LIMIT_WINDOW_SEC
    key = (action, _get_client_ip())

    with _rate_lock:
        # Opportunistic cleanup if bucket map grows large
        if len(_rate_buckets) > 2048:
            stale = [k for k, ts in _rate_buckets.items() if not ts or ts[-1] < cutoff]
            for k in stale:
                _rate_buckets.pop(k, None)

        timestamps = [t for t in _rate_buckets.get(key, []) if t > cutoff]
        if len(timestamps) >= RATE_LIMIT_MAX_ATTEMPTS:
            retry_after = max(1, int(RATE_LIMIT_WINDOW_SEC - (now - timestamps[0])))
            _rate_buckets[key] = timestamps
            return False, retry_after

        timestamps.append(now)
        _rate_buckets[key] = timestamps
        return True, 0


def _reset_rate_limit(action: str) -> None:
    key = (action, _get_client_ip())
    with _rate_lock:
        _rate_buckets.pop(key, None)


_DISALLOWED_NEXT_PATHS = frozenset({"/auth/login", "/auth/register", "/auth/logout"})


def _is_safe_redirect_url(target: str | None) -> bool:
    """Prevent open redirects and auth redirect loops: allow only relative non-auth paths."""
    if not target:
        return False
    target = target.strip()
    if not target.startswith("/") or target.startswith("//") or "\\" in target:
        return False
    if any(ord(c) < 32 or ord(c) == 127 for c in target):
        return False
    parsed = urlparse(target)
    if parsed.scheme != "" or parsed.netloc != "":
        return False
    norm_path = parsed.path.rstrip("/") or "/"
    if norm_path in _DISALLOWED_NEXT_PATHS:
        return False
    return True


def _safe_next_url(default_endpoint: str) -> str:
    nxt = request.args.get("next") or request.form.get("next")
    if _is_safe_redirect_url(nxt):
        return nxt.strip()
    return url_for(default_endpoint)


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        default_ep = "admin.dashboard" if current_user.is_admin else "main.index"
        return redirect(_safe_next_url(default_ep))

    next_url = request.args.get("next") or request.form.get("next") or ""
    if not _is_safe_redirect_url(next_url):
        next_url = ""

    username = ""
    if request.method == "POST":
        allowed, retry_after = _check_rate_limit("login")
        username = (request.form.get("username") or "").strip()
        if not allowed:
            mins = max(1, (retry_after + 59) // 60)
            flash(f"พยายามเข้าสู่ระบบบ่อยเกินไป กรุณารออีกประมาณ {mins} นาที", "danger")
            return render_template("auth/login.html", username=username, next_url=next_url), 429

        password = request.form.get("password") or ""
        remember = bool(request.form.get("remember"))

        if not username or not password:
            flash("กรุณากรอกชื่อผู้ใช้และรหัสผ่าน", "warning")
            return render_template("auth/login.html", username=username, next_url=next_url), 400

        user = User.query.filter(
            (func.lower(User.username) == username.lower())
            | (func.lower(User.email) == username.lower())
        ).first()
        if user and user.check_password(password):
            _reset_rate_limit("login")
            login_user(user, remember=remember)
            flash("เข้าสู่ระบบสำเร็จ", "success")
            default_ep = "admin.dashboard" if user.is_admin else "main.index"
            return redirect(_safe_next_url(default_ep))

        flash("ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง", "danger")
        return render_template("auth/login.html", username=username, next_url=next_url), 401

    return render_template("auth/login.html", username=username, next_url=next_url)


@bp.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("main.index"))

    next_url = request.args.get("next") or request.form.get("next") or ""
    if not _is_safe_redirect_url(next_url):
        next_url = ""

    errors: dict[str, str] = {}
    form_data = {"username": "", "email": ""}

    if request.method == "POST":
        allowed, retry_after = _check_rate_limit("register")
        username = (request.form.get("username") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""
        form_data = {"username": username, "email": email}

        if not allowed:
            mins = max(1, (retry_after + 59) // 60)
            flash(f"สมัครสมาชิกบ่อยเกินไป กรุณารออีกประมาณ {mins} นาที", "danger")
            return (
                render_template(
                    "auth/register.html",
                    errors=errors,
                    form_data=form_data,
                    next_url=next_url,
                ),
                429,
            )

        # Username validation: 3-32 chars, alphanumeric + underscore
        if not username:
            errors["username"] = "กรุณากรอกชื่อผู้ใช้"
        elif not USERNAME_RE.match(username):
            errors["username"] = "ชื่อผู้ใช้ต้องมี 3-32 ตัวอักษร (a-z, A-Z, 0-9, _ เท่านั้น)"

        # Email validation
        if not email:
            errors["email"] = "กรุณากรอกอีเมล"
        elif len(email) > 128 or not EMAIL_RE.match(email):
            errors["email"] = "รูปแบบอีเมลไม่ถูกต้อง"

        # Password validation
        if len(password) < 8:
            errors["password"] = "รหัสผ่านต้องมีอย่างน้อย 8 ตัวอักษร"
        if password != confirm_password:
            errors["confirm_password"] = "รหัสผ่านยืนยันไม่ตรงกัน"

        # Duplicate checks (only if format valid)
        if "username" not in errors:
            if User.query.filter(func.lower(User.username) == username.lower()).first():
                errors["username"] = "ชื่อผู้ใช้นี้ถูกใช้งานแล้ว"
        if "email" not in errors:
            if User.query.filter(func.lower(User.email) == email).first():
                errors["email"] = "อีเมลนี้ถูกใช้งานแล้ว"

        if errors:
            return (
                render_template(
                    "auth/register.html",
                    errors=errors,
                    form_data=form_data,
                    next_url=next_url,
                ),
                400,
            )

        user = User(username=username, email=email, is_admin=False)
        user.set_password(password)
        db.session.add(user)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            errors["username"] = "ชื่อผู้ใช้หรืออีเมลนี้ถูกใช้งานแล้ว"
            return (
                render_template(
                    "auth/register.html",
                    errors=errors,
                    form_data=form_data,
                    next_url=next_url,
                ),
                400,
            )

        _reset_rate_limit("register")
        login_user(user, remember=True)
        flash("สมัครสมาชิกสำเร็จ ยินดีต้อนรับ!", "success")
        return redirect(_safe_next_url("main.index"))

    return render_template(
        "auth/register.html",
        errors=errors,
        form_data=form_data,
        next_url=next_url,
    )


@bp.route("/logout")
@login_required
def logout():
    logout_user()
    flash("ออกจากระบบแล้ว", "info")
    return redirect(url_for("auth.login"))
