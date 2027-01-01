"""Unlisted standalone client-side package studio (/ojpkg) — serve-only."""

from __future__ import annotations

from fastapi import APIRouter, Request

from .. import config
from ..templating import templates

router = APIRouter(prefix="/ojpkg")


@router.get("")
def ojpkg_page(request: Request):
    site = config.get_site_config()
    return templates.TemplateResponse(
        request,
        "ojpkg.html",
        {
            "site_name": site["name"],
            "languages": config.get_languages(),
        },
    )
