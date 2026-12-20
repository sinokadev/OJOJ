"""Problem statement asset storage: data/assets/{problem_id}/{filename}"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from . import config

SAFE_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
ASSET_MEDIA_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
}
MAX_ASSET_BYTES = 20 * 1024 * 1024  # 20 MB per statement image/asset


def sanitize_filename(name: str) -> str:
    """Return a safe flat filename suitable for storing under data/assets/{pid}/."""
    base = Path(name.replace("\\", "/")).name.strip()
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).lstrip(".")
    if not base or not SAFE_ASSET_NAME_RE.match(base):
        return ""
    if Path(base).suffix.lower() not in ASSET_MEDIA_TYPES:
        return ""
    return base


def media_type_for(filename: str) -> str | None:
    return ASSET_MEDIA_TYPES.get(Path(filename).suffix.lower())


def asset_path(problem_id: int, filename: str) -> Path | None:
    if problem_id < 0:
        return None
    if not SAFE_ASSET_NAME_RE.match(filename) or "/" in filename or "\\" in filename or ".." in filename:
        return None
    base = config.ASSETS_DIR.resolve()
    d = (base / str(int(problem_id))).resolve()
    if d.parent != base:
        return None
    target = (d / filename).resolve()
    if target.parent != d:
        return None
    return target


def save_asset(problem_id: int, filename: str, data: bytes) -> str:
    safe = sanitize_filename(filename)
    if not safe:
        raise ValueError(f"invalid asset filename: {filename}")
    if len(data) > MAX_ASSET_BYTES:
        raise ValueError(f"asset too large: {filename}")
    target = asset_path(problem_id, safe)
    if target is None:
        raise ValueError(f"invalid asset path: {filename}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return safe


def delete_problem_assets(problem_id: int) -> None:
    if problem_id < 0:
        return
    base = config.ASSETS_DIR.resolve()
    target = (base / str(int(problem_id))).resolve()
    if target.parent == base:
        shutil.rmtree(target, ignore_errors=True)
