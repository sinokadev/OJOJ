"""Lightweight in-memory sliding-window rate limiter."""

from __future__ import annotations

import ipaddress
import threading
import time
from collections import deque

from fastapi import HTTPException, Request

_lock = threading.Lock()
_hits: dict[tuple[str, str], deque[float]] = {}
_MAX_BUCKETS = 10_000


def _is_trusted_proxy(host: str | None) -> bool:
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private
    except ValueError:
        return False


def client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    if _is_trusted_proxy(peer):
        cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf_ip:
            return cf_ip
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            return xff.split(",")[0].strip()
    return peer


def check_rate_limit(bucket: str, key: str, limit: int, window_seconds: int) -> None:
    now = time.monotonic()
    cutoff = now - window_seconds
    bkey = (bucket, key)
    with _lock:
        if len(_hits) > _MAX_BUCKETS:
            # Prune expired entries to bound memory usage
            for k in [k for k, q in _hits.items() if not q or q[-1] <= cutoff]:
                del _hits[k]
        q = _hits.get(bkey)
        if q is None:
            q = deque()
            _hits[bkey] = q
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= limit:
            raise HTTPException(429, "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.")
        q.append(now)


def reset() -> None:
    """Clear all rate-limit buckets (for testing)."""
    with _lock:
        _hits.clear()
