"""Entry point: ``uv run python -m judgedaemon``."""

from __future__ import annotations

import argparse
import logging
import os
import pwd
import socket
import sys
from pathlib import Path

from .api import APIError, JudgeAPI, read_restapi_secret
from .daemon import DaemonConfig, JudgeDaemon
from .languages import build_languages
from .sandbox import Sandbox, SandboxError, build_runguard

JUDGE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = JUDGE_DIR.parent / "data"


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="judgedaemon", description="OJOJ judge daemon (DOMjudge judgehost compatible)")
    p.add_argument("--secret", default=os.environ.get("OJ_RESTAPI_SECRET"),
                   help="path to restapi.secret (default: ../data/restapi.secret)")
    p.add_argument("--api-url", default=os.environ.get("OJ_API_URL"),
                   help="override API base URL, e.g. http://127.0.0.1:8000/api/v4")
    p.add_argument("--user", default=os.environ.get("OJ_API_USER"), help="override API user")
    p.add_argument("--password", default=os.environ.get("OJ_API_PASSWORD"), help="override API password")
    p.add_argument("--hostname", default=os.environ.get("OJ_JUDGEHOST_NAME") or socket.gethostname(),
                   help="judgehost name (run several daemons with different names)")
    p.add_argument("--poll-interval", type=float, default=1.0, help="seconds between polls when idle")
    p.add_argument("--work-dir", default=None, help="scratch directory for judgings")
    p.add_argument("--cache-dir", default=str(JUDGE_DIR / ".cache"), help="runguard/testcase cache directory")
    p.add_argument("--python", default=os.environ.get("OJ_PYTHON"), help="python3 interpreter used for submissions")
    p.add_argument("--gxx", default=os.environ.get("OJ_GXX"), help="g++ used for C++17 submissions")
    p.add_argument("--run-user", default=None,
                   help="run submissions as this unprivileged user (judge must run as root)")
    p.add_argument("--keep-workdirs", action="store_true", help="do not delete judging directories (debug)")
    p.add_argument("--once", action="store_true", help="judge at most one submission and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    log = logging.getLogger("judgedaemon")

    url, user, password = args.api_url, args.user, args.password
    secret = Path(args.secret) if args.secret else DEFAULT_DATA_DIR / "restapi.secret"
    if not (url and user and password):
        if not secret.exists():
            log.error("%s not found. Start the server once (it creates the file) or pass --api-url/--user/--password.", secret)
            return 1
        s_url, s_user, s_pass = read_restapi_secret(secret)
        url, user, password = url or s_url, user or s_user, password or s_pass

    cache_dir = Path(args.cache_dir).resolve()
    try:
        runguard = build_runguard(cache_dir)
    except SandboxError as e:
        log.error("%s", e)
        return 1

    run_uid = run_gid = None
    if args.run_user:
        if os.geteuid() != 0:
            log.error("--run-user requires running the judge as root")
            return 1
        pw = pwd.getpwnam(args.run_user)
        run_uid, run_gid = pw.pw_uid, pw.pw_gid
    elif os.geteuid() == 0:
        log.warning("running as root without --run-user: submissions run as root!")

    work_dir = Path(args.work_dir).resolve() if args.work_dir else cache_dir / "work"
    config = DaemonConfig(
        hostname=args.hostname,
        poll_interval=args.poll_interval,
        work_dir=work_dir,
        cache_dir=cache_dir,
        keep_workdirs=args.keep_workdirs,
    )
    api = JudgeAPI(url, user, password)
    try:
        ver = api.version()
        log.info("connected to %s (api %s)", url, ver)
    except APIError as e:
        log.warning("server not reachable yet: %s", e)

    daemon = JudgeDaemon(api, Sandbox(runguard, run_uid, run_gid), config, build_languages(args.python, args.gxx))
    try:
        daemon.run_forever(once=args.once)
    except KeyboardInterrupt:
        log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
