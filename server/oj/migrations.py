"""Versioned, idempotent SQLite migrations and built-in seed data (SQLAlchemy 2.0)."""

from __future__ import annotations

import logging
from collections.abc import Callable

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from . import testcases
from .models import Base, Problem, SchemaMigration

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


def _table_columns(session: Session, table: str) -> set[str]:
    rows = session.execute(text(f"PRAGMA table_info({table})")).mappings().all()
    return {str(r["name"]) for r in rows}


def _m001_user_profile_columns(session: Session) -> None:
    cols = _table_columns(session, "users")
    if "email" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN email TEXT NOT NULL DEFAULT ''"))
    if "bio" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN bio TEXT NOT NULL DEFAULT ''"))


def _m002_problem_category_and_special_judge(session: Session) -> None:
    cols = _table_columns(session, "problems")
    if "category" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN category TEXT NOT NULL DEFAULT 'OFFICIAL'"))
    if "is_special_judge" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN is_special_judge INTEGER NOT NULL DEFAULT 0"))
    if "validator_lang" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN validator_lang TEXT NOT NULL DEFAULT 'python3'"))
    if "validator_code" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN validator_code TEXT NOT NULL DEFAULT ''"))
    if "validator_filename" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN validator_filename TEXT NOT NULL DEFAULT ''"))

    session.execute(
        update(Problem)
        .where((Problem.category.is_(None)) | (~Problem.category.in_(("OFFICIAL", "UNOFFICIAL"))))
        .values(category="OFFICIAL")
    )
    session.execute(text("CREATE INDEX IF NOT EXISTS idx_problems_category ON problems(category)"))


def _m003_seed_special_judge_sample(session: Session) -> None:
    from .db import next_problem_id, now

    existing_id = session.scalar(
        select(Problem.id)
        .where(Problem.title == SPECIAL_JUDGE_SAMPLE_TITLE, Problem.is_special_judge == 1)
        .limit(1)
    )
    if existing_id is not None:
        log.info("special judge sample problem already exists (id=%s), skipping seed", existing_id)
        return

    pid = next_problem_id(session)
    ts = now()
    p = SPECIAL_JUDGE_SAMPLE_PROBLEM
    session.add(
        Problem(
            id=pid,
            title=p["title"],
            source=p["source"],
            description=p["description"],
            input_spec=p["input_spec"],
            output_spec=p["output_spec"],
            hint=p["hint"],
            time_limit_ms=1000,
            memory_limit_mb=128,
            is_public=1,
            category="UNOFFICIAL",
            is_special_judge=1,
            validator_lang="python3",
            validator_code=SPECIAL_JUDGE_SAMPLE_VALIDATOR,
            validator_filename="validator.py",
            created_at=ts,
            updated_at=ts,
        )
    )
    session.flush()
    testcases.add_testcase(session, pid, b"", b"Hello, OJOJ!\n", is_sample=True)
    log.info("seeded default special judge problem #%s (%s)", pid, p["title"])


def _m004_problem_validator_files(session: Session) -> None:
    cols = _table_columns(session, "problems")
    if "validator_files_json" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN validator_files_json TEXT NOT NULL DEFAULT ''"))


def _m005_problem_pass_limit(session: Session) -> None:
    cols = _table_columns(session, "problems")
    if "pass_limit" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN pass_limit INTEGER NOT NULL DEFAULT 1"))


def _m006_problem_interactive(session: Session) -> None:
    cols = _table_columns(session, "problems")
    if "is_interactive" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN is_interactive INTEGER NOT NULL DEFAULT 0"))


def _m007_problem_statement_pdf(session: Session) -> None:
    cols = _table_columns(session, "problems")
    if "statement_pdf" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN statement_pdf TEXT NOT NULL DEFAULT ''"))
    if "prefer_pdf" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN prefer_pdf INTEGER NOT NULL DEFAULT 0"))


def _m008_problem_author(session: Session) -> None:
    cols = _table_columns(session, "problems")
    if "author" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN author TEXT NOT NULL DEFAULT ''"))


def _m009_problem_is_preparing(session: Session) -> None:
    cols = _table_columns(session, "problems")
    if "is_preparing" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN is_preparing INTEGER NOT NULL DEFAULT 0"))


def _m010_board_posts(session: Session) -> None:
    bind = session.get_bind()
    Base.metadata.create_all(
        bind=bind,
        tables=[Base.metadata.tables["board_posts"], Base.metadata.tables["board_post_likes"]],
    )


def _m011_problem_allowed_languages(session: Session) -> None:
    cols = _table_columns(session, "problems")
    if "allowed_languages" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN allowed_languages TEXT DEFAULT NULL"))


def _m012_problem_note(session: Session) -> None:
    cols = _table_columns(session, "problems")
    if "note" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN note TEXT NOT NULL DEFAULT ''"))


def _m013_problem_no_extra_time(session: Session) -> None:
    cols = _table_columns(session, "problems")
    if "no_extra_time" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN no_extra_time INTEGER NOT NULL DEFAULT 0"))


def _m014_source_groups(session: Session) -> None:
    bind = session.get_bind()
    Base.metadata.create_all(
        bind=bind,
        tables=[Base.metadata.tables["source_groups"]],
    )
    cols = _table_columns(session, "problems")
    if "source_group_id" not in cols:
        session.execute(
            text("ALTER TABLE problems ADD COLUMN source_group_id INTEGER REFERENCES source_groups(id) ON DELETE SET NULL")
        )
    session.execute(text("CREATE INDEX IF NOT EXISTS idx_problems_source_group ON problems(source_group_id)"))


