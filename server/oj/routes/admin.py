"""Admin pages: problems, testcases, users, judgehosts, rejudge."""

from __future__ import annotations

import io
import re
import sqlite3
import zipfile

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response

from .. import config, judging, testcases
from ..db import get_db, next_problem_id, now, transaction
from ..security import flash, require_admin, verify_csrf
from ..templating import render

router = APIRouter(prefix="/admin", dependencies=[Depends(verify_csrf)])

PROBLEM_FIELDS = ("title", "source", "description", "input_spec", "output_spec", "hint")


def _get_problem(conn: sqlite3.Connection, problem_id: int) -> sqlite3.Row:
    p = conn.execute("SELECT * FROM problems WHERE id = ?", (problem_id,)).fetchone()
    if p is None:
        raise HTTPException(404, "문제를 찾을 수 없습니다.")
    return p


@router.get("")
def dashboard(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    problems = conn.execute(
        "SELECT p.id, p.title, p.source, p.is_public, p.time_limit_ms, p.memory_limit_mb,"
        " (SELECT COUNT(*) FROM testcases t WHERE t.problem_id = p.id) AS tc_count,"
        " (SELECT COUNT(*) FROM testcases t WHERE t.problem_id = p.id AND t.is_sample = 1) AS sample_count"
        " FROM problems p ORDER BY p.id"
    ).fetchall()
    judgehosts = conn.execute("SELECT * FROM judgehosts ORDER BY hostname").fetchall()
    queue = conn.execute(
        "SELECT SUM(result = 'PD') AS pending, SUM(result = 'JG') AS judging, SUM(result = 'IE') AS errors FROM submissions"
    ).fetchone()
    return render(request, conn, "admin/dashboard.html", problems=problems, judgehosts=judgehosts, queue=queue)


# --------------------------------------------------------------------------- problems


def _problem_form_values(form) -> tuple[dict, str | None]:
    values = {k: (form.get(k) or "").replace("\r\n", "\n") for k in PROBLEM_FIELDS}
    values["title"] = values["title"].strip()
    values["source"] = values["source"].strip()
    values["is_public"] = 1 if form.get("is_public") else 0
    error = None
    try:
        tl = float(form.get("time_limit") or 1)
        values["time_limit_ms"] = int(round(tl * 1000))
        values["memory_limit_mb"] = int(form.get("memory_limit") or 256)
    except ValueError:
        return values, "시간/메모리 제한 값이 올바르지 않습니다."
    if not values["title"]:
        error = "제목을 입력해 주세요."
    elif not (100 <= values["time_limit_ms"] <= 60000):
        error = "시간 제한은 0.1초 ~ 60초 사이여야 합니다."
    elif not (16 <= values["memory_limit_mb"] <= 4096):
        error = "메모리 제한은 16MB ~ 4096MB 사이여야 합니다."
    return values, error


@router.get("/problems/new")
def new_problem_form(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    p = {"id": "", "title": "", "source": "", "description": "", "input_spec": "", "output_spec": "",
         "hint": "", "time_limit_ms": 1000, "memory_limit_mb": 256, "is_public": 1}
    return render(request, conn, "admin/problem_form.html", p=p, is_new=True,
                  next_id=next_problem_id(conn))


@router.post("/problems/new")
async def create_problem(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    form = await request.form()
    values, error = _problem_form_values(form)
    pid_raw = (form.get("id") or "").strip()
    with transaction(conn):
        pid = int(pid_raw) if pid_raw.isdigit() else next_problem_id(conn)
        if not error and conn.execute("SELECT 1 FROM problems WHERE id = ?", (pid,)).fetchone():
            error = f"{pid}번 문제가 이미 존재합니다."
        if not error:
            ts = now()
            conn.execute(
                "INSERT INTO problems (id, title, source, description, input_spec, output_spec, hint,"
                " time_limit_ms, memory_limit_mb, is_public, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (pid, values["title"], values["source"], values["description"], values["input_spec"],
                 values["output_spec"], values["hint"], values["time_limit_ms"], values["memory_limit_mb"],
                 values["is_public"], ts, ts),
            )
    if error:
        flash(request, error, "error")
        values["id"] = pid_raw
        return render(request, conn, "admin/problem_form.html", p=values, is_new=True,
                      next_id=next_problem_id(conn))
    flash(request, f"{pid}번 문제가 등록되었습니다. 테스트케이스를 추가해 주세요.", "success")
    return RedirectResponse(f"/admin/problems/{pid}/testcases", status_code=303)


@router.get("/problems/{problem_id}/edit")
def edit_problem_form(request: Request, problem_id: int, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    p = _get_problem(conn, problem_id)
    return render(request, conn, "admin/problem_form.html", p=p, is_new=False)


@router.post("/problems/{problem_id}/edit")
async def edit_problem(request: Request, problem_id: int, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    _get_problem(conn, problem_id)
    form = await request.form()
    values, error = _problem_form_values(form)
    if error:
        flash(request, error, "error")
        values["id"] = problem_id
        return render(request, conn, "admin/problem_form.html", p=values, is_new=False)
    conn.execute(
        "UPDATE problems SET title=?, source=?, description=?, input_spec=?, output_spec=?, hint=?,"
        " time_limit_ms=?, memory_limit_mb=?, is_public=?, updated_at=? WHERE id=?",
        (values["title"], values["source"], values["description"], values["input_spec"], values["output_spec"],
         values["hint"], values["time_limit_ms"], values["memory_limit_mb"], values["is_public"], now(), problem_id),
    )
    flash(request, "저장되었습니다.", "success")
    return RedirectResponse(f"/admin/problems/{problem_id}/edit", status_code=303)


@router.post("/problems/{problem_id}/delete")
def delete_problem(request: Request, problem_id: int, confirm: str = Form(""),
                   conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    _get_problem(conn, problem_id)
    if confirm != str(problem_id):
        flash(request, "삭제하려면 문제 번호를 정확히 입력해 주세요.", "error")
        return RedirectResponse(f"/admin/problems/{problem_id}/edit", status_code=303)
    with transaction(conn):
        conn.execute("DELETE FROM problems WHERE id = ?", (problem_id,))
    testcases.delete_problem_files(problem_id)
    flash(request, f"{problem_id}번 문제를 삭제했습니다.", "success")
    return RedirectResponse("/admin", status_code=303)


@router.post("/problems/{problem_id}/rejudge")
def rejudge_problem(request: Request, problem_id: int, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    n = judging.rejudge_submissions(conn, "problem_id = ?", (problem_id,))
    flash(request, f"{problem_id}번 문제의 제출 {n}개를 재채점합니다.", "success")
    return RedirectResponse(f"/submissions?problem_id={problem_id}", status_code=303)


@router.post("/submissions/{submission_id}/rejudge")
def rejudge_submission(request: Request, submission_id: int, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    judging.rejudge_submissions(conn, "id = ?", (submission_id,))
    flash(request, f"{submission_id}번 제출을 재채점합니다.", "success")
    return RedirectResponse(f"/submissions/{submission_id}", status_code=303)


# --------------------------------------------------------------------------- testcases


@router.get("/problems/{problem_id}/testcases")
def testcase_list(request: Request, problem_id: int, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    p = _get_problem(conn, problem_id)
    rows = conn.execute("SELECT * FROM testcases WHERE problem_id = ? ORDER BY rank, id", (problem_id,)).fetchall()
    tcs = []
    for t in rows:
        inp = testcases.read(problem_id, t["id"], "input")[:200].decode("utf-8", "replace")
        out = testcases.read(problem_id, t["id"], "output")[:200].decode("utf-8", "replace")
        tcs.append(dict(t, input_preview=inp, output_preview=out))
    return render(request, conn, "admin/testcases.html", p=p, tcs=tcs)


@router.post("/problems/{problem_id}/testcases")
async def add_testcase(request: Request, problem_id: int, input_text: str = Form(""), output_text: str = Form(""),
                       is_sample: str = Form(""), input_file: UploadFile | None = File(None),
                       output_file: UploadFile | None = File(None), conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    _get_problem(conn, problem_id)
    inp = input_text.encode("utf-8")
    out = output_text.encode("utf-8")
    if input_file is not None and input_file.filename:
        inp = await input_file.read(config.MAX_TESTCASE_FILE_BYTES + 1)
        if len(inp) > config.MAX_TESTCASE_FILE_BYTES:
            flash(request, f"입력 파일은 최대 {config.MAX_TESTCASE_FILE_BYTES // (1024 * 1024)}MB 까지 업로드할 수 있습니다.", "error")
            return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)
    if output_file is not None and output_file.filename:
        out = await output_file.read(config.MAX_TESTCASE_FILE_BYTES + 1)
        if len(out) > config.MAX_TESTCASE_FILE_BYTES:
            flash(request, f"출력 파일은 최대 {config.MAX_TESTCASE_FILE_BYTES // (1024 * 1024)}MB 까지 업로드할 수 있습니다.", "error")
            return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)
    if not inp.strip() and not out.strip():
        flash(request, "입력 또는 출력 데이터가 비어 있습니다.", "error")
        return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)
    with transaction(conn):
        tid = testcases.add_testcase(conn, problem_id, inp, out, bool(is_sample))
    flash(request, f"테스트케이스 #{tid} 를 추가했습니다.", "success")
    return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)


def _natural_key(name: str):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", name)]


@router.post("/problems/{problem_id}/testcases/zip")
async def upload_testcase_zip(request: Request, problem_id: int, archive: UploadFile = File(...),
                              replace: str = Form(""), sample_count: int = Form(0),
                              conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    _get_problem(conn, problem_id)
    data = await archive.read(config.MAX_ZIP_UPLOAD_BYTES + 1)
    if len(data) > config.MAX_ZIP_UPLOAD_BYTES:
        flash(request, f"ZIP 파일은 최대 {config.MAX_ZIP_UPLOAD_BYTES // (1024 * 1024)}MB 까지 업로드할 수 있습니다.", "error")
        return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        flash(request, "올바른 ZIP 파일이 아닙니다.", "error")
        return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)

    inputs, outputs = {}, {}
    total_uncompressed = 0
    file_count = 0
    for info in zf.infolist():
        if info.is_dir():
            continue
        file_count += 1
        if file_count > config.MAX_ZIP_FILES:
            flash(request, f"ZIP 내 파일은 최대 {config.MAX_ZIP_FILES}개까지 허용됩니다.", "error")
            return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)
        if info.file_size > config.MAX_TESTCASE_FILE_BYTES:
            flash(request, f"개별 테스트케이스 파일은 최대 {config.MAX_TESTCASE_FILE_BYTES // (1024 * 1024)}MB 까지 허용됩니다.", "error")
            return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)
        total_uncompressed += info.file_size
        if total_uncompressed > config.MAX_ZIP_UNCOMPRESSED_BYTES:
            flash(request, f"압축 해제 총 크기가 {config.MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)}MB 를 초과합니다.", "error")
            return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)
        raw_name = info.filename.replace("\\", "/")
        if "\x00" in raw_name or ".." in raw_name.split("/"):
            continue
        name = raw_name.rsplit("/", 1)[-1]
        if "." not in name:
            continue
        stem, ext = name.rsplit(".", 1)
        ext = ext.lower()
        if ext == "in":
            inputs[stem] = info
        elif ext in ("out", "ans"):
            outputs[stem] = info
    pairs = sorted((s for s in inputs if s in outputs), key=_natural_key)
    if not pairs:
        flash(request, "ZIP 안에서 이름이 같은 .in / .out(.ans) 파일 쌍을 찾지 못했습니다.", "error")
        return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)

    old = []
    with transaction(conn):
        if replace:
            old = conn.execute("SELECT * FROM testcases WHERE problem_id = ?", (problem_id,)).fetchall()
            for t in old:
                testcases.delete_testcase(conn, t)
        for i, stem in enumerate(pairs):
            testcases.add_testcase(conn, problem_id, zf.read(inputs[stem]), zf.read(outputs[stem]),
                                   is_sample=i < sample_count)
    flash(request, f"테스트케이스 {len(pairs)}개를 추가했습니다." + (f" (기존 {len(old)}개 삭제)" if replace else ""),
          "success")
    return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)


