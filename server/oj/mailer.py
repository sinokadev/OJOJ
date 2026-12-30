"""Resend-compatible email delivery and one-time email token helpers."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import secrets
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import Request
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import config
from .db import now, transaction
from .models import EmailToken

log = logging.getLogger("oj.mailer")

VERIFY_TOKEN_TTL_MINUTES = 60
RESET_TOKEN_TTL_MINUTES = 30
ADMIN_CODE_TTL_MINUTES = 10
_ISO_UTC_FMT = "%Y-%m-%d %H:%M:%S"


class EmailDeliveryError(RuntimeError):
    """Raised when sending an email through the Resend-compatible API fails."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(_ISO_UTC_FMT)


def _parse_utc(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, _ISO_UTC_FMT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def hash_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()


def build_public_url(request: Request, path: str, query: dict[str, str] | None = None) -> str:
    ec = config.get_email_config()
    base = ec["public_base_url"] or str(request.base_url).rstrip("/")
    url = f"{base}{path}"
    if query:
        url = f"{url}?{urlencode(query)}"
    return url


def send_resend_email(*, to: str, subject: str, text_body: str, html_body: str) -> None:
    """Send an email via a Resend-compatible POST /emails endpoint."""
    ec = config.get_email_config()
    if not ec["enabled"]:
        raise EmailDeliveryError("이메일 기능이 비활성화되어 있습니다.")
    api_key = ec["api_key"]
    from_addr = ec["from_address"]
    base_url = ec["api_base_url"].rstrip("/")
    if not api_key or not from_addr or not base_url:
        raise EmailDeliveryError("이메일 발송 설정(api_key, from_address, api_base_url)이 완료되지 않았습니다.")

    endpoint = f"{base_url}/emails"
    payload = json.dumps(
        {
            "from": from_addr,
            "to": [to],
            "subject": subject,
            "text": text_body,
            "html": html_body,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "OJOJ/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = getattr(resp, "status", 200)
            if not (200 <= status < 300):
                raise EmailDeliveryError(f"이메일 서버가 오류를 반환했습니다 (HTTP {status}).")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read(512).decode("utf-8", "replace")
        except OSError:
            pass
        log.warning("resend API error status=%s body=%s", exc.code, body)
        raise EmailDeliveryError(f"이메일 발송에 실패했습니다 (HTTP {exc.code}).") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        log.warning("resend API network error: %s", exc)
        raise EmailDeliveryError("이메일 서버에 연결할 수 없습니다.") from exc


def create_email_token(
    conn: Session,
    *,
    user_id: int,
    email: str,
    purpose: str,
    ttl_minutes: int,
) -> str:
    """Create a one-time token and invalidate earlier unused tokens of the same user & purpose."""
    raw = secrets.token_urlsafe(32)
    token_hash = hash_token(raw)
    ts_utc = _utc_now()
    expires_at = _fmt_utc(ts_utc + timedelta(minutes=ttl_minutes))
    created_at = now()
    with transaction(conn):
        conn.execute(
            update(EmailToken)
            .where(
                EmailToken.user_id == user_id,
                EmailToken.purpose == purpose,
                EmailToken.used_at.is_(None),
            )
            .values(used_at=created_at)
        )
        conn.add(
            EmailToken(
                user_id=user_id,
                email=email.strip().lower(),
                purpose=purpose,
                token_hash=token_hash,
                expires_at=expires_at,
                used_at=None,
                created_at=created_at,
            )
        )
    return raw


def peek_email_token(conn: Session, raw_token: str, purpose: str) -> EmailToken | None:
    """Return an active (unused, unexpired) EmailToken without consuming it."""
    raw = (raw_token or "").strip()
    if not raw:
        return None
    row = conn.scalar(
        select(EmailToken).where(
            EmailToken.token_hash == hash_token(raw),
            EmailToken.purpose == purpose,
            EmailToken.used_at.is_(None),
        )
    )
    if row is None:
        return None
    exp = _parse_utc(row.expires_at)
    if exp is None or exp < _utc_now():
        return None
    return row


def consume_email_token(conn: Session, raw_token: str, purpose: str) -> EmailToken | None:
    """Atomically verify and mark an EmailToken as used."""
    raw = (raw_token or "").strip()
    if not raw:
        return None
    th = hash_token(raw)
    with transaction(conn):
        row = conn.scalar(
            select(EmailToken).where(
                EmailToken.token_hash == th,
                EmailToken.purpose == purpose,
                EmailToken.used_at.is_(None),
            )
        )
        if row is None:
            return None
        exp = _parse_utc(row.expires_at)
        if exp is None or exp < _utc_now():
            return None
        row.used_at = now()
        conn.flush()
        return row


def send_verification_email(request: Request, conn: Session, *, user_id: int, username: str, email: str) -> None:
    raw = create_email_token(
        conn,
        user_id=user_id,
        email=email,
        purpose="verify_email",
        ttl_minutes=VERIFY_TOKEN_TTL_MINUTES,
    )
    link = build_public_url(request, "/verify-email", {"token": raw})
    site_name = config.get_site_config()["name"]
    subject = f"[{site_name}] 이메일 인증을 완료해 주세요"
    text_body = (
        f"안녕하세요, {username}님.\n\n"
        f"아래 링크를 열어 이메일 인증을 완료해 주세요 ({VERIFY_TOKEN_TTL_MINUTES}분간 유효):\n"
        f"{link}\n\n"
        f"본인이 요청하지 않은 경우 이 메일을 무시하셔도 됩니다.\n"
    )
    esc_site = html.escape(site_name)
    esc_user = html.escape(username)
    esc_link = html.escape(link, quote=True)
    html_body = (
        f"<p>안녕하세요, <strong>{esc_user}</strong>님.</p>"
        f"<p>아래 버튼을 눌러 <strong>{esc_site}</strong> 이메일 인증을 완료해 주세요 "
        f"({VERIFY_TOKEN_TTL_MINUTES}분간 유효).</p>"
        f'<p><a href="{esc_link}" style="display:inline-block;padding:10px 16px;'
        f'background:#0d6efd;color:#fff;text-decoration:none;border-radius:6px;">이메일 인증하기</a></p>'
        f'<p style="color:#666;font-size:12px;">버튼이 동작하지 않으면 아래 주소를 브라우저에 붙여 넣어 주세요:<br>{esc_link}</p>'
        f'<p style="color:#666;font-size:12px;">본인이 요청하지 않은 경우 이 메일을 무시하셔도 됩니다.</p>'
    )
    send_resend_email(to=email.strip().lower(), subject=subject, text_body=text_body, html_body=html_body)


def send_password_reset_email(request: Request, conn: Session, *, user_id: int, username: str, email: str) -> None:
    raw = create_email_token(
        conn,
        user_id=user_id,
        email=email,
        purpose="reset_password",
        ttl_minutes=RESET_TOKEN_TTL_MINUTES,
    )
    link = build_public_url(request, "/reset-password", {"token": raw})
    site_name = config.get_site_config()["name"]
    subject = f"[{site_name}] 비밀번호 재설정 안내"
    text_body = (
        f"안녕하세요, {username}님.\n\n"
        f"비밀번호 재설정을 요청하셨습니다. 아래 링크를 열어 새 비밀번호를 설정해 주세요 "
        f"({RESET_TOKEN_TTL_MINUTES}분간 유효):\n"
        f"{link}\n\n"
        f"본인이 요청하지 않은 경우 이 메일을 무시하셔도 됩니다.\n"
    )
    esc_site = html.escape(site_name)
    esc_user = html.escape(username)
    esc_link = html.escape(link, quote=True)
    html_body = (
        f"<p>안녕하세요, <strong>{esc_user}</strong>님.</p>"
        f"<p><strong>{esc_site}</strong> 비밀번호 재설정을 요청하셨습니다. "
        f"아래 버튼을 눌러 새 비밀번호를 설정해 주세요 ({RESET_TOKEN_TTL_MINUTES}분간 유효).</p>"
        f'<p><a href="{esc_link}" style="display:inline-block;padding:10px 16px;'
        f'background:#0d6efd;color:#fff;text-decoration:none;border-radius:6px;">비밀번호 재설정하기</a></p>'
        f'<p style="color:#666;font-size:12px;">버튼이 동작하지 않으면 아래 주소를 브라우저에 붙여 넣어 주세요:<br>{esc_link}</p>'
        f'<p style="color:#666;font-size:12px;">본인이 요청하지 않은 경우 이 메일을 무시하셔도 됩니다.</p>'
    )
    send_resend_email(to=email.strip().lower(), subject=subject, text_body=text_body, html_body=html_body)


def create_admin_action_code(conn: Session, *, user_id: int, email: str) -> str:
    """Create a 6-digit one-time verification code for sensitive admin actions."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    token_hash = hash_token(f"admin:{user_id}:{code}")
    ts_utc = _utc_now()
    expires_at = _fmt_utc(ts_utc + timedelta(minutes=ADMIN_CODE_TTL_MINUTES))
    created_at = now()
    with transaction(conn):
        conn.execute(
            update(EmailToken)
            .where(
                EmailToken.user_id == user_id,
                EmailToken.purpose == "admin_action",
                EmailToken.used_at.is_(None),
            )
            .values(used_at=created_at)
        )
        conn.add(
            EmailToken(
                user_id=user_id,
                email=email.strip().lower(),
                purpose="admin_action",
                token_hash=token_hash,
                expires_at=expires_at,
                used_at=None,
                created_at=created_at,
            )
        )
    return code


def verify_admin_action_code(conn: Session, *, user_id: int, code: str) -> bool:
    """Atomically verify and consume a 6-digit admin action code."""
    cleaned = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(cleaned) != 6:
        return False
    th = hash_token(f"admin:{user_id}:{cleaned}")
    with transaction(conn):
        row = conn.scalar(
            select(EmailToken).where(
                EmailToken.user_id == user_id,
                EmailToken.purpose == "admin_action",
                EmailToken.token_hash == th,
                EmailToken.used_at.is_(None),
            )
        )
        if row is None:
            return False
        exp = _parse_utc(row.expires_at)
        if exp is None or exp < _utc_now():
            return False
        row.used_at = now()
        conn.flush()
        return True


def send_admin_verification_code(conn: Session, *, user_id: int, username: str, email: str) -> str:
    code = create_admin_action_code(conn, user_id=user_id, email=email)
    site_name = config.get_site_config()["name"]
    subject = f"[{site_name}] 관리자 작업 인증 코드: {code}"
    text_body = (
        f"안녕하세요, {username}님.\n\n"
        f"관리자 페이지에서 계정 삭제 또는 제한 작업을 진행하기 위한 인증 코드입니다 "
        f"({ADMIN_CODE_TTL_MINUTES}분간 유효):\n\n"
        f"    {code}\n\n"
        f"본인이 요청하지 않은 경우 즉시 관리자 비밀번호를 변경해 주세요.\n"
    )
    esc_site = html.escape(site_name)
    esc_user = html.escape(username)
    html_body = (
        f"<p>안녕하세요, <strong>{esc_user}</strong>님.</p>"
        f"<p><strong>{esc_site}</strong> 관리자 페이지에서 계정 삭제 또는 제한 작업을 진행하기 위한 "
        f"인증 코드입니다 ({ADMIN_CODE_TTL_MINUTES}분간 유효).</p>"
        f'<p style="font-size:24px;font-weight:bold;letter-spacing:4px;padding:12px 16px;'
        f'background:#f6f8fa;border-radius:6px;display:inline-block;">{code}</p>'
        f'<p style="color:#666;font-size:12px;">본인이 요청하지 않은 경우 즉시 관리자 비밀번호를 변경해 주세요.</p>'
    )
    send_resend_email(to=email.strip().lower(), subject=subject, text_body=text_body, html_body=html_body)
    return code

