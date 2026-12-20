"""SQLite access, schema and seed data."""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime

from . import config

log = logging.getLogger("oj.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    is_admin      INTEGER NOT NULL DEFAULT 0,
    email         TEXT NOT NULL DEFAULT '',
    bio           TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS problems (
    id                 INTEGER PRIMARY KEY,
    title              TEXT NOT NULL,
    source             TEXT NOT NULL DEFAULT '',
    author             TEXT NOT NULL DEFAULT '',
    description        TEXT NOT NULL DEFAULT '',
    input_spec         TEXT NOT NULL DEFAULT '',
    output_spec        TEXT NOT NULL DEFAULT '',
    hint               TEXT NOT NULL DEFAULT '',
    time_limit_ms      INTEGER NOT NULL DEFAULT 1000,
    memory_limit_mb    INTEGER NOT NULL DEFAULT 256,
    is_public          INTEGER NOT NULL DEFAULT 1,
    is_preparing       INTEGER NOT NULL DEFAULT 0,
    category           TEXT NOT NULL DEFAULT 'OFFICIAL',
    is_special_judge   INTEGER NOT NULL DEFAULT 0,
    is_interactive     INTEGER NOT NULL DEFAULT 0,
    pass_limit         INTEGER NOT NULL DEFAULT 1,
    validator_lang       TEXT NOT NULL DEFAULT 'python3',
    validator_code       TEXT NOT NULL DEFAULT '',
    validator_filename   TEXT NOT NULL DEFAULT '',
    validator_files_json TEXT NOT NULL DEFAULT '',
    statement_pdf        TEXT NOT NULL DEFAULT '',
    prefer_pdf           INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS testcases (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    problem_id  INTEGER NOT NULL REFERENCES problems(id) ON DELETE CASCADE,
    rank        INTEGER NOT NULL,
    is_sample   INTEGER NOT NULL DEFAULT 0,
    md5_input   TEXT NOT NULL,
    md5_output  TEXT NOT NULL,
    input_size  INTEGER NOT NULL DEFAULT 0,
    output_size INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_testcases_problem ON testcases(problem_id, rank);

CREATE TABLE IF NOT EXISTS submissions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    problem_id   INTEGER NOT NULL REFERENCES problems(id) ON DELETE CASCADE,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    language     TEXT NOT NULL,
    source       TEXT NOT NULL,
    code_length  INTEGER NOT NULL,
    result       TEXT NOT NULL DEFAULT 'PD',
    time_ms      INTEGER,
    memory_kb    INTEGER,
    submitted_at TEXT NOT NULL,
    judged_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_submissions_problem ON submissions(problem_id);
CREATE INDEX IF NOT EXISTS idx_submissions_user ON submissions(user_id);
CREATE INDEX IF NOT EXISTS idx_submissions_result ON submissions(result);

CREATE TABLE IF NOT EXISTS judgings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    submission_id   INTEGER NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
    judgehost       TEXT NOT NULL,
    started_at      TEXT NOT NULL,
    ended_at        TEXT,
    result          TEXT,
    compile_success INTEGER,
    output_compile  TEXT,
    valid           INTEGER NOT NULL DEFAULT 1,
    error           TEXT
);
CREATE INDEX IF NOT EXISTS idx_judgings_submission ON judgings(submission_id);

CREATE TABLE IF NOT EXISTS judging_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    judging_id    INTEGER NOT NULL REFERENCES judgings(id) ON DELETE CASCADE,
    testcase_id   INTEGER NOT NULL,
    runresult     TEXT NOT NULL,
    runtime       REAL,
    memory_kb     INTEGER,
    output_error  TEXT,
    output_system TEXT,
    output_diff   TEXT,
    created_at    TEXT NOT NULL,
    UNIQUE (judging_id, testcase_id)
);

CREATE TABLE IF NOT EXISTS judgehosts (
    hostname TEXT PRIMARY KEY,
    active   INTEGER NOT NULL DEFAULT 1,
    polltime TEXT
);

CREATE TABLE IF NOT EXISTS judgetasks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    judging_id  INTEGER NOT NULL REFERENCES judgings(id) ON DELETE CASCADE,
    testcase_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_judgetasks_judging ON judgetasks(judging_id);
"""


def now() -> str:
    return datetime.now(config.get_tz()).strftime("%Y-%m-%d %H:%M:%S")


def today() -> date:
    return datetime.now(config.get_tz()).date()


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def get_db():
    """FastAPI dependency."""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def next_problem_id(conn: sqlite3.Connection) -> int:
    """Return the smallest unused problem ID >= config.FIRST_PROBLEM_ID."""
    candidate = config.FIRST_PROBLEM_ID
    cur = conn.execute("SELECT id FROM problems WHERE id >= ? ORDER BY id", (candidate,))
    for row in cur:
        pid = row[0]
        if pid == candidate:
            candidate += 1
        elif pid > candidate:
            break
    return candidate


SAMPLE_PROBLEM = {
    "title": "A+B",
    "source": "OJOJ 기본 예제",
    "description": "두 정수 $A$와 $B$를 입력받은 다음, $A+B$를 출력하는 프로그램을 작성하시오.",
    "input_spec": "첫째 줄에 $A$와 $B$가 주어진다. $(0 < A, B < 10)$",
    "output_spec": "첫째 줄에 $A+B$를 출력한다.",
    "hint": (
        "C++17 예시:\n\n```cpp\n#include <iostream>\nint main() {\n    int a, b;\n"
        "    std::cin >> a >> b;\n    std::cout << a + b << '\\n';\n}\n```\n\n"
        "Python 3 예시:\n\n```python\na, b = map(int, input().split())\nprint(a + b)\n```"
    ),
}
SAMPLE_TESTS = [
    ("1 2\n", "3\n", True),
    ("3 4\n", "7\n", False),
    ("9 9\n", "18\n", False),
    ("1 1\n", "2\n", False),
    ("5 8\n", "13\n", False),
]


def init_db(retries: int = 10, base_delay: float = 0.5) -> list[str]:
    """Initialize SQLite schema, seed initial data, and run all pending migrations.

    Retries transient SQLite readiness/lock errors, and raises clearly on failure.
    """
    from . import migrations, testcases  # local imports to avoid cycles

    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        conn: sqlite3.Connection | None = None
        try:
            config.ensure_data_dir()
            conn = connect()
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            if conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0] == 0:
                ts = now()
                with transaction(conn):
                    if conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0] == 0:
                        p = SAMPLE_PROBLEM
                        conn.execute(
                            "INSERT INTO problems (id, title, source, description, input_spec, output_spec, hint,"
                            " time_limit_ms, memory_limit_mb, is_public, created_at, updated_at)"
                            " VALUES (?, ?, ?, ?, ?, ?, ?, 1000, 128, 1, ?, ?)",
                            (config.FIRST_PROBLEM_ID, p["title"], p["source"], p["description"], p["input_spec"],
                             p["output_spec"], p["hint"], ts, ts),
                        )
                        for inp, out, sample in SAMPLE_TESTS:
                            testcases.add_testcase(conn, config.FIRST_PROBLEM_ID, inp.encode(), out.encode(), sample)
            return migrations.run_migrations(conn)
        except sqlite3.OperationalError as e:
            last_err = e
            if attempt >= retries:
                break
            delay = min(base_delay * attempt, 3.0)
            log.warning("database not ready (attempt %d/%d): %s — retrying in %.1fs", attempt, retries, e, delay)
            time.sleep(delay)
        finally:
            if conn is not None:
                conn.close()

    log.error("database initialization/migration failed after %d attempts: %s", retries, last_err)
    assert last_err is not None
    raise last_err
