"""Password hashing and session helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import sqlite3

import bcrypt
from fastapi import Request

BCRYPT_ROUNDS = 12
BCRYPT_SHA256_PREFIX = "bcrypt_sha256$"
_BCRYPT_BODY_RE = re.compile(r"^[./A-Za-z0-9]{53}$")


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


def current_user(request: Request, conn: sqlite3.Connection) -> sqlite3.Row | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    user = conn.execute("SELECT id, username, is_admin FROM users WHERE id = ?", (uid,)).fetchone()
    if user is None:
        request.session.pop("uid", None)
    return user


class LoginRequired(Exception):
    def __init__(self, next_url: str = "/"):
        self.next_url = next_url


class AdminRequired(Exception):
    pass


def require_user(request: Request, conn: sqlite3.Connection) -> sqlite3.Row:
    user = current_user(request, conn)
    if user is None:
        raise LoginRequired(str(request.url.path) + (f"?{request.url.query}" if request.url.query else ""))
    return user


def require_admin(request: Request, conn: sqlite3.Connection) -> sqlite3.Row:
    user = require_user(request, conn)
    if not user["is_admin"]:
        raise AdminRequired()
    return user


def flash(request: Request, message: str, category: str = "info") -> None:
    request.session.setdefault("flash", [])
    request.session["flash"] = request.session["flash"] + [[category, message]]


def pop_flashes(request: Request) -> list:
    return request.session.pop("flash", [])
