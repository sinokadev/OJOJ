"""CLI: ``uv run python -m oj [serve|migrate|create-admin]``."""

from __future__ import annotations

import argparse
import getpass
import logging
import sys


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="oj", description="OJOJ server")
    sub = parser.add_subparsers(dest="cmd")

    serve = sub.add_parser("serve", help="run the web server (default)")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--reload", action="store_true", help="auto reload on code changes (development)")

    sub.add_parser("migrate", help="run database schema migrations and seed data")

    ca = sub.add_parser("create-admin", help="create an admin user (or promote an existing one)")
    ca.add_argument("username")
    ca.add_argument("--password", help="password (prompted if omitted)")

    args = parser.parse_args(argv)
    cmd = args.cmd or "serve"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    from . import config, db

    if cmd == "migrate":
        try:
            applied = db.init_db()
            config.ensure_config_file()
            if applied:
                print(f"[migrate] applied: {', '.join(applied)}", flush=True)
            else:
                print("[migrate] database is up to date", flush=True)
            return 0
        except Exception as e:
            logging.getLogger("oj.migrate").exception("database migration failed: %s", e)
            return 1

    if cmd == "serve":
        host = getattr(args, "host", "127.0.0.1")
        port = getattr(args, "port", 8000)
        api_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
        try:
            db.init_db()
        except Exception as e:
            logging.getLogger("oj.serve").exception("startup migration failed, aborting server start: %s", e)
            return 1
        # Make sure restapi.secret points to the address this server listens on.
        config.ensure_restapi_secret(f"http://{api_host}:{port}/api/v4")
        import uvicorn

        uvicorn.run(
            "oj.main:app",
            host=host,
            port=port,
            reload=getattr(args, "reload", False),
            timeout_keep_alive=65,
        )
        return 0

    if cmd == "create-admin":
        from sqlalchemy import select

        from .db import init_db, now, open_session, transaction
        from .models import User
        from .security import MAX_PASSWORD_LEN, MIN_PASSWORD_LEN, USERNAME_RE, hash_password

        init_db()
        username = args.username.strip()
        if not USERNAME_RE.match(username):
            print("username must be 3-20 alphanumeric/underscore characters", file=sys.stderr)
            return 1
        password = args.password or getpass.getpass("password: ")
        if len(password) < MIN_PASSWORD_LEN or len(password) > MAX_PASSWORD_LEN:
            print(f"password must be between {MIN_PASSWORD_LEN} and {MAX_PASSWORD_LEN} characters", file=sys.stderr)
            return 1
        session = open_session()
        try:
            with transaction(session):
                user = session.scalar(select(User).where(User.username == username))
                if user is not None:
                    user.is_admin = 1
                    user.password_hash = hash_password(password)
                    print(f"updated '{username}' (admin)")
                else:
                    session.add(
                        User(
                            username=username,
                            password_hash=hash_password(password),
                            is_admin=1,
                            created_at=now(),
                        )
                    )
                    print(f"created admin '{username}'")
        finally:
            session.close()
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
