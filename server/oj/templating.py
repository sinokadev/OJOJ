"""Jinja2 environment and render helper."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

from . import config
from .security import current_user, get_csrf_token, pop_flashes

_STATIC_DIR = Path(__file__).parent / "static"


def _static_version() -> str:
    mtimes = [
        int(p.stat().st_mtime)
        for name in ("style.css", "app.js")
        if (p := _STATIC_DIR / name).is_file()
    ]
    return str(max(mtimes)) if mtimes else "1"


templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals.update(
    site_name=config.SITE_NAME,
    static_version=_static_version(),
    LANGUAGES=config.LANGUAGES,
    RESULTS=config.RESULTS,
    PROBLEM_CATEGORIES=config.PROBLEM_CATEGORIES,
    VALIDATOR_LANGS=config.VALIDATOR_LANGS,
)


def fmt_time_limit(ms: int) -> str:
    sec = ms / 1000
    return f"{sec:g} 초"


templates.env.filters["tl"] = fmt_time_limit


def get_user_problem_states(conn: sqlite3.Connection, user_id: int) -> dict[int, str]:
    """Return {problem_id: 'solved' | 'failed'} based on the user's judged submissions."""
    states: dict[int, str] = {}
    for r in conn.execute(
        "SELECT problem_id,"
        " MAX(result = 'AC') AS solved,"
        " MAX(result IN ('WA', 'TLE', 'MLE', 'OLE', 'RE', 'CE')) AS failed"
        " FROM submissions WHERE user_id = ? GROUP BY problem_id",
        (user_id,),
    ):
        if r["solved"]:
            states[r["problem_id"]] = "solved"
        elif r["failed"]:
            states[r["problem_id"]] = "failed"
    return states


def render(request: Request, conn: sqlite3.Connection, name: str, status_code: int = 200, **ctx):
    site = config.get_site_config()
    ctx["site"] = site
    ctx["site_name"] = site["name"]
    ctx["csrf_token"] = get_csrf_token(request)
    user = ctx.setdefault("user", current_user(request, conn))
    if "my_problems" not in ctx:
        ctx["my_problems"] = get_user_problem_states(conn, user["id"]) if user else {}
    ctx["flashes"] = pop_flashes(request)
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
