"""DOMjudge judgehost compatible REST API (mounted at /api/v4 and /api)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import secrets
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from .. import config, judging, testcases
from ..db import get_db, now, transaction

security = HTTPBasic(auto_error=False)
_creds: tuple[str, str] | None = None


def judgehost_auth(credentials: HTTPBasicCredentials | None = Depends(security)) -> str:
    global _creds
    if _creds is None:
        _creds = config.ensure_restapi_secret()
    user, password = _creds
    if (
        credentials is None
        or not secrets.compare_digest(credentials.username.encode(), user.encode())
        or not secrets.compare_digest(credentials.password.encode(), password.encode())
    ):
        raise HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": 'Basic realm="judgehost"'})
    return credentials.username


router = APIRouter(dependencies=[Depends(judgehost_auth)])


def _b64decode(value: str | None) -> str:
    if not value:
        return ""
    try:
        return base64.b64decode(value).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return value


async def _form(request: Request) -> dict:
    form = await request.form()
    return {k: v for k, v in form.items() if isinstance(v, str)}


def _get_judging(conn: sqlite3.Connection, hostname: str, judgingid: int) -> sqlite3.Row:
    j = conn.execute("SELECT * FROM judgings WHERE id = ?", (judgingid,)).fetchone()
    if j is None:
        raise HTTPException(404, f"judging {judgingid} not found")
    if j["judgehost"] != hostname:
        raise HTTPException(400, f"judging {judgingid} is not assigned to {hostname}")
    return j


# --------------------------------------------------------------------------- general


@router.get("/version")
def version():
    return {"api_version": 4}


@router.get("/info")
def info():
    return {
        "api_version": 4,
        "domjudge_version": "7.3.0 (OJOJ compatible)",
        "environment": "prod",
        "doc_url": "/docs",
    }


JUDGEHOST_CONFIG = {
    "script_timelimit": 30,
    "script_memory_limit": 2097152,
    "script_filesize_limit": 2621440,
    "process_limit": 64,
    "output_storage_limit": 65536,
    "output_display_limit": 2000,
    "sourcesize_limit": config.MAX_SOURCE_BYTES // 1024,
    "diskspace_error": 1048576,
    "update_judging_seconds": 0,
    "lazy_eval_results": 1,
    "timelimit_overshoot": "0s",
}


@router.get("/config")
def get_config(name: str | None = None):
    if name:
        if name not in JUDGEHOST_CONFIG:
            raise HTTPException(404, f"unknown config option {name}")
        return {name: JUDGEHOST_CONFIG[name]}
    return JUDGEHOST_CONFIG


@router.get("/languages")
def languages():
    return [
        {
            "id": lid,
            "name": lang["name"],
            "extensions": lang["extensions"],
            "filter_compiler_files": True,
            "allow_judge": True,
            "time_factor": lang["time_factor"],
            "entry_point_required": False,
        }
        for lid, lang in config.LANGUAGES.items()
    ]


# --------------------------------------------------------------------------- judgehosts


@router.post("/judgehosts")
async def register_judgehost(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    form = await _form(request)
    hostname = form.get("hostname", "").strip()
    if not hostname or not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", hostname):
        raise HTTPException(400, "invalid hostname")
    returned = []
    with transaction(conn):
        conn.execute(
            "INSERT INTO judgehosts (hostname, active, polltime) VALUES (?, 1, ?)"
            " ON CONFLICT(hostname) DO UPDATE SET polltime = excluded.polltime",
            (hostname, now()),
        )
        # Give back unfinished judgings of a restarted judgehost.
        rows = conn.execute(
            "SELECT j.id, j.submission_id FROM judgings j WHERE j.judgehost = ? AND j.valid = 1 AND j.ended_at IS NULL",
            (hostname,),
        ).fetchall()
        for r in rows:
            conn.execute("UPDATE judgings SET valid = 0, ended_at = ?, error = 'judgehost restarted' WHERE id = ?",
                         (now(), r["id"]))
            conn.execute("UPDATE submissions SET result = 'PD' WHERE id = ? AND result = 'JG'", (r["submission_id"],))
            returned.append({"jobid": r["id"], "judgingid": r["id"], "submitid": r["submission_id"],
                             "cid": config.ARCHIVE_CID})
    return returned


@router.put("/judgehosts/{hostname}")
async def update_judgehost(hostname: str, request: Request, conn: sqlite3.Connection = Depends(get_db)):
    form = await _form(request)
    active = 1 if form.get("active", "1") in ("1", "true") else 0
    conn.execute(
        "INSERT INTO judgehosts (hostname, active, polltime) VALUES (?, ?, ?)"
        " ON CONFLICT(hostname) DO UPDATE SET active = excluded.active",
        (hostname, active, now()),
    )
    return [{"hostname": hostname, "active": bool(active)}]


@router.post("/judgehosts/next-judging/{hostname}")
def next_judging(hostname: str, conn: sqlite3.Connection = Depends(get_db)):
    return judging.assign_next(conn, hostname)


@router.put("/judgehosts/update-judging/{hostname}/{judgingid}")
async def update_judging(hostname: str, judgingid: int, request: Request, conn: sqlite3.Connection = Depends(get_db)):
    form = await _form(request)
    compile_success = form.get("compile_success")
    output_compile = _b64decode(form.get("output_compile"))
    with transaction(conn):
        j = _get_judging(conn, hostname, judgingid)
        if compile_success is not None:
            ok = 1 if compile_success in ("1", "true") else 0
            conn.execute(
                "UPDATE judgings SET compile_success = ?, output_compile = ? WHERE id = ?",
                (ok, output_compile, judgingid),
            )
            if j["valid"] and j["ended_at"] is None:
                j = conn.execute("SELECT * FROM judgings WHERE id = ?", (judgingid,)).fetchone()
                if not ok:
                    judging.finish(conn, j, "CE")
                else:
                    tc_count = conn.execute(
                        "SELECT COUNT(*) FROM testcases t JOIN submissions s ON s.problem_id = t.problem_id"
                        " WHERE s.id = ?", (j["submission_id"],)
                    ).fetchone()[0]
                    if tc_count == 0:
                        judging.try_finalize(conn, j)
    return ""


def _memory_kb_from_metadata(meta: str) -> int | None:
    m = re.search(r"^memory-bytes:\s*(\d+)", meta, re.MULTILINE)
    return int(m.group(1)) // 1024 if m else None


@router.post("/judgehosts/add-judging-run/{hostname}/{judgingid}")
async def add_judging_run(hostname: str, judgingid: int, request: Request, conn: sqlite3.Connection = Depends(get_db)):
    form = await _form(request)
    if "batch" in form:
        try:
            runs = json.loads(form["batch"])
        except json.JSONDecodeError:
            raise HTTPException(400, "invalid batch JSON")
    else:
        runs = [form]

    with transaction(conn):
        j = _get_judging(conn, hostname, judgingid)
        if not j["valid"] or j["ended_at"] is not None:
            # Judging was invalidated (rejudge) or already decided: ignore further runs.
            return {"judging_valid": bool(j["valid"]), "finished": j["ended_at"] is not None}
        for run in runs:
            try:
                tcid = int(run["testcaseid"])
            except (KeyError, ValueError):
                raise HTTPException(400, "testcaseid missing")
            runresult = str(run.get("runresult", "")).strip()
            if runresult not in config.RUNRESULT_MAP:
                raise HTTPException(400, f"invalid runresult '{runresult}'")
            try:
                runtime = float(run.get("runtime") or 0)
            except ValueError:
                runtime = 0.0
            meta = _b64decode(run.get("output_metadata"))
            memory_kb = _memory_kb_from_metadata(meta)
            if memory_kb is None and run.get("memory_kb"):
                memory_kb = int(run["memory_kb"])
            conn.execute(
                "INSERT OR REPLACE INTO judging_runs (judging_id, testcase_id, runresult, runtime, memory_kb,"
                " output_error, output_system, output_diff, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (judgingid, tcid, runresult, runtime, memory_kb,
                 _b64decode(run.get("output_error"))[:65536],
                 _b64decode(run.get("output_system"))[:65536],
                 _b64decode(run.get("output_diff"))[:65536],
                 now()),
            )
        result = judging.try_finalize(conn, j)
    return {"judging_valid": True, "finished": result is not None, "result": result}


@router.post("/judgehosts/internal-error")
async def internal_error(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    form = await _form(request)
    description = form.get("description", "internal error")
    log = _b64decode(form.get("judgehostlog"))
    judgingid = form.get("judgingid")
    with transaction(conn):
        if judgingid and judgingid.isdigit():
            j = conn.execute("SELECT * FROM judgings WHERE id = ?", (int(judgingid),)).fetchone()
            if j is not None and j["valid"] and j["ended_at"] is None:
                judging.finish(conn, j, "IE", error=f"{description}\n\n{log}"[:65536])
    return 0


# --------------------------------------------------------------------------- files


@router.get("/testcases/{testcaseid}/file/{kind}")
def testcase_file(testcaseid: int, kind: str, conn: sqlite3.Connection = Depends(get_db)):
    if kind not in ("input", "output"):
        raise HTTPException(404, "kind must be input or output")
    tc = conn.execute("SELECT * FROM testcases WHERE id = ?", (testcaseid,)).fetchone()
    if tc is None:
        raise HTTPException(404, "testcase not found")
    data = testcases.read(tc["problem_id"], tc["id"], kind)
    return JSONResponse(base64.b64encode(data).decode("ascii"))


@router.get("/contests/{cid}/submissions/{submitid}/source-code")
def source_code(cid: str, submitid: int, conn: sqlite3.Connection = Depends(get_db)):
    sub = conn.execute("SELECT id, language, source FROM submissions WHERE id = ?", (submitid,)).fetchone()
    if sub is None:
        raise HTTPException(404, "submission not found")
    lang = config.LANGUAGES[sub["language"]]
    src = sub["source"].encode("utf-8")
    return [
        {
            "id": str(sub["id"]),
            "submission_id": str(sub["id"]),
            "filename": lang["filename"],
            "source": base64.b64encode(src).decode("ascii"),
            "md5": hashlib.md5(src).hexdigest(),
        }
    ]
