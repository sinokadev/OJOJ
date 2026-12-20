"""Versioned, idempotent SQLite migrations and built-in seed data."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable

from . import testcases

log = logging.getLogger("oj.migrations")

SPECIAL_JUDGE_SAMPLE_TITLE = "아무 내용이나 출력하시오"

SPECIAL_JUDGE_SAMPLE_VALIDATOR = """#!/usr/bin/env python3
\"\"\"DOMjudge output_validator for '아무 내용이나 출력하시오'.

채점 기준 (Special Judge):
- 제출 프로그램의 표준 출력(stdin)에 공백 문자(스페이스, 탭, 개행 등)를 제외한
  문자가 1바이트 이상 포함되어 있으면 정답(AC, exit code 42) 처리합니다.
- 출력이 완전히 비어 있거나 공백 문자만 출력한 경우 오답(WA, exit code 43) 처리합니다.
\"\"\"

import os
import sys


def main() -> int:
    # DOMjudge output_validator 규약:
    # argv[1]: testcase input 파일 경로
    # argv[2]: testcase answer 파일 경로
    # argv[3]: feedback 디렉토리 경로 (judgemessage.txt 기록 가능)
    # stdin: 제출 프로그램의 표준 출력
    feedback_dir = sys.argv[3] if len(sys.argv) > 3 else ""
    actual = sys.stdin.buffer.read()

    if actual.strip():
        return 42  # DOMjudge AC

    if feedback_dir:
        try:
            with open(os.path.join(feedback_dir, "judgemessage.txt"), "w", encoding="utf-8") as f:
                f.write("출력이 비어 있습니다. 공백이 아닌 문자를 1글자 이상 출력해야 합니다.\\n")
        except OSError:
            pass
    return 43  # DOMjudge WA


if __name__ == "__main__":
    sys.exit(main())
"""

SPECIAL_JUDGE_SAMPLE_PROBLEM = {
    "title": SPECIAL_JUDGE_SAMPLE_TITLE,
    "source": "OJOJ 스페셜 저지 예제",
    "description": (
        "스페셜 저지(`output_validator`)가 정상 동작하는지 확인하기 위한 테스트용 문제입니다.\n\n"
        "아무 내용이나 출력하면 정답(**AC**)으로 채점됩니다."
    ),
    "input_spec": "입력은 주어지지 않는다.",
    "output_spec": (
        "아무 내용이나 자유롭게 출력한다.\n\n"
        "- 공백(스페이스, 탭, 개행)을 제외한 문자가 **1글자 이상** 포함되면 **맞았습니다!!(AC)** 처리됩니다.\n"
        "- 출력이 비어 있거나 공백만 출력하면 **틀렸습니다(WA)** 처리됩니다."
    ),
    "hint": (
        "Python 3 예시:\n\n```python\nprint(\"Hello, Special Judge!\")\n```\n\n"
        "C++17 예시:\n\n```cpp\n#include <iostream>\nint main() {\n    std::cout << \"anything\\n\";\n}\n```"
    ),
}

SCHEMA_MIGRATIONS_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
"""


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def _m001_user_profile_columns(conn: sqlite3.Connection) -> None:
    cols = _table_columns(conn, "users")
    if "email" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN email TEXT NOT NULL DEFAULT ''")
    if "bio" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN bio TEXT NOT NULL DEFAULT ''")


