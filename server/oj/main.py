"""FastAPI application."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import HTTPException
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import config, db
from .routes import admin, judgehost_api, web
from .security import AdminRequired, LoginRequired
from .templating import templates


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    config.ensure_config_file()
    config.ensure_restapi_secret()
    yield


def create_app() -> FastAPI:
    app = FastAPI(title=config.SITE_NAME, lifespan=lifespan, docs_url="/api/docs", redoc_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=config.get_secret_key(),
        session_cookie="ojoj_session",
        max_age=60 * 60 * 24 * 30,
        same_site="lax",
    )
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
    app.include_router(judgehost_api.router, prefix="/api/v4", tags=["judgehost"])
    app.include_router(judgehost_api.router, prefix="/api", tags=["judgehost"], include_in_schema=False)
    app.include_router(web.router)
    app.include_router(admin.router)

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, exc: LoginRequired):
        return RedirectResponse(f"/login?next={exc.next_url}", status_code=303)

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
    conn = db.connect()
    try:
        from .security import current_user

        user = current_user(request, conn)
    finally:
        conn.close()
    site = config.get_site_config()
    return templates.TemplateResponse(
        request,
        "error.html",
        {"status": status, "message": message, "user": user, "flashes": [], "site": site, "site_name": site["name"]},
        status_code=status,
    )


app = create_app()
