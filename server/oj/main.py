"""FastAPI application."""

from __future__ import annotations

import ipaddress
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.exceptions import HTTPException
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import config, db
from .routes import admin, board, judgehost_api, ojpkg, sources, web
from .security import (
    AdminRequired,
    LoginRequired,
    current_user,
    get_csrf_token,
    safe_next_url,
    user_needs_account_setup,
    user_needs_privacy_consent,
)
from .templating import templates


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    config.ensure_config_file()
    config.ensure_restapi_secret()
    yield


_PROXY_HEADERS = (
    "cf-connecting-ip",
    "x-forwarded-for",
    "x-real-ip",
    "forwarded",
    "true-client-ip",
)

_DEFAULT_CSP = (
    "default-src 'self'; "
    "script-src 'self' https://cdn.jsdelivr.net blob:; "
    "worker-src 'self' blob:; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "font-src 'self' https://cdn.jsdelivr.net data:; "
    "img-src 'self' https://www.gravatar.com https: data: blob:; "
    "connect-src 'self' https://cdn.jsdelivr.net; "
    "frame-src 'self' https://www.youtube.com https://www.youtube-nocookie.com; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


_SETUP_EXEMPT_PREFIXES = (
    "/static/",
    "/api/",
    "/login",
    "/logout",
    "/register",
    "/privacy",
    "/privacy/consent",
    "/terms",
    "/settings/setup",
    "/settings/password",
    "/verify-email",
    "/forgot-password",
    "/reset-password",
)

_PRIVACY_EXEMPT_PREFIXES = (
    "/static/",
    "/api/",
    "/login",
    "/logout",
    "/register",
    "/privacy",
    "/privacy/consent",
    "/terms",
    "/verify-email",
    "/forgot-password",
    "/reset-password",
)


def _is_setup_exempt(path: str) -> bool:
    if path == "/api" or path == "/favicon.ico":
        return True
    return any(path == p or path.startswith(p) for p in _SETUP_EXEMPT_PREFIXES)


def _is_privacy_exempt(path: str) -> bool:
    if path == "/api" or path == "/favicon.ico":
        return True
    return any(path == p or path.startswith(p) for p in _PRIVACY_EXEMPT_PREFIXES)


def _is_internal_client(request: Request) -> bool:
    """Allow direct calls from loopback/RFC1918 private networks only (block proxied external traffic)."""
    if any(request.headers.get(h) for h in _PROXY_HEADERS):
        return False
    host = request.client.host if request.client else ""
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private
    except ValueError:
        return host == "testclient"


def _build_csp() -> str:
    umami_origin = config.get_umami_config().get("origin", "")
    if not umami_origin:
        return _DEFAULT_CSP
    return (
        _DEFAULT_CSP
        .replace(
            "script-src 'self' https://cdn.jsdelivr.net blob:;",
            f"script-src 'self' https://cdn.jsdelivr.net {umami_origin} blob:;",
        )
        .replace(
            "connect-src 'self' https://cdn.jsdelivr.net;",
            f"connect-src 'self' https://cdn.jsdelivr.net {umami_origin};",
        )
    )


def create_app() -> FastAPI:
    docs_enabled = config.enable_docs()
    https_mode = config.https_only()

    app = FastAPI(
        title=config.SITE_NAME,
        lifespan=lifespan,
        docs_url="/api/docs" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
        redoc_url=None,
    )

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        path = request.url.path
        # Block external/proxied access to internal judgehost REST API (/api, /api/v4)
        is_api = path == "/api" or (path.startswith("/api/") and not (docs_enabled and path == "/api/docs"))
        if is_api and config.internal_api_only() and not _is_internal_client(request):
            return JSONResponse({"code": 403, "message": "Forbidden"}, status_code=403)

        if (
            (config.is_account_setup_required() or config.is_privacy_consent_required())
            and "session" in request.scope
            and request.session.get("uid")
        ):
            need_setup_check = (
                request.method == "GET"
                and config.is_account_setup_required()
                and not _is_setup_exempt(path)
            )
            # For privacy consent: GET pages render the full-screen blocking modal overlay directly,
            # while non-GET state-changing requests are blocked server-side until consent is given.
            need_privacy_block = (
                request.method not in ("GET", "HEAD", "OPTIONS")
                and config.is_privacy_consent_required()
                and not _is_privacy_exempt(path)
            )
            if need_setup_check or need_privacy_block:
                session = db.open_session()
                try:
                    user = current_user(request, session)
                finally:
                    session.close()
                if need_setup_check and user_needs_account_setup(user):
                    return RedirectResponse("/settings/setup", status_code=303)
                if need_privacy_block and user_needs_privacy_consent(user):
                    return JSONResponse(
                        {"code": 403, "message": "개인정보 처리방침에 동의한 후 이용할 수 있습니다."},
                        status_code=403,
                    )

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault("Content-Security-Policy", _build_csp())
        if https_mode:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    app.add_middleware(
        SessionMiddleware,
        secret_key=config.get_secret_key(),
        session_cookie="ojoj_session",
        max_age=60 * 60 * 24 * 30,
        same_site="lax",
        https_only=https_mode,
    )

    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
    app.include_router(judgehost_api.router, prefix="/api/v4", tags=["judgehost"])
    app.include_router(judgehost_api.router, prefix="/api", tags=["judgehost"], include_in_schema=False)
    app.include_router(web.router)
    app.include_router(sources.router)
    app.include_router(board.router)
    app.include_router(admin.router)
    app.include_router(ojpkg.router)

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, exc: LoginRequired):
        safe_next = quote(safe_next_url(exc.next_url), safe="")
        return RedirectResponse(f"/login?next={safe_next}", status_code=303)

    @app.exception_handler(AdminRequired)
    async def admin_required(request: Request, exc: AdminRequired):
        return _error_page(request, 403, "관리자만 접근할 수 있습니다.")

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if request.url.path.startswith("/api"):
            return JSONResponse({"code": exc.status_code, "message": exc.detail},
                                status_code=exc.status_code, headers=getattr(exc, "headers", None))
        return _error_page(request, exc.status_code, str(exc.detail))

    return app


def _error_page(request: Request, status: int, message: str):
    session = db.open_session()
    try:
        from .security import current_user

        user = current_user(request, session)
    finally:
        session.close()
    site = config.get_site_config()
    csrf_token = get_csrf_token(request) if "session" in request.scope else ""
    return templates.TemplateResponse(
        request,
        "error.html",
        {
            "status": status,
            "message": message,
            "user": user,
            "flashes": [],
            "site": site,
            "site_name": site["name"],
            "policy": site["policy"],
            "csrf_token": csrf_token,
        },
        status_code=status,
    )


app = create_app()
