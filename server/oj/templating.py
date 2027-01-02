"""Jinja2 environment and render helper."""

from __future__ import annotations

import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from . import config
from .models import Submission, User
from .security import current_user, get_csrf_token, pop_flashes, safe_next_url, user_needs_privacy_consent

_STATIC_DIR = Path(__file__).parent / "static"


def _static_version() -> str:
    mtimes = [
        int(p.stat().st_mtime)
        for name in ("style.css", "app.js")
        if (p := _STATIC_DIR / name).is_file()
    ]
    return str(max(mtimes)) if mtimes else "1"


def _read_git_head(git_dir: Path) -> str:
    head = git_dir / "HEAD"
    if not head.is_file():
        return ""
    text = head.read_text(encoding="utf-8", errors="ignore").strip()
    if not text:
        return ""
    if not text.startswith("ref:"):
        return text
    ref = text.split(":", 1)[1].strip()
    ref_path = git_dir / ref
    if ref_path.is_file():
        return ref_path.read_text(encoding="utf-8", errors="ignore").strip()
    packed = git_dir / "packed-refs"
    if packed.is_file():
        for line in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line and not line.startswith(("#", "^")):
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    return parts[0]
    return ""


def _git_commit() -> str:
    env_commit = os.environ.get("OJ_GIT_COMMIT", "").strip()
    if env_commit:
        return env_commit
    commit_file = Path(__file__).resolve().parents[1] / ".git_commit"
    if commit_file.is_file():
        text = commit_file.read_text(encoding="utf-8", errors="ignore").strip()
        if text:
            return text
    repo_root = Path(__file__).resolve().parents[2]
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        if out:
            return out
    except (OSError, subprocess.SubprocessError):
        pass
    return _read_git_head(repo_root / ".git")


_GIT_COMMIT_FULL = _git_commit()

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals.update(
    site_name=config.SITE_NAME,
    static_version=_static_version(),
    git_commit=_GIT_COMMIT_FULL[:7],
    git_commit_full=_GIT_COMMIT_FULL,
    LANGUAGES=config.LANGUAGES,
    RESULTS=config.RESULTS,
    PROBLEM_CATEGORIES=config.PROBLEM_CATEGORIES,
    VALIDATOR_LANGS=config.VALIDATOR_LANGS,
    WITHDRAWN_USER_LABEL=config.WITHDRAWN_USER_LABEL,
)


def fmt_time_limit(ms: int) -> str:
    sec = ms / 1000
    return f"{sec:g} 초"


templates.env.filters["tl"] = fmt_time_limit


def get_user_problem_states(db: Session, user_id: int) -> dict[int, str]:
    """Return {problem_id: 'solved' | 'failed'} based on the user's judged submissions."""
    states: dict[int, str] = {}
    stmt = (
        select(
            Submission.problem_id,
            func.max(case((Submission.result == "AC", 1), else_=0)).label("solved"),
            func.max(
                case((Submission.result.in_(("WA", "TLE", "MLE", "OLE", "RE", "CE")), 1), else_=0)
            ).label("failed"),
        )
        .where(Submission.user_id == user_id)
        .group_by(Submission.problem_id)
    )
    for pid, solved, failed in db.execute(stmt):
        if solved:
            states[pid] = "solved"
        elif failed:
            states[pid] = "failed"
    return states


def get_restricted_usernames(db: Session) -> set[str]:
    """Return lowercased usernames of users who currently have any active restriction."""
    from .db import now as db_now

    now_str = db_now()
    rows = db.scalars(
        select(User.username).where(
            User.is_deleted == 0,
            or_(
                User.login_banned == 1,
                User.submit_banned == 1,
                User.submit_ban_until > now_str,
            ),
        )
    )
    return {name.lower() for name in rows if name}


def render(request: Request, db: Session, name: str, status_code: int = 200, **ctx):
    site = config.get_site_config()
    ctx["site"] = site
    ctx["site_name"] = site["name"]
    ctx["csrf_token"] = get_csrf_token(request)
    user = ctx.setdefault("user", current_user(request, db))
    if "my_problems" not in ctx:
        ctx["my_problems"] = get_user_problem_states(db, user["id"]) if user else {}
    if "restricted_users" not in ctx:
        ctx["restricted_users"] = get_restricted_usernames(db)
    ctx["flashes"] = pop_flashes(request)
    server_dt = datetime.now(config.get_tz())
    ctx["server_now_ms"] = int(time.time() * 1000)
    ctx["server_now_display"] = server_dt.strftime("%Y-%m-%d %H:%M:%S")
    ctx["server_tz"] = site["timezone"]
    ctx.setdefault("privacy_version", config.PRIVACY_POLICY_VERSION)
    ctx.setdefault("privacy_consent_required", config.is_privacy_consent_required())
    ctx.setdefault("policy", site["policy"])
    path = request.url.path
    modal_exempt = path in ("/privacy", "/privacy/consent", "/terms", "/login", "/register", "/settings/setup")
    ctx.setdefault(
        "show_privacy_modal",
        bool(user and not modal_exempt and user_needs_privacy_consent(user)),
    )
    next_raw = path + (f"?{request.url.query}" if request.url.query else "")
    ctx.setdefault("privacy_next_url", safe_next_url(next_raw))
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
