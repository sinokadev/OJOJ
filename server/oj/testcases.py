"""Testcase file storage: data/testcases/{problem_id}/{testcase_id}.in|.out"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import config
from .db import now
from .models import Testcase


def normalize(data: bytes) -> bytes:
    """Normalize line endings (browsers send CRLF from textareas) and ensure a final newline."""
    data = data.replace(b"\r\n", b"\n")
    if data and not data.endswith(b"\n"):
        data += b"\n"
    return data


def paths(problem_id: int, testcase_id: int) -> tuple[Path, Path]:
    if problem_id < 0 or testcase_id < 0:
        raise ValueError("invalid testcase identifier")
    base = config.TESTCASE_DIR.resolve()
    d = (base / str(int(problem_id))).resolve()
    if d.parent != base:
        raise ValueError("invalid testcase directory")
    pin = (d / f"{int(testcase_id)}.in").resolve()
    pout = (d / f"{int(testcase_id)}.out").resolve()
    if pin.parent != d or pout.parent != d:
        raise ValueError("invalid testcase path")
    return pin, pout


def add_testcase(
    session: Session,
    problem_id: int,
    inp: bytes,
    out: bytes,
    is_sample: bool = False,
    rank: int | None = None,
) -> int:
    """Insert a testcase via ORM. Caller manages transaction commit."""
    inp, out = normalize(inp), normalize(out)
    if rank is None:
        max_rank = session.scalar(select(func.max(Testcase.rank)).where(Testcase.problem_id == problem_id))
        rank = (max_rank or 0) + 1
    tc = Testcase(
        problem_id=problem_id,
        rank=rank,
        is_sample=1 if is_sample else 0,
        md5_input=hashlib.md5(inp).hexdigest(),
        md5_output=hashlib.md5(out).hexdigest(),
        input_size=len(inp),
        output_size=len(out),
        created_at=now(),
    )
    session.add(tc)
    session.flush()
    tid = tc.id
    pin, pout = paths(problem_id, tid)
    pin.parent.mkdir(parents=True, exist_ok=True)
    pin.write_bytes(inp)
    pout.write_bytes(out)
    return tid


def read(problem_id: int, testcase_id: int, kind: str) -> bytes:
    pin, pout = paths(problem_id, testcase_id)
    p = pin if kind == "input" else pout
    return p.read_bytes() if p.exists() else b""


def delete_testcase(session: Session, testcase: Testcase) -> None:
    pid, tid = testcase.problem_id, testcase.id
    session.delete(testcase)
    session.flush()
    for p in paths(pid, tid):
        p.unlink(missing_ok=True)


def delete_problem_files(problem_id: int) -> None:
    if problem_id < 0:
        return
    base = config.TESTCASE_DIR.resolve()
    target = (base / str(int(problem_id))).resolve()
    if target.parent == base:
        shutil.rmtree(target, ignore_errors=True)
