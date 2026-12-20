"""DOMjudge judgehost compatible REST API (mounted at /api/v4 and /api)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
import secrets
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from .. import config, executables, judging, problem_package, ratelimit, testcases
from ..db import get_db, now, transaction

log = logging.getLogger("oj.judgehost_api")

security = HTTPBasic(auto_error=False)
_creds: tuple[str, str] | None = None
_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")


def _validate_hostname(hostname: str) -> str:
    cleaned = hostname.strip()
    if not cleaned or not _HOSTNAME_RE.fullmatch(cleaned):
        raise HTTPException(400, "invalid hostname")
    return cleaned


def judgehost_auth(request: Request, credentials: HTTPBasicCredentials | None = Depends(security)) -> str:
    global _creds
    if _creds is None:
        _creds = config.ensure_restapi_secret()
    user, password = _creds
    if (
        credentials is None
        or not secrets.compare_digest(credentials.username.encode(), user.encode())
        or not secrets.compare_digest(credentials.password.encode(), password.encode())
    ):
        ratelimit.check_rate_limit("judgehost_auth_fail", ratelimit.client_ip(request), limit=20, window_seconds=60)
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


def _resolve_judging(conn: sqlite3.Connection, hostname: str, target_id: int) -> tuple[sqlite3.Row, int | None]:
    """Resolve either a DOMjudge 9.0 judgetaskid or a legacy judging_id."""
    jt = conn.execute("SELECT judging_id, testcase_id FROM judgetasks WHERE id = ?", (target_id,)).fetchone()
    if jt is not None:
        j = conn.execute("SELECT * FROM judgings WHERE id = ?", (jt["judging_id"],)).fetchone()
        if j is not None and j["judgehost"] == hostname:
            return j, jt["testcase_id"]
    j = conn.execute("SELECT * FROM judgings WHERE id = ?", (target_id,)).fetchone()
    if j is None:
        raise HTTPException(404, f"judging/judgetask {target_id} not found")
    if j["judgehost"] != hostname:
        raise HTTPException(400, f"judging {target_id} is not assigned to {hostname}")
    return j, None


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
    "memory_limit": 2097152,
    "output_limit": config.DEFAULT_OUTPUT_LIMIT_KB,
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
    "enable_internal_error_disable": 0,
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


@router.get("/judgehosts")
def list_judgehosts(conn: sqlite3.Connection = Depends(get_db)):
    rows = conn.execute("SELECT hostname, active, polltime FROM judgehosts ORDER BY hostname").fetchall()
    return [
        {"hostname": r["hostname"], "enabled": bool(r["active"]), "polltime": r["polltime"]}
        for r in rows
    ]


@router.post("/judgehosts")
async def register_judgehost(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    form = await _form(request)
    hostname = _validate_hostname(form.get("hostname", ""))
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
            returned.append({
                "jobid": r["id"],
                "judgingid": r["id"],
                "judgetaskid": r["id"],
                "submitid": r["submission_id"],
                "cid": config.ARCHIVE_CID,
            })
    return returned


@router.put("/judgehosts/{hostname}")
async def update_judgehost(hostname: str, request: Request, conn: sqlite3.Connection = Depends(get_db)):
    hostname = _validate_hostname(hostname)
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
    hostname = _validate_hostname(hostname)
    return judging.assign_next(conn, hostname)


@router.post("/judgehosts/fetch-work")
async def fetch_work(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """DOMjudge 8.3+/9.0 work-fetching endpoint returning JudgeTask items."""
    form = await _form(request)
    hostname = _validate_hostname(form.get("hostname") or request.query_params.get("hostname") or "")
    job = judging.assign_next(conn, hostname)
    if job is None:
        return []

    try:
        lang = config.LANGUAGES[job["langid"]]
        combined = bool(job.get("combined_run_compare"))
        compile_hash = executables.get_immutable_hash(job["compile_script"])
        run_hash = executables.get_immutable_hash(job["run"], conn=conn)
        if not run_hash:
            raise RuntimeError(f"run executable '{job['run']}' not found")
        compare_hash = None if combined else executables.get_immutable_hash(job["compare"], conn=conn)
        if not combined and not compare_hash:
            raise RuntimeError(f"compare executable '{job['compare']}' not found")
        compile_cfg = json.dumps({
            "script_timelimit": JUDGEHOST_CONFIG["script_timelimit"],
            "script_memory_limit": JUDGEHOST_CONFIG["script_memory_limit"],
            "script_filesize_limit": JUDGEHOST_CONFIG["script_filesize_limit"],
            "language_extensions": lang["extensions"],
            "filter_compiler_files": True,
            "hash": compile_hash,
        })
        pass_limit = int(job.get("pass_limit") or 1)
        run_cfg = json.dumps({
            "time_limit": job["maxruntime"],
            "memory_limit": job["memlimit"],
            "output_limit": job["outputlimit"],
            "process_limit": JUDGEHOST_CONFIG["process_limit"],
            "overshoot": 0,
            "entry_point": None,
            "pass_limit": pass_limit if pass_limit > 1 else None,
            "combined_run_compare": combined,
            "hash": run_hash,
        })
        compare_cfg = json.dumps({
            "script_timelimit": JUDGEHOST_CONFIG["script_timelimit"],
            "script_memory_limit": JUDGEHOST_CONFIG["script_memory_limit"],
            "script_filesize_limit": JUDGEHOST_CONFIG["script_filesize_limit"],
            "memory_limit": JUDGEHOST_CONFIG["script_memory_limit"],
            "output_limit": JUDGEHOST_CONFIG["output_storage_limit"],
            "compare_args": "",
            "combined_run_compare": combined,
            "hash": compare_hash,
        })

        tasks = []
        with transaction(conn):
            for tc in job["testcases"].values():
                cur = conn.execute(
                    "INSERT INTO judgetasks (judging_id, testcase_id) VALUES (?, ?)",
                    (job["judgingid"], tc["testcaseid"]),
                )
                jtid = cur.lastrowid
                tasks.append({
                    "judgetaskid": jtid,
                    "type": "judging_run",
                    "priority": 0,
                    "jobid": str(job["judgingid"]),
                    "uuid": f"ojoj-j{job['judgingid']}",
                    "submitid": str(job["submitid"]),
                    "contestid": str(job["cid"]),
                    "compile_script_id": job["compile_script"],
                    "run_script_id": job["run"],
                    "compare_script_id": None if combined else job["compare"],
                    "compile_config": compile_cfg,
                    "run_config": run_cfg,
                    "compare_config": compare_cfg,
                    "testcase_id": str(tc["testcaseid"]),
                    "testcase_hash": f"{tc['md5sum_input']}_{tc['md5sum_output']}",
                })
        log.info(
            "assigned s%s (p%s, %s, run=%s, compare=%s, interactive=%d, passes=%d, %d tc) -> %s (j%s)",
            job["submitid"],
            job["probid"],
            job["langid"],
            job["run"],
            "-" if combined else job["compare"],
            1 if combined else 0,
            pass_limit,
            len(tasks),
            hostname,
            job["judgingid"],
        )
        return tasks
    except Exception as e:
        log.exception("fetch-work failed for s%s on %s: %s", job["submitid"], hostname, e)
        judging.abort_judging(conn, job["judgingid"], f"fetch-work failed: {e}")
        raise


@router.get("/judgehosts/get_version_commands/{version_id}")
def get_version_commands(version_id: str):
    return {
        "compiler_version_command": None,
        "runner_version_command": None,
    }


@router.get("/judgehosts/get_files/source/{cid}/{submitid}")
@router.get("/judgehosts/get_files/source/{submitid}")
def get_files_source(submitid: int, cid: str = "1", conn: sqlite3.Connection = Depends(get_db)):
    sub = conn.execute("SELECT id, language, source FROM submissions WHERE id = ?", (submitid,)).fetchone()
    if sub is None:
        raise HTTPException(404, "submission not found")
    lang = config.LANGUAGES[sub["language"]]
    src = sub["source"].encode("utf-8")
    return [{
        "filename": lang["filename"],
        "content": base64.b64encode(src).decode("ascii"),
        "is_executable": False,
    }]


@router.get("/judgehosts/get_files/testcase/{testcaseid}")
def get_files_testcase(testcaseid: int, conn: sqlite3.Connection = Depends(get_db)):
    tc = conn.execute("SELECT * FROM testcases WHERE id = ?", (testcaseid,)).fetchone()
    if tc is None:
        raise HTTPException(404, "testcase not found")
    inp_b64 = base64.b64encode(testcases.read(tc["problem_id"], tc["id"], "input"))
    out_b64 = base64.b64encode(testcases.read(tc["problem_id"], tc["id"], "output"))
    payload = b'[{"filename":"input","content":"' + inp_b64 + b'"},{"filename":"output","content":"' + out_b64 + b'"}]'
    return Response(content=payload, media_type="application/json")


@router.get("/judgehosts/get_files/{kind}/{execid}")
def get_files_executable(kind: str, execid: str, conn: sqlite3.Connection = Depends(get_db)):
    files = executables.get_files(execid, conn=conn)
    if files is None:
        raise HTTPException(404, f"executable '{execid}' not found")
    return [
        {
            "filename": name,
            "content": base64.b64encode(content).decode("ascii"),
            "is_executable": is_exec,
        }
        for name, content, is_exec in files
    ]


@router.put("/judgehosts/update-judging/{hostname}/{judgingid}")
async def update_judging(hostname: str, judgingid: int, request: Request, conn: sqlite3.Connection = Depends(get_db)):
    form = await _form(request)
    compile_success = form.get("compile_success")
    output_compile = _b64decode(form.get("output_compile"))
    with transaction(conn):
        j, _ = _resolve_judging(conn, hostname, judgingid)
        conn.execute("UPDATE judgehosts SET polltime = ? WHERE hostname = ?", (now(), hostname))
        jid = j["id"]
        if compile_success is not None:
            ok = 1 if compile_success in ("1", "true") else 0
            conn.execute(
                "UPDATE judgings SET compile_success = ?, output_compile = ? WHERE id = ?",
                (ok, output_compile, jid),
            )
            if j["valid"] and j["ended_at"] is None:
                j = conn.execute("SELECT * FROM judgings WHERE id = ?", (jid,)).fetchone()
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
        j, default_tcid = _resolve_judging(conn, hostname, judgingid)
        conn.execute("UPDATE judgehosts SET polltime = ? WHERE hostname = ?", (now(), hostname))
        jid = j["id"]
        if not j["valid"] or j["ended_at"] is not None:
            # Judging was invalidated (rejudge) or already decided: ignore further runs.
            return {"judging_valid": bool(j["valid"]), "finished": j["ended_at"] is not None}
        for run in runs:
            raw_tcid = run.get("testcaseid") or default_tcid
            if raw_tcid is None:
                raise HTTPException(400, "testcaseid missing")
            try:
                tcid = int(raw_tcid)
            except ValueError:
                raise HTTPException(400, "invalid testcaseid")
            runresult = str(run.get("runresult", "")).strip()
            if runresult not in config.RUNRESULT_MAP:
                raise HTTPException(400, f"invalid runresult '{runresult}'")
            try:
                runtime = float(run.get("runtime") or 0)
            except ValueError:
                runtime = 0.0
            meta = _b64decode(run.get("output_metadata") or run.get("metadata"))
            memory_kb = _memory_kb_from_metadata(meta)
            if memory_kb is None and run.get("memory_kb"):
                try:
                    memory_kb = int(run["memory_kb"])
                except (ValueError, TypeError):
                    memory_kb = None
            conn.execute(
                "INSERT OR REPLACE INTO judging_runs (judging_id, testcase_id, runresult, runtime, memory_kb,"
                " output_error, output_system, output_diff, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (jid, tcid, runresult, runtime, memory_kb,
                 _b64decode(run.get("output_error"))[:65536],
                 _b64decode(run.get("output_system"))[:65536],
                 _b64decode(run.get("output_diff"))[:65536],
                 now()),
            )
        result = judging.try_finalize(conn, j)
    if default_tcid is not None:
        # DOMjudge 9.0 expects a falsy body ("0") when no more testcases are needed (lazy eval)
        return 0 if result is not None else 1
    return {"judging_valid": True, "finished": result is not None, "result": result}


@router.post("/judgehosts/internal-error")
async def internal_error(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    form = await _form(request)
    description = form.get("description", "internal error")
    log = _b64decode(form.get("judgehostlog"))
    judgingid = form.get("judgingid")
    judgetaskid = form.get("judgetaskid")
    disabled_raw = form.get("disabled", "")
    hostname = (form.get("hostname") or "").strip() or None
    if not hostname and disabled_raw:
        try:
            disabled = json.loads(disabled_raw)
            if isinstance(disabled, dict):
                hostname = disabled.get("hostname")
        except json.JSONDecodeError:
            pass
    with transaction(conn):
        j = None
        if judgetaskid and judgetaskid.isdigit():
            jt = conn.execute("SELECT judging_id FROM judgetasks WHERE id = ?", (int(judgetaskid),)).fetchone()
            if jt is not None:
                j = conn.execute("SELECT * FROM judgings WHERE id = ?", (jt["judging_id"],)).fetchone()
        if j is None and judgingid and judgingid.isdigit():
            j = conn.execute("SELECT * FROM judgings WHERE id = ?", (int(judgingid),)).fetchone()
        if j is None and hostname:
            j = conn.execute(
                "SELECT * FROM judgings WHERE judgehost = ? AND valid = 1 AND ended_at IS NULL ORDER BY id DESC LIMIT 1",
                (hostname,),
            ).fetchone()
        if j is not None and j["valid"] and j["ended_at"] is None:
            judging.finish(conn, j, "IE", error=f"{description}\n\n{log}"[:65536])
    return 0


# --------------------------------------------------------------------------- files


@router.get("/executables/{execid}")
def get_executable(execid: str, conn: sqlite3.Connection = Depends(get_db)):
    res = executables.get_executable(execid, conn=conn)
    if res is None:
        raise HTTPException(404, f"executable '{execid}' not found")
    data, _ = res
    return JSONResponse(base64.b64encode(data).decode("ascii"))


@router.get("/testcases/{testcaseid}/file/{kind}")
def testcase_file(testcaseid: int, kind: str, conn: sqlite3.Connection = Depends(get_db)):
    if kind not in ("input", "output"):
        raise HTTPException(404, "kind must be input or output")
    tc = conn.execute("SELECT * FROM testcases WHERE id = ?", (testcaseid,)).fetchone()
    if tc is None:
        raise HTTPException(404, "testcase not found")
    data = testcases.read(tc["problem_id"], tc["id"], kind)
    return JSONResponse(base64.b64encode(data).decode("ascii"))


@router.post("/contests/{cid}/problems")
async def import_contest_problem(cid: str, request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """DOMjudge-compatible problem package (.zip) import endpoint (requires separate OJ_ADMIN_API_TOKEN)."""
    expected_token = config.admin_api_token()
    if not expected_token:
        raise HTTPException(403, "API problem import is disabled (set OJ_ADMIN_API_TOKEN to enable)")
    provided_token = (request.headers.get("x-admin-token") or "").strip()
    if not provided_token or not secrets.compare_digest(provided_token.encode(), expected_token.encode()):
        ratelimit.check_rate_limit("admin_api_auth_fail", ratelimit.client_ip(request), limit=10, window_seconds=60)
        raise HTTPException(403, "invalid admin API token")

    form = await request.form()
    upload = form.get("zip") or form.get("package") or form.get("problem_zip")
    if upload is None or not hasattr(upload, "read"):
        raise HTTPException(400, "[패키지 검증] multipart 필드에 'zip' 파일이 필요합니다.")
    try:
        raw_zip = await upload.read(config.MAX_ZIP_UPLOAD_BYTES + 1)
    finally:
        if hasattr(upload, "close"):
            await upload.close()
    category = str(form.get("category") or "OFFICIAL").strip().upper()
    is_public = str(form.get("is_public") or "1").strip().lower() not in ("0", "false", "no")
    raw_pid = str(form.get("problem") or form.get("problem_id") or "").strip()
    pid_override = int(raw_pid) if raw_pid.isdigit() else None
    try:
        res = problem_package.import_package(
            conn,
            raw_zip,
            category=category,
            is_public=is_public,
            problem_id=pid_override,
        )
    except problem_package.PackageImportError as e:
        return JSONResponse({"code": 400, "stage": e.stage, "message": str(e)}, status_code=400)
    return {
        "problem_id": res["problem_id"],
        "title": res["title"],
        "category": res["category"],
        "is_special_judge": res["is_special_judge"],
        "compare_script_id": res["compare_script_id"],
        "sample_count": res["sample_count"],
        "secret_count": res["secret_count"],
        "messages": res["warnings"],
    }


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
