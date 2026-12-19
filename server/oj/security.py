"""Password hashing and session helpers."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3

from fastapi import Request

ITERATIONS = 260_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), ITERATIONS).hex()
    return f"pbkdf2_sha256${ITERATIONS}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt, digest = stored.split("$")
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    calc = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iterations)).hex()
    return hmac.compare_digest(calc, digest)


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
