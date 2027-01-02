"""Password hashing and session helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from urllib.parse import urlsplit

import bcrypt
from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

from . import config
from .models import User

BCRYPT_ROUNDS = 12
BCRYPT_SHA256_PREFIX = "bcrypt_sha256$"
_BCRYPT_BODY_RE = re.compile(r"^[./A-Za-z0-9]{53}$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,20}$")
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 256


def _prehash(password: str) -> bytes:
    """SHA-256 + base64 pre-hash (always 44 ASCII bytes, avoiding bcrypt's 72-byte limit)."""
    digest = hashlib.sha256(password.encode("utf-8")).digest()
    return base64.b64encode(digest)


def _parse_bcrypt_rounds(raw_hash: str) -> int | None:
    """Parse rounds from a standard 60-char bcrypt hash ($2a$/$2b$/$2y$), or return None if invalid."""
    if len(raw_hash) != 60:
        return None
    parts = raw_hash.split("$")
    if len(parts) != 4 or parts[0] != "" or parts[1] not in ("2a", "2b", "2y"):
        return None
    if len(parts[2]) != 2 or not parts[2].isdigit() or not _BCRYPT_BODY_RE.match(parts[3]):
        return None
    rounds = int(parts[2])
    return rounds if 4 <= rounds <= 31 else None


def hash_password(password: str) -> str:
    """Hash a password with SHA-256 pre-hashing + salted bcrypt."""
    hashed = bcrypt.hashpw(_prehash(password), bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode("ascii")
    return f"{BCRYPT_SHA256_PREFIX}{hashed}"


def _verify_legacy_pbkdf2(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        calc = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), int(iterations)).hex()
        return hmac.compare_digest(calc, digest)
    except (ValueError, TypeError):
        return False


def verify_password(password: str, stored: str) -> bool:
    if not isinstance(password, str) or not isinstance(stored, str) or not stored:
        return False
    if stored.startswith("pbkdf2_sha256$"):
        return _verify_legacy_pbkdf2(password, stored)
    if stored.startswith(BCRYPT_SHA256_PREFIX):
        raw_hash = stored[len(BCRYPT_SHA256_PREFIX):]
        if _parse_bcrypt_rounds(raw_hash) is None:
            return False
        try:
            return bcrypt.checkpw(_prehash(password), raw_hash.encode("ascii"))
        except (ValueError, TypeError):
            return False
    if _parse_bcrypt_rounds(stored) is not None:
        # Legacy raw bcrypt hash (pre-SHA-256 pre-hashing)
        try:
            pw_bytes = password.encode("utf-8")
            if len(pw_bytes) > 72:
                return False
            return bcrypt.checkpw(pw_bytes, stored.encode("ascii"))
        except (ValueError, TypeError):
            return False
    return False


def needs_rehash(stored: str) -> bool:
    """Return True if the stored hash should be upgraded to the current bcrypt_sha256 scheme."""
    if not isinstance(stored, str) or not stored:
        return False
    if stored.startswith("pbkdf2_sha256$"):
        try:
            algo, iterations, salt, digest = stored.split("$")
            int(iterations)
            return algo == "pbkdf2_sha256" and bool(salt) and bool(digest)
        except (ValueError, TypeError):
            return False
    if stored.startswith(BCRYPT_SHA256_PREFIX):
        rounds = _parse_bcrypt_rounds(stored[len(BCRYPT_SHA256_PREFIX):])
        return rounds is not None and rounds != BCRYPT_ROUNDS
    if _parse_bcrypt_rounds(stored) is not None:
        return True
    return False


def password_fingerprint(password_hash: str) -> str:
    """Short HMAC tag of the user's stored password hash to invalidate sessions on password change."""
    key = config.get_secret_key().encode("utf-8")
    return hmac.new(key, (password_hash or "").encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def login_session(request: Request, user_id: int, password_hash: str) -> None:
    """Regenerate session and bind it to the user's current password hash."""
    request.session.clear()
    request.session["uid"] = int(user_id)
    request.session["pw_sig"] = password_fingerprint(password_hash)
    get_csrf_token(request)


def current_user(request: Request, db: Session) -> dict | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    user = db.get(User, int(uid))
    if user is None or user.is_deleted:
        request.session.pop("uid", None)
        request.session.pop("pw_sig", None)
        return None
    sig = request.session.get("pw_sig")
    expected_sig = password_fingerprint(user.password_hash)
    if not isinstance(sig, str) or not hmac.compare_digest(sig, expected_sig):
        request.session.pop("uid", None)
        request.session.pop("pw_sig", None)
        return None
    if user.login_banned:
        request.session.pop("uid", None)
        request.session.pop("pw_sig", None)
        return None
    return {
        "id": user.id,
        "username": user.username,
        "is_admin": user.is_admin,
        "email": user.email or "",
        "email_verified": int(user.email_verified or 0),
        "has_password": bool((user.password_hash or "").strip()),
        "submit_ban_until": user.submit_ban_until,
        "submit_banned": int(user.submit_banned or 0),
        "login_banned": int(user.login_banned or 0),
        "privacy_policy_version": user.privacy_policy_version or "",
        "privacy_policy_agreed_at": user.privacy_policy_agreed_at,
    }


def user_needs_privacy_consent(user: dict | None) -> bool:
    """Return True if privacy consent is enabled and the user has not agreed to the current version."""
    if not user:
        return False
    if not config.is_privacy_consent_required():
        return False
    return (user.get("privacy_policy_version") or "").strip() != config.PRIVACY_POLICY_VERSION


def user_needs_account_setup(user: dict | None) -> bool:
    """Return True if the system option requires account setup and user is missing required fields."""
    if not user:
        return False
    if not config.is_account_setup_required():
        return False
    if not user.get("has_password"):
        return True
    email = (user.get("email") or "").strip()
    if not email:
        return True
    if config.is_email_verification_required() and not user.get("email_verified"):
        return True
    return False


class LoginRequired(Exception):
    def __init__(self, next_url: str = "/"):
        self.next_url = next_url


class AdminRequired(Exception):
    pass


def require_user(request: Request, db: Session) -> dict:
    user = current_user(request, db)
    if user is None:
        raise LoginRequired(str(request.url.path) + (f"?{request.url.query}" if request.url.query else ""))
    return user


def require_admin(request: Request, db: Session) -> dict:
    user = require_user(request, db)
    if not user["is_admin"]:
        raise AdminRequired()
    return user


def flash(request: Request, message: str, category: str = "info") -> None:
    request.session.setdefault("flash", [])
    request.session["flash"] = request.session["flash"] + [[category, message]]


def pop_flashes(request: Request) -> list:
    return request.session.pop("flash", [])


def safe_next_url(next_url: str | None) -> str:
    """Allow only internal relative paths starting with a single '/' (blocks open redirects)."""
    if not next_url or not isinstance(next_url, str):
        return "/"
    if not next_url.startswith("/") or next_url.startswith("//") or next_url.startswith("/\\"):
        return "/"
    if "\\" in next_url or any(ord(ch) < 32 or ord(ch) == 127 for ch in next_url):
        return "/"
    parsed = urlsplit(next_url)
    if parsed.scheme or parsed.netloc:
        return "/"
    return next_url


def get_csrf_token(request: Request) -> str:
    token = request.session.get("csrf_token")
    if not isinstance(token, str) or len(token) < 32:
        token = secrets.token_urlsafe(32)
        request.session["csrf_token"] = token
    return token


async def verify_csrf(request: Request) -> None:
    """FastAPI dependency protecting state-changing web requests against CSRF."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return

    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        raise HTTPException(403, "잘못된 요청 출처입니다.")

    origin = (request.headers.get("origin") or "").strip()
    if origin:
        if origin.lower() == "null":
            raise HTTPException(403, "잘못된 요청 출처입니다.")
        peer = request.client.host if request.client else None
        fwd_host = request.headers.get("x-forwarded-host") if config.is_trusted_proxy_ip(peer) else None
        expected_host = (fwd_host or request.headers.get("host") or "").strip().lower()
        origin_host = (urlsplit(origin).netloc or "").strip().lower()
        if expected_host and origin_host != expected_host:
            raise HTTPException(403, "잘못된 요청 출처입니다.")

    expected = request.session.get("csrf_token")
    if not isinstance(expected, str) or not expected:
        raise HTTPException(403, "CSRF 토큰이 유효하지 않습니다. 페이지를 새로고침한 뒤 다시 시도해 주세요.")

    submitted = request.headers.get("x-csrf-token")
    if not submitted:
        try:
            form = await request.form()
            val = form.get("csrf_token")
            submitted = val if isinstance(val, str) else None
        except Exception:
            submitted = None

    if not isinstance(submitted, str) or not hmac.compare_digest(expected, submitted):
        raise HTTPException(403, "CSRF 토큰이 유효하지 않습니다. 페이지를 새로고침한 뒤 다시 시도해 주세요.")
