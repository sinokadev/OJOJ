"""Testcase file storage: data/testcases/{problem_id}/{testcase_id}.in|.out"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from pathlib import Path

from . import config
from .db import now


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


def add_testcase(conn: sqlite3.Connection, problem_id: int, inp: bytes, out: bytes,
                 is_sample: bool = False, rank: int | None = None) -> int:
    """Insert a testcase. Must be called inside a transaction or autocommit mode."""
    inp, out = normalize(inp), normalize(out)
    if rank is None:
        row = conn.execute("SELECT MAX(rank) FROM testcases WHERE problem_id = ?", (problem_id,)).fetchone()
        rank = (row[0] or 0) + 1
    cur = conn.execute(
        "INSERT INTO testcases (problem_id, rank, is_sample, md5_input, md5_output, input_size, output_size, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (problem_id, rank, 1 if is_sample else 0, hashlib.md5(inp).hexdigest(), hashlib.md5(out).hexdigest(),
         len(inp), len(out), now()),
    )
    tid = cur.lastrowid
    pin, pout = paths(problem_id, tid)
    pin.parent.mkdir(parents=True, exist_ok=True)
    pin.write_bytes(inp)
    pout.write_bytes(out)
    return tid


def read(problem_id: int, testcase_id: int, kind: str) -> bytes:
    pin, pout = paths(problem_id, testcase_id)
    p = pin if kind == "input" else pout
    return p.read_bytes() if p.exists() else b""


def delete_testcase(conn: sqlite3.Connection, testcase: sqlite3.Row) -> None:
    conn.execute("DELETE FROM testcases WHERE id = ?", (testcase["id"],))
    for p in paths(testcase["problem_id"], testcase["id"]):
        p.unlink(missing_ok=True)


def delete_problem_files(problem_id: int) -> None:
    if problem_id < 0:
        return
    base = config.TESTCASE_DIR.resolve()
    target = (base / str(int(problem_id))).resolve()
    if target.parent == base:
        shutil.rmtree(target, ignore_errors=True)
