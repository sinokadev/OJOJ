"""Problem statement asset storage: data/assets/{problem_id}/{filename}"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from . import config

SAFE_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
IMAGE_MEDIA_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}
ASSET_MEDIA_TYPES: dict[str, str] = {
    **IMAGE_MEDIA_TYPES,
    ".pdf": "application/pdf",
}
IMAGE_ASSET_EXTENSIONS = frozenset(IMAGE_MEDIA_TYPES.keys())
MAX_ASSET_BYTES = 20 * 1024 * 1024  # 20 MB per statement image/asset
MAX_STATEMENT_IMAGES = 50


def is_image_filename(filename: str) -> bool:
    return Path(filename).suffix.lower() in IMAGE_ASSET_EXTENSIONS


def sanitize_filename(name: str) -> str:
    """Return a safe flat filename suitable for storing under data/assets/{pid}/."""
    base = Path(name.replace("\\", "/")).name.strip()
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).lstrip(".")
    if not base or not SAFE_ASSET_NAME_RE.match(base):
        return ""
    if Path(base).suffix.lower() not in ASSET_MEDIA_TYPES:
        return ""
    return base


def sanitize_image_filename(name: str, fallback_stem: str = "image") -> str:
    """Return a safe flat image filename, falling back for non-ASCII/special names."""
    base = Path(name.replace("\\", "/")).name.strip()
    ext = Path(base).suffix.lower()
    if ext not in IMAGE_ASSET_EXTENSIONS:
        return ""
    raw_stem = Path(base).stem
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_stem).strip("._-")
    if not stem or not stem[0].isalnum():
        stem = fallback_stem
    max_stem = 128 - len(ext)
    stem = stem[:max_stem] or fallback_stem[:max_stem]
    cand = f"{stem}{ext}"
    if not SAFE_ASSET_NAME_RE.match(cand):
        cand = f"{fallback_stem}{ext}"
    return cand if SAFE_ASSET_NAME_RE.match(cand) else ""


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


def save_unique_image(problem_id: int, filename: str, data: bytes, fallback_stem: str = "image") -> str:
    """Save an image under data/assets/{problem_id}/ without overwriting existing files."""
    if not data:
        raise ValueError(f"empty image: {filename}")
    if len(data) > MAX_ASSET_BYTES:
        raise ValueError(f"asset too large: {filename}")
    safe = sanitize_image_filename(filename, fallback_stem=fallback_stem)
    if not safe:
        raise ValueError(f"invalid image filename: {filename}")
    stem = Path(safe).stem
    ext = Path(safe).suffix.lower()
    cand = safe
    idx = 1
    while True:
        target = asset_path(problem_id, cand)
        if target is None:
            raise ValueError(f"invalid asset path: {filename}")
        if not target.exists():
            break
        suffix = f"_{idx}"
        max_stem = 128 - len(ext) - len(suffix)
        cand = f"{stem[:max_stem]}{suffix}{ext}"
        idx += 1
    return save_asset(problem_id, cand, data)


def list_problem_images(problem_id: int, exclude: set[str] | None = None) -> list[dict]:
    """List stored image assets for a problem."""
    if problem_id < 0:
        return []
    base = config.ASSETS_DIR.resolve()
    d = (base / str(int(problem_id))).resolve()
    if d.parent != base or not d.is_dir():
        return []
    excluded = exclude or set()
    items: list[dict] = []
    for entry in sorted(d.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file():
            continue
        name = entry.name
        if name in excluded or not SAFE_ASSET_NAME_RE.match(name) or not is_image_filename(name):
            continue
        items.append(
            {
                "name": name,
                "size": entry.stat().st_size,
                "url": f"/problems/{int(problem_id)}/assets/{name}",
            }
        )
    return items


def delete_asset(problem_id: int, filename: str) -> bool:
    target = asset_path(problem_id, filename)
    if target is None or not target.is_file():
        return False
    target.unlink(missing_ok=True)
    return True


def delete_problem_assets(problem_id: int) -> None:
    if problem_id < 0:
        return
    base = config.ASSETS_DIR.resolve()
    target = (base / str(int(problem_id))).resolve()
    if target.parent == base:
        shutil.rmtree(target, ignore_errors=True)
