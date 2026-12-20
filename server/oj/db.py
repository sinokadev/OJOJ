"""SQLAlchemy 2.0 engine, session management, schema initialization, and seed data."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import Engine, create_engine, event, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from . import config
from .models import Base, Problem

log = logging.getLogger("oj.db")

_engine_lock = threading.Lock()
_cached_db_path: Path | None = None
_cached_engine: Engine | None = None
_cached_session_factory: sessionmaker[Session] | None = None


def now() -> str:
    return datetime.now(config.get_tz()).strftime("%Y-%m-%d %H:%M:%S")


def today() -> date:
    return datetime.now(config.get_tz()).date()


def _configure_sqlite_connection(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA busy_timeout = 30000")
    finally:
        cursor.close()


def _ensure_engine() -> tuple[Engine, sessionmaker[Session]]:
    global _cached_db_path, _cached_engine, _cached_session_factory
    target_path = Path(config.DB_PATH).resolve()
    with _engine_lock:
        if _cached_engine is not None and _cached_db_path == target_path and _cached_session_factory is not None:
            return _cached_engine, _cached_session_factory
        if _cached_engine is not None:
            _cached_engine.dispose()
        target_path.parent.mkdir(parents=True, exist_ok=True)
        eng = create_engine(
            f"sqlite:///{target_path}",
            connect_args={"timeout": 30, "check_same_thread": False},
            future=True,
        )
        event.listen(eng, "connect", _configure_sqlite_connection)
        factory = sessionmaker(
            bind=eng,
            autoflush=True,
            autocommit=False,
            expire_on_commit=False,
        )
        _cached_db_path = target_path
        _cached_engine = eng
        _cached_session_factory = factory
        return eng, factory


def get_engine() -> Engine:
    eng, _ = _ensure_engine()
    return eng


def reset_engine() -> None:
    """Dispose the cached SQLAlchemy engine (useful in tests or clean shutdown)."""
    global _cached_db_path, _cached_engine, _cached_session_factory
    with _engine_lock:
        if _cached_engine is not None:
            _cached_engine.dispose()
        _cached_db_path = None
        _cached_engine = None
        _cached_session_factory = None


def open_session() -> Session:
    """Open a new SQLAlchemy ORM Session bound to the current database."""
    _, factory = _ensure_engine()
    return factory()


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a SQLAlchemy ORM Session."""
    session = open_session()
    try:
        yield session
    finally:
        session.close()


@contextmanager
def transaction(session: Session):
    """Atomic transaction context manager supporting both top-level and nested blocks."""
    depth = int(session.info.get("_tx_depth", 0))
    session.info["_tx_depth"] = depth + 1
    try:
        if depth > 0:
            with session.begin_nested():
                yield session
        else:
            try:
                yield session
                session.commit()
            except BaseException:
                session.rollback()
                raise
    finally:
        if depth == 0:
            session.info.pop("_tx_depth", None)
        else:
            session.info["_tx_depth"] = depth


def next_problem_id(session: Session) -> int:
    """Return the smallest unused problem ID >= config.FIRST_PROBLEM_ID."""
    candidate = config.FIRST_PROBLEM_ID
    for pid in session.scalars(select(Problem.id).where(Problem.id >= candidate).order_by(Problem.id)):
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
    """Initialize SQLite schema via SQLAlchemy ORM, seed initial data, and run migrations."""
    from . import migrations, testcases  # local imports to avoid cycles

    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        session: Session | None = None
        try:
            config.ensure_data_dir()
            engine = get_engine()
            with engine.connect() as conn:
                conn.execute(text("PRAGMA journal_mode = WAL"))
                conn.commit()
            Base.metadata.create_all(bind=engine)

            session = open_session()
            if (session.scalar(select(func.count(Problem.id))) or 0) == 0:
                ts = now()
                with transaction(session):
                    if (session.scalar(select(func.count(Problem.id))) or 0) == 0:
                        p = SAMPLE_PROBLEM
                        session.add(
                            Problem(
                                id=config.FIRST_PROBLEM_ID,
                                title=p["title"],
                                source=p["source"],
                                description=p["description"],
                                input_spec=p["input_spec"],
                                output_spec=p["output_spec"],
                                hint=p["hint"],
                                time_limit_ms=1000,
                                memory_limit_mb=128,
                                is_public=1,
                                created_at=ts,
                                updated_at=ts,
                            )
                        )
                        session.flush()
                        for inp, out, sample in SAMPLE_TESTS:
                            testcases.add_testcase(
                                session, config.FIRST_PROBLEM_ID, inp.encode(), out.encode(), sample
                            )
            return migrations.run_migrations(session)
        except OperationalError as e:
            last_err = e
            if attempt >= retries:
                break
            delay = min(base_delay * attempt, 3.0)
            log.warning("database not ready (attempt %d/%d): %s — retrying in %.1fs", attempt, retries, e, delay)
            time.sleep(delay)
        finally:
            if session is not None:
                session.close()

    log.error("database initialization/migration failed after %d attempts: %s", retries, last_err)
    assert last_err is not None
    raise last_err
