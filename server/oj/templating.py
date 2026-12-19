"""Jinja2 environment and render helper."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

from . import config
from .security import current_user, get_csrf_token, pop_flashes

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals.update(
    site_name=config.SITE_NAME,
    LANGUAGES=config.LANGUAGES,
    RESULTS=config.RESULTS,
)


def fmt_time_limit(ms: int) -> str:
    sec = ms / 1000
    return f"{sec:g} 초"


templates.env.filters["tl"] = fmt_time_limit


def render(request: Request, conn: sqlite3.Connection, name: str, status_code: int = 200, **ctx):
    site = config.get_site_config()
    ctx["site"] = site
    ctx["site_name"] = site["name"]
    ctx["csrf_token"] = get_csrf_token(request)
    ctx.setdefault("user", current_user(request, conn))
    ctx["flashes"] = pop_flashes(request)
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
