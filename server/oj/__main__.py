"""CLI: ``uv run python -m oj [serve|create-admin]``."""

from __future__ import annotations

import argparse
import getpass
import sys


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="oj", description="OJOJ server")
    sub = parser.add_subparsers(dest="cmd")

    serve = sub.add_parser("serve", help="run the web server (default)")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--reload", action="store_true", help="auto reload on code changes (development)")

    ca = sub.add_parser("create-admin", help="create an admin user (or promote an existing one)")
    ca.add_argument("username")
    ca.add_argument("--password", help="password (prompted if omitted)")

    args = parser.parse_args(argv)
    cmd = args.cmd or "serve"

    from . import config

    if cmd == "serve":
        host = getattr(args, "host", "127.0.0.1")
        port = getattr(args, "port", 8000)
        api_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
        # Make sure restapi.secret points to the address this server listens on.
        config.ensure_restapi_secret(f"http://{api_host}:{port}/api/v4")
        import uvicorn

        uvicorn.run("oj.main:app", host=host, port=port, reload=getattr(args, "reload", False))
        return 0

    if cmd == "create-admin":
        from .db import connect, init_db, now
        from .security import hash_password

        init_db()
        password = args.password or getpass.getpass("password: ")
        if len(password) < 6:
            print("password must be at least 6 characters", file=sys.stderr)
            return 1
        conn = connect()
        try:
            row = conn.execute("SELECT id FROM users WHERE username = ?", (args.username,)).fetchone()
            if row:
                conn.execute("UPDATE users SET is_admin = 1, password_hash = ? WHERE id = ?",
                             (hash_password(password), row["id"]))
                print(f"updated '{args.username}' (admin)")
            else:
                conn.execute(
                    "INSERT INTO users (username, password_hash, is_admin, created_at) VALUES (?, ?, 1, ?)",
                    (args.username, hash_password(password), now()),
                )
                print(f"created admin '{args.username}'")
        finally:
            conn.close()
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