def _m015_auto_migrate_problem_sources(session: Session) -> None:
    from .sources import auto_migrate_sources

    cols = _table_columns(session, "problems")
    if "source_code" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN source_code TEXT NOT NULL DEFAULT ''"))
    res = auto_migrate_sources(session, overwrite=False)
    log.info(
        "auto-migrated %d/%d problems into %d new source groups",
        res["migrated"],
        res["planned"],
        res["created_groups"],
    )


def _m016_problem_source_code(session: Session) -> None:
    from .sources import extract_source_code

    cols = _table_columns(session, "problems")
    if "source_code" not in cols:
        session.execute(text("ALTER TABLE problems ADD COLUMN source_code TEXT NOT NULL DEFAULT ''"))
    # Backfill source_code for existing problems with trailing '(A)', '(B)', etc.
    rows = session.execute(select(Problem.id, Problem.source, Problem.source_code)).all()
    filled = 0
    for pid, src, existing_code in rows:
        if (existing_code or "").strip():
            continue
        code = extract_source_code(src)
        if code:
            session.execute(
                update(Problem).where(Problem.id == pid).values(source_code=code)
            )
            filled += 1
    log.info("backfilled source_code for %d problems", filled)


def _m017_user_restrictions(session: Session) -> None:
    cols = _table_columns(session, "users")
    if "submit_ban_until" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN submit_ban_until TEXT DEFAULT NULL"))
    if "submit_banned" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN submit_banned INTEGER NOT NULL DEFAULT 0"))
    if "login_banned" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN login_banned INTEGER NOT NULL DEFAULT 0"))


def _m018_user_restrictions_sync(session: Session) -> None:
    """Ensure final restriction columns exist even if an earlier draft of 017 was already applied."""
    cols = _table_columns(session, "users")
    if "submit_ban_until" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN submit_ban_until TEXT DEFAULT NULL"))
    if "submit_banned" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN submit_banned INTEGER NOT NULL DEFAULT 0"))
    if "login_banned" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN login_banned INTEGER NOT NULL DEFAULT 0"))


def _m019_board_comments(session: Session) -> None:
    bind = session.get_bind()
    Base.metadata.create_all(
        bind=bind,
        tables=[Base.metadata.tables["board_comments"]],
    )


def _m020_email_verification(session: Session) -> None:
    cols = _table_columns(session, "users")
    if "email_verified" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN email_verified INTEGER NOT NULL DEFAULT 0"))
    if "email_verified_at" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN email_verified_at TEXT DEFAULT NULL"))
    bind = session.get_bind()
    Base.metadata.create_all(
        bind=bind,
        tables=[Base.metadata.tables["email_tokens"]],
    )


def _m021_privacy_policy_consent(session: Session) -> None:
    cols = _table_columns(session, "users")
    if "privacy_policy_version" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN privacy_policy_version TEXT NOT NULL DEFAULT ''"))
    if "privacy_policy_agreed_at" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN privacy_policy_agreed_at TEXT DEFAULT NULL"))


def _m022_user_withdrawal(session: Session) -> None:
    cols = _table_columns(session, "users")
    if "is_deleted" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0"))
    if "deleted_at" not in cols:
        session.execute(text("ALTER TABLE users ADD COLUMN deleted_at TEXT DEFAULT NULL"))
    bind = session.get_bind()
    Base.metadata.create_all(
        bind=bind,
        tables=[Base.metadata.tables["problem_copyright_contacts"]],
    )


MIGRATIONS: list[tuple[str, str, Callable[[Session], None]]] = [
    ("001", "user_profile_columns", _m001_user_profile_columns),
    ("002", "problem_category_and_special_judge", _m002_problem_category_and_special_judge),
    ("003", "seed_special_judge_sample", _m003_seed_special_judge_sample),
    ("004", "problem_validator_files", _m004_problem_validator_files),
    ("005", "problem_pass_limit", _m005_problem_pass_limit),
    ("006", "problem_interactive", _m006_problem_interactive),
    ("007", "problem_statement_pdf", _m007_problem_statement_pdf),
    ("008", "problem_author", _m008_problem_author),
    ("009", "problem_is_preparing", _m009_problem_is_preparing),
    ("010", "board_posts", _m010_board_posts),
    ("011", "problem_allowed_languages", _m011_problem_allowed_languages),
    ("012", "problem_note", _m012_problem_note),
    ("013", "problem_no_extra_time", _m013_problem_no_extra_time),
    ("014", "source_groups", _m014_source_groups),
    ("015", "auto_migrate_problem_sources", _m015_auto_migrate_problem_sources),
    ("016", "problem_source_code", _m016_problem_source_code),
    ("017", "user_restrictions", _m017_user_restrictions),
    ("018", "user_restrictions_sync", _m018_user_restrictions_sync),
    ("019", "board_comments", _m019_board_comments),
    ("020", "email_verification", _m020_email_verification),
    ("021", "privacy_policy_consent", _m021_privacy_policy_consent),
    ("022", "user_withdrawal", _m022_user_withdrawal),
]


def run_migrations(session: Session) -> list[str]:
    """Apply all pending migrations atomically. Returns applied version list."""
    from .db import now, transaction

    Base.metadata.create_all(bind=session.get_bind(), tables=[SchemaMigration.__table__])
    applied = set(session.scalars(select(SchemaMigration.version)))
    newly_applied: list[str] = []

    for version, name, fn in MIGRATIONS:
        if version in applied:
            continue
        log.info("applying migration %s_%s ...", version, name)
        with transaction(session):
            if session.get(SchemaMigration, version) is not None:
                continue
            fn(session)
            session.add(SchemaMigration(version=version, name=name, applied_at=now()))
        newly_applied.append(f"{version}_{name}")
        log.info("applied migration %s_%s", version, name)

    if not newly_applied:
        log.info("database schema is up to date (%d migrations)", len(MIGRATIONS))
    return newly_applied