def _m002_problem_category_and_special_judge(conn: sqlite3.Connection) -> None:
    cols = _table_columns(conn, "problems")
    if "category" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN category TEXT NOT NULL DEFAULT 'OFFICIAL'")
    if "is_special_judge" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN is_special_judge INTEGER NOT NULL DEFAULT 0")
    if "validator_lang" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN validator_lang TEXT NOT NULL DEFAULT 'python3'")
    if "validator_code" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN validator_code TEXT NOT NULL DEFAULT ''")
    if "validator_filename" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN validator_filename TEXT NOT NULL DEFAULT ''")

    conn.execute(
        "UPDATE problems SET category = 'OFFICIAL' WHERE category IS NULL OR category NOT IN ('OFFICIAL', 'UNOFFICIAL')"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_problems_category ON problems(category)")


def _m003_seed_special_judge_sample(conn: sqlite3.Connection) -> None:
    from .db import next_problem_id, now

    existing = conn.execute(
        "SELECT id FROM problems WHERE title = ? AND is_special_judge = 1 LIMIT 1",
        (SPECIAL_JUDGE_SAMPLE_TITLE,),
    ).fetchone()
    if existing is not None:
        log.info("special judge sample problem already exists (id=%s), skipping seed", existing["id"])
        return

    pid = next_problem_id(conn)
    ts = now()
    p = SPECIAL_JUDGE_SAMPLE_PROBLEM
    conn.execute(
        "INSERT INTO problems (id, title, source, description, input_spec, output_spec, hint,"
        " time_limit_ms, memory_limit_mb, is_public, category, is_special_judge,"
        " validator_lang, validator_code, validator_filename, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 1000, 128, 1, 'UNOFFICIAL', 1, 'python3', ?, 'validator.py', ?, ?)",
        (
            pid,
            p["title"],
            p["source"],
            p["description"],
            p["input_spec"],
            p["output_spec"],
            p["hint"],
            SPECIAL_JUDGE_SAMPLE_VALIDATOR,
            ts,
            ts,
        ),
    )
    testcases.add_testcase(conn, pid, b"", b"Hello, OJOJ!\n", is_sample=True)
    log.info("seeded default special judge problem #%s (%s)", pid, p["title"])


def _m004_problem_validator_files(conn: sqlite3.Connection) -> None:
    cols = _table_columns(conn, "problems")
    if "validator_files_json" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN validator_files_json TEXT NOT NULL DEFAULT ''")


def _m005_problem_pass_limit(conn: sqlite3.Connection) -> None:
    cols = _table_columns(conn, "problems")
    if "pass_limit" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN pass_limit INTEGER NOT NULL DEFAULT 1")


def _m006_problem_interactive(conn: sqlite3.Connection) -> None:
    cols = _table_columns(conn, "problems")
    if "is_interactive" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN is_interactive INTEGER NOT NULL DEFAULT 0")


def _m007_problem_statement_pdf(conn: sqlite3.Connection) -> None:
    cols = _table_columns(conn, "problems")
    if "statement_pdf" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN statement_pdf TEXT NOT NULL DEFAULT ''")
    if "prefer_pdf" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN prefer_pdf INTEGER NOT NULL DEFAULT 0")


def _m008_problem_author(conn: sqlite3.Connection) -> None:
    cols = _table_columns(conn, "problems")
    if "author" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN author TEXT NOT NULL DEFAULT ''")


def _m009_problem_is_preparing(conn: sqlite3.Connection) -> None:
    cols = _table_columns(conn, "problems")
    if "is_preparing" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN is_preparing INTEGER NOT NULL DEFAULT 0")


MIGRATIONS: list[tuple[str, str, Callable[[sqlite3.Connection], None]]] = [
    ("001", "user_profile_columns", _m001_user_profile_columns),
    ("002", "problem_category_and_special_judge", _m002_problem_category_and_special_judge),
    ("003", "seed_special_judge_sample", _m003_seed_special_judge_sample),
    ("004", "problem_validator_files", _m004_problem_validator_files),
    ("005", "problem_pass_limit", _m005_problem_pass_limit),
    ("006", "problem_interactive", _m006_problem_interactive),
    ("007", "problem_statement_pdf", _m007_problem_statement_pdf),
    ("008", "problem_author", _m008_problem_author),
    ("009", "problem_is_preparing", _m009_problem_is_preparing),
]


def run_migrations(conn: sqlite3.Connection) -> list[str]:
    """Apply all pending migrations atomically. Returns applied version list."""
    from .db import now, transaction

    conn.executescript(SCHEMA_MIGRATIONS_SQL)
    applied = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
    newly_applied: list[str] = []

    for version, name, fn in MIGRATIONS:
        if version in applied:
            continue
        log.info("applying migration %s_%s ...", version, name)
        with transaction(conn):
            # Re-check inside exclusive transaction to stay safe under concurrent startups
            if conn.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (version,)).fetchone():
                continue
            fn(conn)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (version, name, now()),
            )
        newly_applied.append(f"{version}_{name}")
        log.info("applied migration %s_%s", version, name)

    if not newly_applied:
        log.info("database schema is up to date (%d migrations)", len(MIGRATIONS))
    return newly_applied
