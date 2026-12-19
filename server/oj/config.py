"""Paths, constants and secrets."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = SERVER_DIR.parent
DATA_DIR = Path(os.environ.get("OJ_DATA_DIR", REPO_DIR / "data")).resolve()
DB_PATH = DATA_DIR / "oj.sqlite3"
TESTCASE_DIR = DATA_DIR / "testcases"
SECRET_KEY_FILE = DATA_DIR / "secret_key"
RESTAPI_SECRET_FILE = DATA_DIR / "restapi.secret"

SITE_NAME = os.environ.get("OJ_SITE_NAME", "OJOJ")
FIRST_PROBLEM_ID = 1000
MAX_SOURCE_BYTES = 64 * 1024
DEFAULT_OUTPUT_LIMIT_KB = 64 * 1024  # 64 MB
ARCHIVE_CID = 1  # pseudo contest id used in the DOMjudge compatible API

# langid -> settings. maxruntime = time_limit * time_factor + time_extra
LANGUAGES: dict[str, dict] = {
    "cpp17": {
        "name": "C++17",
        "extensions": ["cpp", "cc", "cxx"],
        "filename": "main.cpp",
        "time_factor": 1.0,
        "time_extra": 0.0,
        "hljs": "cpp",
        "template": "#include <bits/stdc++.h>\nusing namespace std;\n\nint main() {\n    \n    return 0;\n}\n",
    },
    "python3": {
        "name": "Python 3",
        "extensions": ["py"],
        "filename": "main.py",
        "time_factor": 3.0,
        "time_extra": 2.0,
        "hljs": "python",
        "template": "",
    },
}

# Submission result codes
RESULTS: dict[str, dict] = {
    "PD": {"label": "기다리는 중", "cls": "pending"},
    "JG": {"label": "채점 중", "cls": "pending"},
    "AC": {"label": "맞았습니다!!", "cls": "ac"},
    "WA": {"label": "틀렸습니다", "cls": "wa"},
    "TLE": {"label": "시간 초과", "cls": "tle"},
    "MLE": {"label": "메모리 초과", "cls": "mle"},
    "OLE": {"label": "출력 초과", "cls": "ole"},
    "RE": {"label": "런타임 에러", "cls": "re"},
    "CE": {"label": "컴파일 에러", "cls": "ce"},
    "IE": {"label": "채점 오류", "cls": "ie"},
}
FINAL_RESULTS = ("AC", "WA", "TLE", "MLE", "OLE", "RE", "CE")

# DOMjudge runresult -> our result code
RUNRESULT_MAP = {
    "correct": "AC",
    "wrong-answer": "WA",
    "no-output": "WA",
    "presentation-error": "WA",
    "timelimit": "TLE",
    "memory-limit": "MLE",
    "output-limit": "OLE",
    "run-error": "RE",
    "compiler-error": "CE",
}


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    TESTCASE_DIR.mkdir(parents=True, exist_ok=True)


def _write_private(path: Path, content: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(content)


def get_secret_key() -> str:
    env = os.environ.get("OJ_SECRET_KEY")
    if env:
        return env
    ensure_data_dir()
    if not SECRET_KEY_FILE.exists():
        _write_private(SECRET_KEY_FILE, secrets.token_hex(32) + "\n")
    return SECRET_KEY_FILE.read_text().strip()


def ensure_restapi_secret(api_url: str | None = None) -> tuple[str, str]:
    """Return (user, password) for the judgehost API, creating data/restapi.secret if needed.

    The file uses DOMjudge's format: ``<id>\\t<api url>\\t<user>\\t<password>``.
    """
    ensure_data_dir()
    if not RESTAPI_SECRET_FILE.exists():
        url = api_url or os.environ.get("OJ_API_URL", "http://127.0.0.1:8000/api/v4")
        password = secrets.token_urlsafe(24)
        _write_private(
            RESTAPI_SECRET_FILE,
            "# Format: <ID> <API url> <user> <password>  (DOMjudge compatible)\n"
            f"default\t{url}\tjudgehost\t{password}\n",
        )
    for line in RESTAPI_SECRET_FILE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 4:
            return parts[2], parts[3]
    raise RuntimeError(f"invalid {RESTAPI_SECRET_FILE}")