def _get_testcase(conn: sqlite3.Connection, testcase_id: int) -> sqlite3.Row:
    t = conn.execute("SELECT * FROM testcases WHERE id = ?", (testcase_id,)).fetchone()
    if t is None:
        raise HTTPException(404, "테스트케이스를 찾을 수 없습니다.")
    return t


@router.post("/testcases/{testcase_id}/delete")
def delete_testcase(request: Request, testcase_id: int, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    t = _get_testcase(conn, testcase_id)
    with transaction(conn):
        testcases.delete_testcase(conn, t)
    flash(request, f"테스트케이스 #{testcase_id} 를 삭제했습니다.", "success")
    return RedirectResponse(f"/admin/problems/{t['problem_id']}/testcases", status_code=303)


@router.post("/testcases/{testcase_id}/toggle-sample")
def toggle_sample(request: Request, testcase_id: int, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    t = _get_testcase(conn, testcase_id)
    conn.execute("UPDATE testcases SET is_sample = 1 - is_sample WHERE id = ?", (testcase_id,))
    return RedirectResponse(f"/admin/problems/{t['problem_id']}/testcases", status_code=303)


@router.post("/testcases/{testcase_id}/move")
def move_testcase(request: Request, testcase_id: int, direction: str = Form(...),
                  conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    t = _get_testcase(conn, testcase_id)
    with transaction(conn):
        rows = conn.execute("SELECT id FROM testcases WHERE problem_id = ? ORDER BY rank, id",
                            (t["problem_id"],)).fetchall()
        ids = [r["id"] for r in rows]
        i = ids.index(testcase_id)
        j = i - 1 if direction == "up" else i + 1
        if 0 <= j < len(ids):
            ids[i], ids[j] = ids[j], ids[i]
        for rank, tid in enumerate(ids, 1):
            conn.execute("UPDATE testcases SET rank = ? WHERE id = ?", (rank, tid))
    return RedirectResponse(f"/admin/problems/{t['problem_id']}/testcases", status_code=303)


@router.get("/testcases/{testcase_id}/{kind}")
def download_testcase(request: Request, testcase_id: int, kind: str, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    if kind not in ("input", "output"):
        raise HTTPException(404)
    t = _get_testcase(conn, testcase_id)
    data = testcases.read(t["problem_id"], t["id"], kind)
    ext = "in" if kind == "input" else "out"
    return Response(data, media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f'inline; filename="{t["problem_id"]}-{t["rank"]}.{ext}"'})


# --------------------------------------------------------------------------- users / judgehosts


@router.get("/users")
def users(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    rows = conn.execute(
        "SELECT u.id, u.username, u.is_admin, u.created_at,"
        " (SELECT COUNT(*) FROM submissions s WHERE s.user_id = u.id) AS submit_count,"
        " (SELECT COUNT(DISTINCT problem_id) FROM submissions s WHERE s.user_id = u.id AND s.result = 'AC') AS solved"
        " FROM users u ORDER BY u.id"
    ).fetchall()
    return render(request, conn, "admin/users.html", users=rows)


@router.post("/users/{user_id}/toggle-admin")
def toggle_admin(request: Request, user_id: int, conn: sqlite3.Connection = Depends(get_db)):
    me = require_admin(request, conn)
    if me["id"] == user_id:
        flash(request, "자기 자신의 관리자 권한은 변경할 수 없습니다.", "error")
    else:
        conn.execute("UPDATE users SET is_admin = 1 - is_admin WHERE id = ?", (user_id,))
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/judgehosts/{hostname}/toggle")
def toggle_judgehost(request: Request, hostname: str, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    conn.execute("UPDATE judgehosts SET active = 1 - active WHERE hostname = ?", (hostname,))
    return RedirectResponse("/admin", status_code=303)


@router.post("/rejudge-errors")
def rejudge_errors(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    n = judging.rejudge_submissions(conn, "result = 'IE'", ())
    flash(request, f"채점 오류 제출 {n}개를 재채점합니다.", "success")
    return RedirectResponse("/admin", status_code=303)
