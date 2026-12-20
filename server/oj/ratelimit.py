"""Lightweight in-memory sliding-window rate limiter."""

from __future__ import annotations

import ipaddress
import threading
import time
from collections import OrderedDict, deque

from fastapi import HTTPException, Request

from . import config

_lock = threading.Lock()
_hits: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()
_MAX_BUCKETS = 10_000


def _parse_ip(raw: str) -> str | None:
    s = raw.strip()
    if not s:
        return None
    try:
        return str(ipaddress.ip_address(s))
    except ValueError:
        return None


def client_ip(request: Request) -> str:
    """Determine client IP safely without trusting spoofable leftmost proxy headers."""
    peer = request.client.host if request.client else "unknown"
    if not config.is_trusted_proxy_ip(peer):
        return peer

    if config.trust_cf_header():
        cf_ip = _parse_ip(request.headers.get("cf-connecting-ip") or "")
        if cf_ip:
            return cf_ip

    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        # Walk from right to left so client-injected leftmost entries cannot spoof the IP;
        # return the rightmost valid IP that is not itself a trusted proxy.
        hops = [part.strip() for part in xff.split(",") if part.strip()]
        for hop in reversed(hops):
            parsed = _parse_ip(hop)
            if parsed is None:
                continue
            if not config.is_trusted_proxy_ip(parsed):
                return parsed
        # All hops were trusted proxies; fall back to the rightmost valid IP or peer.
        for hop in reversed(hops):
            parsed = _parse_ip(hop)
            if parsed is not None:
                return parsed

    x_real = _parse_ip(request.headers.get("x-real-ip") or "")
    if x_real and not config.is_trusted_proxy_ip(x_real):
        return x_real
    return peer


def check_rate_limit(bucket: str, key: str, limit: int, window_seconds: int) -> None:
    now = time.monotonic()
    cutoff = now - window_seconds
    bkey = (bucket, key)
    with _lock:
        q = _hits.get(bkey)
        if q is None:
            while len(_hits) >= _MAX_BUCKETS:
                _hits.popitem(last=False)
            q = deque()
            _hits[bkey] = q
        else:
            _hits.move_to_end(bkey)
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= limit:
            raise HTTPException(429, "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.")
        q.append(now)


def reset() -> None:
    """Clear all rate-limit buckets (for testing)."""
    with _lock:
        _hits.clear()
