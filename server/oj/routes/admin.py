"""Admin pages: problems, testcases, users, judgehosts, rejudge."""

from __future__ import annotations

import io
import re
import sqlite3
import zipfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response

from .. import assets, config, judging, problem_package, testcases
from ..db import get_db, next_problem_id, now, transaction
from ..security import flash, require_admin, verify_csrf
from ..templating import render

router = APIRouter(prefix="/admin", dependencies=[Depends(verify_csrf)])

PROBLEM_FIELDS = ("title", "source", "author", "description", "input_spec", "output_spec", "hint")


def _normalize_authors(raw: str) -> str:
    names: list[str] = []
    seen: set[str] = set()
    for part in (raw or "").split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            names.append(cleaned)
    return ", ".join(names)


def _all_usernames(conn: sqlite3.Connection) -> list[str]:
    return [r["username"] for r in conn.execute("SELECT username FROM users ORDER BY username COLLATE NOCASE")]


def _get_problem(conn: sqlite3.Connection, problem_id: int) -> sqlite3.Row:
    p = conn.execute("SELECT * FROM problems WHERE id = ?", (problem_id,)).fetchone()
    if p is None:
        raise HTTPException(404, "문제를 찾을 수 없습니다.")
    return p


@router.get("")
def dashboard(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    problems = conn.execute(
        "SELECT p.id, p.title, p.source, p.is_public, p.is_preparing, p.category, p.is_special_judge,"
        " p.time_limit_ms, p.memory_limit_mb,"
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


def _detect_validator_lang(filename: str, text: str, fallback: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in (".cpp", ".cc", ".cxx"):
        return "cpp17"
    if ext == ".py":
        return "python3"
    if ext == ".sh":
        return "sh"
    first_line = text.lstrip().splitlines()[0] if text.strip() else ""
    if first_line.startswith("#!") and "python" in first_line:
        return "python3"
    if first_line.startswith("#!") and ("/sh" in first_line or "bash" in first_line):
        return "sh"
    return fallback if fallback in config.VALIDATOR_LANGS else "python3"


def _extract_validator_from_zip(raw: bytes, fallback_lang: str) -> tuple[str | None, str, str, str | None]:
    """Return (code, lang, filename, error) from an uploaded DOMjudge output_validator ZIP."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        return None, fallback_lang, "", "올바른 ZIP 파일이 아닙니다."

    candidates: list[tuple[int, str, zipfile.ZipInfo]] = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        path_norm = info.filename.replace("\\", "/")
        parts = [p for p in path_norm.split("/") if p]
        if not parts or any(p == ".." or "\x00" in p for p in parts) or "__MACOSX" in parts:
            continue
        if info.file_size > config.MAX_VALIDATOR_BYTES:
            return None, fallback_lang, "", f"validator 파일 크기는 최대 {config.MAX_VALIDATOR_BYTES // 1024}KB 입니다."
        name = parts[-1]
        ext = Path(name).suffix.lower()
        if name == "run":
            candidates.append((0, name, info))
        elif ext in (".py", ".cpp", ".cc", ".cxx", ".sh"):
            candidates.append((1, name, info))
    if not candidates:
        return None, fallback_lang, "", "ZIP 안에서 validator 파일(run, .py, .cpp, .sh)을 찾지 못했습니다."
    candidates.sort(key=lambda x: (x[0], x[1]))
    _, name, info = candidates[0]
    try:
        data = problem_package.read_zip_member_bounded(zf, info, max_file_bytes=config.MAX_VALIDATOR_BYTES)
    except ValueError:
        return None, fallback_lang, "", f"validator 파일 크기는 최대 {config.MAX_VALIDATOR_BYTES // 1024}KB 입니다."
    except (zipfile.BadZipFile, RuntimeError):
        return None, fallback_lang, "", "손상되었거나 암호화된 ZIP 파일입니다."
    if b"\x00" in data:
        return None, fallback_lang, "", "텍스트 형태의 validator 소스/스크립트만 업로드할 수 있습니다."
    code = data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    lang = _detect_validator_lang(name, code, fallback_lang)
    return code, lang, name, None


async def _problem_form_values(form, existing: sqlite3.Row | None = None) -> tuple[dict, str | None]:
    values = {k: (form.get(k) or "").replace("\r\n", "\n") for k in PROBLEM_FIELDS}
    values["title"] = values["title"].strip()
    values["source"] = values["source"].strip()
    values["author"] = _normalize_authors(values["author"])
    values["is_public"] = 1 if form.get("is_public") else 0
    values["is_preparing"] = 1 if form.get("is_preparing") else 0
    category = (form.get("category") or "OFFICIAL").strip().upper()
    values["category"] = category if category in config.PROBLEM_CATEGORIES else "OFFICIAL"
    values["is_special_judge"] = 1 if str(form.get("is_special_judge") or "0") in ("1", "true", "on") else 0
    values["is_interactive"] = 1 if (values["is_special_judge"] and form.get("is_interactive")) else 0
    vlang = (form.get("validator_lang") or "python3").strip()
    values["validator_lang"] = vlang if vlang in config.VALIDATOR_LANGS else "python3"
    values["validator_code"] = (form.get("validator_code") or "").replace("\r\n", "\n").replace("\r", "\n")
    values["validator_filename"] = existing["validator_filename"] if existing is not None else ""
    existing_bundle = existing["validator_files_json"] if existing is not None else ""
    existing_code = existing["validator_code"] if existing is not None else ""
    # Keep multi-file bundle unless validator_code was modified or a new file was uploaded
    values["validator_files_json"] = existing_bundle if (existing_bundle and values["validator_code"] == existing_code) else ""

    existing_pdf = (existing["statement_pdf"] or "") if (existing is not None and "statement_pdf" in existing.keys()) else ""
    values["statement_pdf"] = existing_pdf
    values["prefer_pdf"] = 1 if form.get("prefer_pdf") else 0
    values["_pdf_upload_bytes"] = None
    values["_pdf_upload_name"] = ""
    values["_pdf_remove"] = bool(form.get("remove_statement_pdf"))
    if values["_pdf_remove"]:
        values["statement_pdf"] = ""

    error = None
    pdf_upload = form.get("statement_pdf_file")
    if pdf_upload is not None and hasattr(pdf_upload, "filename") and pdf_upload.filename:
        raw_pdf = await pdf_upload.read(assets.MAX_ASSET_BYTES + 1)
        if len(raw_pdf) > assets.MAX_ASSET_BYTES:
            return values, f"PDF 지문 파일은 최대 {assets.MAX_ASSET_BYTES // (1024 * 1024)}MB 까지 업로드할 수 있습니다."
        if not raw_pdf.startswith(b"%PDF-"):
            return values, "올바른 PDF 파일(%PDF-)만 업로드할 수 있습니다."
        safe_pdf = assets.sanitize_filename(Path(pdf_upload.filename).name)
        if not safe_pdf or not safe_pdf.lower().endswith(".pdf"):
            safe_pdf = "statement.pdf"
        values["_pdf_upload_bytes"] = raw_pdf
        values["_pdf_upload_name"] = safe_pdf
        values["statement_pdf"] = safe_pdf
        values["_pdf_remove"] = False
        # Auto-enable PDF display when uploading a PDF if markdown description is empty
        if not values["description"].strip() and not form.get("prefer_pdf"):
            values["prefer_pdf"] = 1

    if not values["statement_pdf"]:
        values["prefer_pdf"] = 0
    upload = form.get("validator_file")
    if upload is not None and hasattr(upload, "filename") and upload.filename:
        raw = await upload.read(config.MAX_VALIDATOR_BYTES + 1)
        if len(raw) > config.MAX_VALIDATOR_BYTES:
            return values, f"validator 파일은 최대 {config.MAX_VALIDATOR_BYTES // 1024}KB 까지 업로드할 수 있습니다."
        fname = Path(upload.filename).name
        if fname.lower().endswith(".zip"):
            code, lang, inner_name, zip_err = _extract_validator_from_zip(raw, values["validator_lang"])
            if zip_err:
                return values, zip_err
            values["validator_code"] = code or ""
            values["validator_lang"] = lang
            values["validator_filename"] = f"{fname} ({inner_name})"
            values["validator_files_json"] = ""
        else:
            if b"\x00" in raw:
                return values, "바이너리 파일은 업로드할 수 없습니다. Python, C++ 또는 Shell 스크립트를 업로드해 주세요."
            code = raw.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
            values["validator_code"] = code
            values["validator_lang"] = _detect_validator_lang(fname, code, values["validator_lang"])
            values["validator_filename"] = fname
            values["validator_files_json"] = ""

    try:
        tl = float(form.get("time_limit") or 1)
        values["time_limit_ms"] = int(round(tl * 1000))
        values["memory_limit_mb"] = int(form.get("memory_limit") or 256)
        raw_pass_limit = (form.get("pass_limit") or "").strip()
        values["pass_limit"] = int(raw_pass_limit) if raw_pass_limit else 1
    except ValueError:
        return values, "시간/메모리/패스 제한 값이 올바르지 않습니다."
    if not values["is_special_judge"]:
        values["pass_limit"] = 1
    if not values["title"]:
        error = "제목을 입력해 주세요."
    elif not (100 <= values["time_limit_ms"] <= 60000):
        error = "시간 제한은 0.1초 ~ 60초 사이여야 합니다."
    elif not (16 <= values["memory_limit_mb"] <= 4096):
        error = "메모리 제한은 16MB ~ 4096MB 사이여야 합니다."
    elif not (1 <= values["pass_limit"] <= 100):
        error = "패스 수 제한은 1 ~ 100 사이여야 합니다."
    elif values["is_special_judge"] and not values["validator_code"].strip() and not values["validator_files_json"]:
        error = "스페셜 저지를 사용하려면 output_validator 코드를 입력하거나 파일을 업로드해 주세요."
    elif len(values["validator_code"].encode("utf-8")) > config.MAX_VALIDATOR_BYTES:
        error = f"validator 코드는 최대 {config.MAX_VALIDATOR_BYTES // 1024}KB 까지 입력할 수 있습니다."
    return values, error


def _wants_json(request: Request) -> bool:
    accept = (request.headers.get("accept") or "").lower()
    return "application/json" in accept and "text/html" not in accept


@router.get("/problems/import")
def import_problem_form(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    return render(
        request,
        conn,
        "admin/problem_import.html",
        next_id=next_problem_id(conn),
        usernames=_all_usernames(conn),
        form_data={
            "id": "",
            "source": "",
            "author": "",
            "category": "OFFICIAL",
            "is_public": True,
            "is_preparing": False,
            "prefer_pdf": True,
        },
        contest_result=None,
    )


@router.post("/problems/import")
async def import_problem_package(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    wants_json = _wants_json(request)
    form = await request.form()
    pid_raw = str(form.get("id") or "").strip()
    source_override = str(form.get("source") or "").strip()
    author_override = _normalize_authors(str(form.get("author") or ""))
    category = str(form.get("category") or "OFFICIAL").strip().upper()
    is_public = bool(form.get("is_public"))
    is_preparing = bool(form.get("is_preparing"))
    prefer_pdf = bool(form.get("prefer_pdf"))
    form_data = {
        "id": pid_raw,
        "source": source_override,
        "author": author_override,
        "category": category,
        "is_public": is_public,
        "is_preparing": is_preparing,
        "prefer_pdf": prefer_pdf,
    }

    upload = form.get("package")
    if upload is None or not hasattr(upload, "filename") or not upload.filename:
        msg = "업로드할 ICPC/DOMjudge 문제 또는 콘테스트 패키지(.zip) 파일을 선택해 주세요."
        if wants_json:
            return JSONResponse(
                {
                    "stage": "패키지 검증",
                    "message": msg,
                    "imported": [],
                    "failed": [{"id": "", "label": "", "stage": "패키지 검증", "message": msg}],
                    "warnings": [],
                },
                status_code=400,
            )
        flash(request, f"[패키지 검증] {msg}", "error")
        return render(
            request,
            conn,
            "admin/problem_import.html",
            next_id=next_problem_id(conn),
            usernames=_all_usernames(conn),
            form_data=form_data,
            contest_result=None,
        )

    max_read = max(config.MAX_ZIP_UPLOAD_BYTES, config.MAX_CONTEST_ZIP_UPLOAD_BYTES)
    try:
        raw_zip = await upload.read(max_read + 1)
    finally:
        await upload.close()

    if problem_package.is_contest_package_zip(raw_zip):
        try:
            res = problem_package.import_contest_package(
                conn,
                raw_zip,
                category=category,
                is_public=is_public,
                is_preparing=is_preparing,
                source_override=source_override,
                author_override=author_override,
                stop_on_error=False,
                filename=upload.filename or "",
                prefer_pdf=prefer_pdf,
            )
        except problem_package.PackageImportError as e:
            if wants_json:
                return JSONResponse(
                    {
                        "stage": e.stage,
                        "message": e.message,
                        "imported": [],
                        "failed": [{"id": "", "label": "", "stage": e.stage, "message": e.message}],
                        "warnings": [],
                    },
                    status_code=400,
                )
            flash(request, str(e), "error")
            return render(
                request,
                conn,
                "admin/problem_import.html",
                next_id=next_problem_id(conn),
                usernames=_all_usernames(conn),
                form_data=form_data,
                contest_result=None,
            )

        if pid_raw:
            res["warnings"].append("콘테스트 일괄 임포트에서는 문제 번호 지정이 무시되며 순차적으로 자동 부여됩니다.")

        if wants_json:
            return JSONResponse({"mode": "contest", **res})

        ok_cnt = len(res["imported"])
        fail_cnt = len(res["failed"])
        if ok_cnt > 0 and fail_cnt == 0:
            flash(request, f"콘테스트 패키지에서 문제 {ok_cnt}개를 모두 등록했습니다.", "success")
        elif ok_cnt > 0 and fail_cnt > 0:
            flash(request, f"콘테스트 패키지 일괄 임포트 완료: 성공 {ok_cnt}개, 실패 {fail_cnt}개", "info")
        else:
            flash(request, f"콘테스트 패키지에서 등록에 성공한 문제가 없습니다. (실패 {fail_cnt}개)", "error")

        return render(
            request,
            conn,
            "admin/problem_import.html",
            next_id=next_problem_id(conn),
            usernames=_all_usernames(conn),
            form_data=form_data,
            contest_result=res,
        )

    pid_override: int | None = None
    if pid_raw:
        if not pid_raw.isdigit():
            msg = "문제 번호는 양의 정수만 입력할 수 있습니다."
            if wants_json:
                return JSONResponse(
                    {
                        "stage": "메타데이터 파싱",
                        "message": msg,
                        "imported": [],
                        "failed": [{"id": "", "label": "", "stage": "메타데이터 파싱", "message": msg}],
                        "warnings": [],
                    },
                    status_code=400,
                )
            flash(request, f"[메타데이터 파싱] {msg}", "error")
            return render(
                request,
                conn,
                "admin/problem_import.html",
                next_id=next_problem_id(conn),
                usernames=_all_usernames(conn),
                form_data=form_data,
                contest_result=None,
            )
        pid_override = int(pid_raw)

    try:
        res = problem_package.import_package(
            conn,
            raw_zip,
            category=category,
            is_public=is_public,
            is_preparing=is_preparing,
            problem_id=pid_override,
            source_override=source_override,
            author_override=author_override,
            prefer_pdf=prefer_pdf,
        )
    except problem_package.PackageImportError as e:
        if wants_json:
            return JSONResponse(
                {
                    "stage": e.stage,
                    "message": e.message,
                    "imported": [],
                    "failed": [{"id": "", "label": "", "stage": e.stage, "message": e.message}],
                    "warnings": [],
                },
                status_code=400,
            )
        flash(request, str(e), "error")
        return render(
            request,
            conn,
            "admin/problem_import.html",
            next_id=next_problem_id(conn),
            usernames=_all_usernames(conn),
            form_data=form_data,
            contest_result=None,
        )

    if wants_json:
        return JSONResponse(
            {
                "mode": "single",
                "imported": [res],
                "failed": [],
                "warnings": res["warnings"],
                **res,
            }
        )

    cat_label = config.PROBLEM_CATEGORIES[res["category"]]["label"]
    spj_note = f", 스페셜 저지({res['compare_script_id']})" if res["is_special_judge"] else ""
    src_note = f", 출처: {res['source']}" if res.get("source") else ""
    flash(
        request,
        f"{res['problem_id']}번 문제 '{res['title']}'을(를) 패키지에서 등록했습니다. "
        f"(구분: {cat_label}, 예제 {res['sample_count']}개 · 비공개 {res['secret_count']}개{spj_note}{src_note})",
        "success",
    )
    for w in res["warnings"]:
        flash(request, w, "info")
    return RedirectResponse(f"/admin/problems/{res['problem_id']}/edit", status_code=303)


@router.get("/problems/new")
def new_problem_form(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    p = {
        "id": "", "title": "", "source": "", "author": "", "description": "", "input_spec": "", "output_spec": "",
        "hint": "", "time_limit_ms": 1000, "memory_limit_mb": 256, "is_public": 1, "is_preparing": 0,
        "category": "OFFICIAL", "is_special_judge": 0, "is_interactive": 0, "pass_limit": 1,
        "validator_lang": "python3", "validator_code": "", "validator_filename": "",
        "statement_pdf": "", "prefer_pdf": 0,
    }
    return render(request, conn, "admin/problem_form.html", p=p, is_new=True,
                  next_id=next_problem_id(conn), usernames=_all_usernames(conn))


@router.post("/problems/new")
async def create_problem(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    form = await request.form()
    values, error = await _problem_form_values(form)
    pid_raw = (form.get("id") or "").strip()
    with transaction(conn):
        pid = int(pid_raw) if pid_raw.isdigit() else next_problem_id(conn)
        if not error and conn.execute("SELECT 1 FROM problems WHERE id = ?", (pid,)).fetchone():
            error = f"{pid}번 문제가 이미 존재합니다."
        if not error:
            if values["_pdf_upload_bytes"] is not None:
                values["statement_pdf"] = assets.save_asset(pid, values["_pdf_upload_name"], values["_pdf_upload_bytes"])
            ts = now()
            conn.execute(
                "INSERT INTO problems (id, title, source, author, description, input_spec, output_spec, hint,"
                " time_limit_ms, memory_limit_mb, is_public, is_preparing, category, is_special_judge, is_interactive, pass_limit,"
                " validator_lang, validator_code, validator_filename, statement_pdf, prefer_pdf, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (pid, values["title"], values["source"], values["author"], values["description"], values["input_spec"],
                 values["output_spec"], values["hint"], values["time_limit_ms"], values["memory_limit_mb"],
                 values["is_public"], values["is_preparing"], values["category"], values["is_special_judge"], values["is_interactive"],
                 values["pass_limit"], values["validator_lang"], values["validator_code"],
                 values["validator_filename"], values["statement_pdf"], values["prefer_pdf"], ts, ts),
            )
    if error:
        flash(request, error, "error")
        values["id"] = pid_raw
        return render(request, conn, "admin/problem_form.html", p=values, is_new=True,
                      next_id=next_problem_id(conn), usernames=_all_usernames(conn))
    flash(request, f"{pid}번 문제가 등록되었습니다. 테스트케이스를 추가해 주세요.", "success")
    return RedirectResponse(f"/admin/problems/{pid}/testcases", status_code=303)


@router.get("/problems/{problem_id}/edit")
def edit_problem_form(request: Request, problem_id: int, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    p = _get_problem(conn, problem_id)
    return render(request, conn, "admin/problem_form.html", p=p, is_new=False, usernames=_all_usernames(conn))


@router.post("/problems/{problem_id}/edit")
async def edit_problem(request: Request, problem_id: int, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    existing = _get_problem(conn, problem_id)
    form = await request.form()
    values, error = await _problem_form_values(form, existing=existing)
    if error:
        flash(request, error, "error")
        values["id"] = problem_id
        return render(request, conn, "admin/problem_form.html", p=values, is_new=False, usernames=_all_usernames(conn))
    old_pdf = (existing["statement_pdf"] or "") if "statement_pdf" in existing.keys() else ""
    if values["_pdf_upload_bytes"] is not None:
        saved_pdf = assets.save_asset(problem_id, values["_pdf_upload_name"], values["_pdf_upload_bytes"])
        if old_pdf and old_pdf != saved_pdf:
            old_path = assets.asset_path(problem_id, old_pdf)
            if old_path is not None:
                old_path.unlink(missing_ok=True)
        values["statement_pdf"] = saved_pdf
    elif values["_pdf_remove"] and old_pdf:
        old_path = assets.asset_path(problem_id, old_pdf)
        if old_path is not None:
            old_path.unlink(missing_ok=True)
        values["statement_pdf"] = ""
        values["prefer_pdf"] = 0
    conn.execute(
        "UPDATE problems SET title=?, source=?, author=?, description=?, input_spec=?, output_spec=?, hint=?,"
        " time_limit_ms=?, memory_limit_mb=?, is_public=?, is_preparing=?, category=?, is_special_judge=?, is_interactive=?, pass_limit=?,"
        " validator_lang=?, validator_code=?, validator_filename=?, validator_files_json=?,"
        " statement_pdf=?, prefer_pdf=?, updated_at=? WHERE id=?",
        (values["title"], values["source"], values["author"], values["description"], values["input_spec"], values["output_spec"],
         values["hint"], values["time_limit_ms"], values["memory_limit_mb"], values["is_public"], values["is_preparing"],
         values["category"], values["is_special_judge"], values["is_interactive"], values["pass_limit"],
         values["validator_lang"], values["validator_code"], values["validator_filename"],
         values["validator_files_json"], values["statement_pdf"], values["prefer_pdf"], now(), problem_id),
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
    assets.delete_problem_assets(problem_id)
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
    try:
        data = await archive.read(config.MAX_ZIP_UPLOAD_BYTES + 1)
    finally:
        await archive.close()
    if len(data) > config.MAX_ZIP_UPLOAD_BYTES:
        flash(request, f"ZIP 파일은 최대 {config.MAX_ZIP_UPLOAD_BYTES // (1024 * 1024)}MB 까지 업로드할 수 있습니다.", "error")
        return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        flash(request, "올바른 ZIP 파일이 아닙니다.", "error")
        return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)

    inputs: dict[str, bytes] = {}
    outputs: dict[str, bytes] = {}
    counters = {"uncompressed": 0}
    file_count = 0
    for info in zf.infolist():
        if info.is_dir():
            continue
        file_count += 1
        if file_count > config.MAX_ZIP_FILES:
            flash(request, f"ZIP 내 파일은 최대 {config.MAX_ZIP_FILES}개까지 허용됩니다.", "error")
            return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)
        raw_name = info.filename.replace("\\", "/")
        if "\x00" in raw_name or ".." in raw_name.split("/"):
            continue
        name = raw_name.rsplit("/", 1)[-1]
        if "." not in name:
            continue
        stem, ext = name.rsplit(".", 1)
        ext = ext.lower()
        if ext not in ("in", "out", "ans"):
            continue
        try:
            content = problem_package.read_zip_member_bounded(
                zf,
                info,
                max_file_bytes=config.MAX_TESTCASE_FILE_BYTES,
                max_total_bytes=config.MAX_ZIP_UNCOMPRESSED_BYTES,
                counters=counters,
            )
        except (zipfile.BadZipFile, RuntimeError):
            flash(request, "손상되었거나 암호화된 ZIP 파일입니다.", "error")
            return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)
        except ValueError as e:
            if str(e) == "file_limit":
                flash(
                    request,
                    f"개별 테스트케이스 파일은 최대 {config.MAX_TESTCASE_FILE_BYTES // (1024 * 1024)}MB 까지 허용됩니다.",
                    "error",
                )
            else:
                flash(
                    request,
                    f"압축 해제 총 크기가 {config.MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)}MB 를 초과합니다.",
                    "error",
                )
            return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)
        if ext == "in":
            inputs[stem] = content
        elif ext in ("out", "ans"):
            outputs[stem] = content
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
            testcases.add_testcase(conn, problem_id, inputs[stem], outputs[stem],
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


@router.post("/requeue-judging")
def requeue_judging(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    require_admin(request, conn)
    n = judging.rejudge_submissions(conn, "result = 'JG'", ())
    flash(request, f"채점 중(JG) 상태 제출 {n}개를 대기열(PD)로 되돌렸습니다.", "success")
    return RedirectResponse("/admin", status_code=303)
