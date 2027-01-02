"""Admin pages: problems, testcases, users, judgehosts, rejudge (SQLAlchemy 2.0 ORM)."""

from __future__ import annotations

import io
import json
import math
import re
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import case, distinct, func, select
from sqlalchemy.orm import Session

from .. import assets, config, judging, mailer, problem_package, ratelimit, sources as src_svc, testcases
from ..db import get_db, next_problem_id, now, transaction
from ..markdown_render import render_markdown
from ..models import Judgehost, Problem, ProblemCopyrightContact, Submission, Testcase, User
from ..security import flash, require_admin, safe_next_url, verify_csrf
from ..templating import render

router = APIRouter(prefix="/admin", dependencies=[Depends(verify_csrf)])

PROBLEM_FIELDS = ("title", "source", "source_code", "author", "description", "input_spec", "output_spec", "hint", "note")
STATEMENT_MARKDOWN_FIELDS = ("description", "input_spec", "output_spec", "hint", "note")
_IMAGE_PLACEHOLDER_RE = re.compile(r"\{\{image:([^{}\s]+)\}\}")


async def _parse_staged_images(form) -> tuple[list[tuple[str, str, bytes]], str | None]:
    raw_uploads = [
        item for item in form.getlist("statement_images")
        if hasattr(item, "filename") and item.filename
    ]
    if not raw_uploads:
        return [], None
    if len(raw_uploads) > assets.MAX_STATEMENT_IMAGES:
        return [], f"이미지는 한 번에 최대 {assets.MAX_STATEMENT_IMAGES}개까지 업로드할 수 있습니다."

    keys_raw = str(form.get("statement_image_keys") or "").strip()
    parsed_keys: list[str] = []
    if keys_raw:
        try:
            loaded = json.loads(keys_raw)
            if isinstance(loaded, list):
                parsed_keys = [str(k).strip() for k in loaded]
        except ValueError:
            parsed_keys = []

    staged: list[tuple[str, str, bytes]] = []
    for idx, upload in enumerate(raw_uploads, start=1):
        fname = Path(upload.filename).name.strip()
        if not assets.is_image_filename(fname):
            return [], f"지원하지 않는 이미지 형식입니다: {fname} (PNG, JPG, GIF, WebP, SVG만 가능)"
        try:
            data = await upload.read(assets.MAX_ASSET_BYTES + 1)
        finally:
            await upload.close()
        if not data:
            return [], f"비어 있는 이미지 파일은 업로드할 수 없습니다: {fname}"
        if len(data) > assets.MAX_ASSET_BYTES:
            return [], f"이미지 파일은 최대 {assets.MAX_ASSET_BYTES // (1024 * 1024)}MB 까지 업로드할 수 있습니다: {fname}"
        key = parsed_keys[idx - 1] if (idx - 1 < len(parsed_keys) and parsed_keys[idx - 1]) else str(idx)
        staged.append((key, fname, data))
    return staged, None


def _save_and_bind_statement_images(
    problem_id: int,
    values: dict,
    staged_images: list[tuple[str, str, bytes]],
) -> list[str]:
    if not staged_images:
        return []
    url_by_key: dict[str, str] = {}
    saved_names: list[str] = []
    for idx, (key, fname, data) in enumerate(staged_images, start=1):
        saved_name = assets.save_unique_image(problem_id, fname, data, fallback_stem=f"image_{idx}")
        saved_names.append(saved_name)
        url = f"/problems/{problem_id}/assets/{saved_name}"
        url_by_key[key] = url
        if fname and not any(ch.isspace() for ch in fname):
            url_by_key.setdefault(fname, url)

    for field in STATEMENT_MARKDOWN_FIELDS:
        text = values.get(field) or ""
        if "{{image:" in text:
            values[field] = _IMAGE_PLACEHOLDER_RE.sub(
                lambda m: url_by_key.get(m.group(1), m.group(0)),
                text,
            )
    return saved_names


def _existing_problem_images(problem: Problem) -> list[dict]:
    exclude = {problem.statement_pdf} if problem.statement_pdf else set()
    return assets.list_problem_images(problem.id, exclude=exclude)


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


def _all_usernames(conn: Session) -> list[str]:
    return list(
        conn.scalars(
            select(User.username)
            .where(User.is_deleted == 0)
            .order_by(func.lower(User.username))
        )
    )


def _get_problem(conn: Session, problem_id: int) -> Problem:
    p = conn.get(Problem, problem_id)
    if p is None:
        raise HTTPException(404, "문제를 찾을 수 없습니다.")
    return p


@router.get("")
def dashboard(request: Request, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    tc_cnt_sq = (
        select(func.count(Testcase.id))
        .where(Testcase.problem_id == Problem.id)
        .correlate(Problem)
        .scalar_subquery()
    )
    sample_cnt_sq = (
        select(func.count(Testcase.id))
        .where(Testcase.problem_id == Problem.id, Testcase.is_sample == 1)
        .correlate(Problem)
        .scalar_subquery()
    )
    problems = conn.execute(
        select(
            Problem.id,
            Problem.title,
            Problem.source,
            Problem.is_public,
            Problem.is_preparing,
            Problem.category,
            Problem.is_special_judge,
            Problem.time_limit_ms,
            Problem.memory_limit_mb,
            tc_cnt_sq.label("tc_count"),
            sample_cnt_sq.label("sample_count"),
        ).order_by(Problem.id)
    ).mappings().all()

    judgehosts = list(conn.scalars(select(Judgehost).order_by(Judgehost.hostname)))
    queue = conn.execute(
        select(
            func.sum(case((Submission.result == "PD", 1), else_=0)).label("pending"),
            func.sum(case((Submission.result == "JG", 1), else_=0)).label("judging"),
            func.sum(case((Submission.result == "IE", 1), else_=0)).label("errors"),
        )
    ).mappings().one()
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


async def _problem_form_values(form, existing: Problem | None = None) -> tuple[dict, str | None]:
    values = {k: (form.get(k) or "").replace("\r\n", "\n") for k in PROBLEM_FIELDS}
    values["title"] = values["title"].strip()
    values["source"] = values["source"].strip()
    values["source_code"] = values["source_code"].strip()
    sg_raw = str(form.get("source_group_id") or "").strip()
    values["source_group_id"] = int(sg_raw) if sg_raw.isdigit() else None
    values["author"] = _normalize_authors(values["author"])
    values["is_public"] = 1 if form.get("is_public") else 0
    values["is_preparing"] = 1 if form.get("is_preparing") else 0
    values["no_extra_time"] = 1 if form.get("no_extra_time") else 0
    values["time_limit_ms"] = existing.time_limit_ms if existing is not None else 1000
    values["memory_limit_mb"] = existing.memory_limit_mb if existing is not None else 256
    values["pass_limit"] = existing.pass_limit if existing is not None else 1
    allow_all_langs = bool(form.get("allow_all_languages"))
    selected_langs = [str(v).strip() for v in form.getlist("allowed_languages") if str(v).strip() in config.LANGUAGES]
    values["allowed_languages"] = None if (allow_all_langs or not selected_langs) else config.serialize_allowed_languages(selected_langs)
    category = (form.get("category") or "OFFICIAL").strip().upper()
    values["category"] = category if category in config.PROBLEM_CATEGORIES else "OFFICIAL"
    values["is_special_judge"] = 1 if str(form.get("is_special_judge") or "0") in ("1", "true", "on") else 0
    values["is_interactive"] = 1 if (values["is_special_judge"] and form.get("is_interactive")) else 0
    vlang = (form.get("validator_lang") or "python3").strip()
    values["validator_lang"] = vlang if vlang in config.VALIDATOR_LANGS else "python3"
    values["validator_code"] = (form.get("validator_code") or "").replace("\r\n", "\n").replace("\r", "\n")
    values["validator_filename"] = existing.validator_filename if existing is not None else ""
    existing_bundle = existing.validator_files_json if existing is not None else ""
    existing_code = existing.validator_code if existing is not None else ""
    values["validator_files_json"] = existing_bundle if (existing_bundle and values["validator_code"] == existing_code) else ""

    existing_pdf = (existing.statement_pdf or "") if existing is not None else ""
    values["statement_pdf"] = existing_pdf
    values["prefer_pdf"] = 1 if form.get("prefer_pdf") else 0
    values["_pdf_upload_bytes"] = None
    values["_pdf_upload_name"] = ""
    values["_pdf_remove"] = bool(form.get("remove_statement_pdf"))
    values["_staged_images"] = []
    values["_remove_assets"] = [str(v).strip() for v in form.getlist("remove_assets") if str(v).strip()]
    if values["_pdf_remove"]:
        values["statement_pdf"] = ""

    error = None
    staged_images, img_error = await _parse_staged_images(form)
    if img_error:
        return values, img_error
    values["_staged_images"] = staged_images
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
    elif not (10 <= values["time_limit_ms"] <= 60000):
        error = "시간 제한은 0.01초 ~ 60초 사이여야 합니다."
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
def import_problem_form(request: Request, conn: Session = Depends(get_db)):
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
            "note": "",
            "category": "OFFICIAL",
            "is_public": True,
            "is_preparing": False,
            "prefer_pdf": True,
        },
        contest_result=None,
    )


@router.post("/problems/import")
async def import_problem_package(request: Request, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    wants_json = _wants_json(request)
    form = await request.form()
    pid_raw = str(form.get("id") or "").strip()
    source_override = str(form.get("source") or "").strip()
    author_override = _normalize_authors(str(form.get("author") or ""))
    note_override = str(form.get("note") or "").replace("\r\n", "\n")
    category = str(form.get("category") or "OFFICIAL").strip().upper()
    is_public = bool(form.get("is_public"))
    is_preparing = bool(form.get("is_preparing"))
    prefer_pdf = bool(form.get("prefer_pdf"))
    form_data = {
        "id": pid_raw,
        "source": source_override,
        "author": author_override,
        "note": note_override,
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
                note_override=note_override,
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
            note_override=note_override,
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


@router.post("/markdown-preview")
async def markdown_preview(request: Request, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    text = ""
    ctype = (request.headers.get("content-type") or "").lower()
    if "application/json" in ctype:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if isinstance(payload, dict):
            raw = payload.get("text")
            if isinstance(raw, str):
                text = raw
    else:
        form = await request.form()
        raw = form.get("text")
        if isinstance(raw, str):
            text = raw
    return JSONResponse({"html": render_markdown(text)})


@router.get("/problems/new")
def new_problem_form(request: Request, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    p = {
        "id": "", "title": "", "source": "", "source_code": "", "source_group_id": None, "author": "", "description": "", "input_spec": "", "output_spec": "",
        "hint": "", "note": "", "time_limit_ms": 1000, "memory_limit_mb": 256, "is_public": 1, "is_preparing": 0,
        "category": "OFFICIAL", "is_special_judge": 0, "is_interactive": 0, "pass_limit": 1, "no_extra_time": 0,
        "validator_lang": "python3", "validator_code": "", "validator_filename": "",
        "statement_pdf": "", "prefer_pdf": 0, "allowed_languages": None,
    }
    return render(
        request,
        conn,
        "admin/problem_form.html",
        p=p,
        is_new=True,
        allowed_lang_ids=[],
        next_id=next_problem_id(conn),
        usernames=_all_usernames(conn),
        source_groups=src_svc.list_flat_groups(conn),
        existing_images=[],
    )


@router.post("/problems/new")
async def create_problem(request: Request, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    form = await request.form()
    values, error = await _problem_form_values(form)
    pid_raw = (form.get("id") or "").strip()
    saved_pid: int | None = None
    try:
        with transaction(conn):
            pid = int(pid_raw) if pid_raw.isdigit() else next_problem_id(conn)
            if not error and conn.get(Problem, pid) is not None:
                error = f"{pid}번 문제가 이미 존재합니다."
            if not error:
                saved_pid = pid
                if values["_pdf_upload_bytes"] is not None:
                    values["statement_pdf"] = assets.save_asset(pid, values["_pdf_upload_name"], values["_pdf_upload_bytes"])
                _save_and_bind_statement_images(pid, values, values["_staged_images"])
                ts = now()
                conn.add(
                    Problem(
                        id=pid,
                        title=values["title"],
                        source=values["source"],
                        source_code=values["source_code"],
                        source_group_id=values["source_group_id"],
                        author=values["author"],
                        description=values["description"],
                        input_spec=values["input_spec"],
                        output_spec=values["output_spec"],
                        hint=values["hint"],
                        note=values["note"],
                        time_limit_ms=values["time_limit_ms"],
                        memory_limit_mb=values["memory_limit_mb"],
                        is_public=values["is_public"],
                        is_preparing=values["is_preparing"],
                        category=values["category"],
                        is_special_judge=values["is_special_judge"],
                        is_interactive=values["is_interactive"],
                        pass_limit=values["pass_limit"],
                        no_extra_time=values["no_extra_time"],
                        validator_lang=values["validator_lang"],
                        validator_code=values["validator_code"],
                        validator_filename=values["validator_filename"],
                        statement_pdf=values["statement_pdf"],
                        prefer_pdf=values["prefer_pdf"],
                        allowed_languages=values["allowed_languages"],
                        created_at=ts,
                        updated_at=ts,
                    )
                )
    except Exception:
        if saved_pid is not None:
            assets.delete_problem_assets(saved_pid)
        raise
    if error:
        flash(request, error, "error")
        values["id"] = pid_raw
        return render(
            request,
            conn,
            "admin/problem_form.html",
            p=values,
            is_new=True,
            allowed_lang_ids=config.parse_allowed_languages(values["allowed_languages"]) or [],
            next_id=next_problem_id(conn),
            usernames=_all_usernames(conn),
            source_groups=src_svc.list_flat_groups(conn),
            existing_images=[],
        )
    flash(request, f"{pid}번 문제가 등록되었습니다. 테스트케이스를 추가해 주세요.", "success")
    return RedirectResponse(f"/admin/problems/{pid}/testcases", status_code=303)


@router.get("/problems/{problem_id}/edit")
def edit_problem_form(request: Request, problem_id: int, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    p = _get_problem(conn, problem_id)
    return render(
        request,
        conn,
        "admin/problem_form.html",
        p=p,
        is_new=False,
        allowed_lang_ids=config.parse_allowed_languages(p.allowed_languages) or [],
        usernames=_all_usernames(conn),
        source_groups=src_svc.list_flat_groups(conn),
        existing_images=_existing_problem_images(p),
    )


@router.post("/problems/{problem_id}/edit")
async def edit_problem(request: Request, problem_id: int, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    existing = _get_problem(conn, problem_id)
    form = await request.form()
    values, error = await _problem_form_values(form, existing=existing)
    if error:
        flash(request, error, "error")
        values["id"] = problem_id
        return render(
            request,
            conn,
            "admin/problem_form.html",
            p=values,
            is_new=False,
            allowed_lang_ids=config.parse_allowed_languages(values["allowed_languages"]) or [],
            usernames=_all_usernames(conn),
            source_groups=src_svc.list_flat_groups(conn),
            existing_images=_existing_problem_images(existing),
        )
    old_pdf = existing.statement_pdf or ""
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

    current_pdf = values["statement_pdf"] or ""
    for fname in values["_remove_assets"]:
        if fname != current_pdf and assets.is_image_filename(fname):
            assets.delete_asset(problem_id, fname)

    _save_and_bind_statement_images(problem_id, values, values["_staged_images"])

    with transaction(conn):
        existing.title = values["title"]
        existing.source = values["source"]
        existing.source_code = values["source_code"]
        existing.source_group_id = values["source_group_id"]
        existing.author = values["author"]
        existing.description = values["description"]
        existing.input_spec = values["input_spec"]
        existing.output_spec = values["output_spec"]
        existing.hint = values["hint"]
        existing.note = values["note"]
        existing.time_limit_ms = values["time_limit_ms"]
        existing.memory_limit_mb = values["memory_limit_mb"]
        existing.is_public = values["is_public"]
        existing.is_preparing = values["is_preparing"]
        existing.category = values["category"]
        existing.is_special_judge = values["is_special_judge"]
        existing.is_interactive = values["is_interactive"]
        existing.pass_limit = values["pass_limit"]
        existing.no_extra_time = values["no_extra_time"]
        existing.validator_lang = values["validator_lang"]
        existing.validator_code = values["validator_code"]
        existing.validator_filename = values["validator_filename"]
        existing.validator_files_json = values["validator_files_json"]
        existing.statement_pdf = values["statement_pdf"]
        existing.prefer_pdf = values["prefer_pdf"]
        existing.allowed_languages = values["allowed_languages"]
        existing.updated_at = now()

    flash(request, "저장되었습니다.", "success")
    return RedirectResponse(f"/admin/problems/{problem_id}/edit", status_code=303)


@router.post("/problems/{problem_id}/delete")
def delete_problem(
    request: Request,
    problem_id: int,
    confirm: str = Form(""),
    conn: Session = Depends(get_db),
):
    from .web import parse_author_names, purge_copyright_contacts_if_no_problems

    require_admin(request, conn)
    p = _get_problem(conn, problem_id)
    if confirm != str(problem_id):
        flash(request, "삭제하려면 문제 번호를 정확히 입력해 주세요.", "error")
        return RedirectResponse(f"/admin/problems/{problem_id}/edit", status_code=303)
    author_names = parse_author_names(p.author)
    with transaction(conn):
        conn.delete(p)
        conn.flush()
        purged = purge_copyright_contacts_if_no_problems(conn, author_names)
    testcases.delete_problem_files(problem_id)
    assets.delete_problem_assets(problem_id)
    msg = f"{problem_id}번 문제를 삭제했습니다."
    if purged:
        msg += f" (출제자 저작권 연락처 {purged}건 파기 완료)"
    flash(request, msg, "success")
    return RedirectResponse("/admin", status_code=303)


@router.post("/problems/{problem_id}/rejudge")
def rejudge_problem(request: Request, problem_id: int, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    n = judging.rejudge_submissions(conn, Submission.problem_id == problem_id)
    flash(request, f"{problem_id}번 문제의 제출 {n}개를 재채점합니다.", "success")
    return RedirectResponse(f"/submissions?problem_id={problem_id}", status_code=303)


@router.post("/submissions/{submission_id}/rejudge")
def rejudge_submission(request: Request, submission_id: int, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    judging.rejudge_submissions(conn, Submission.id == submission_id)
    flash(request, f"{submission_id}번 제출을 재채점합니다.", "success")
    return RedirectResponse(f"/submissions/{submission_id}", status_code=303)


# --------------------------------------------------------------------------- testcases


@router.get("/problems/{problem_id}/testcases")
def testcase_list(request: Request, problem_id: int, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    p = _get_problem(conn, problem_id)
    rows = conn.scalars(
        select(Testcase).where(Testcase.problem_id == problem_id).order_by(Testcase.rank, Testcase.id)
    ).all()
    tcs = []
    for t in rows:
        inp = testcases.read(problem_id, t.id, "input")[:200].decode("utf-8", "replace")
        out = testcases.read(problem_id, t.id, "output")[:200].decode("utf-8", "replace")
        tcs.append(
            {
                "id": t.id,
                "problem_id": t.problem_id,
                "rank": t.rank,
                "is_sample": t.is_sample,
                "md5_input": t.md5_input,
                "md5_output": t.md5_output,
                "input_size": t.input_size,
                "output_size": t.output_size,
                "created_at": t.created_at,
                "input_preview": inp,
                "output_preview": out,
            }
        )
    return render(request, conn, "admin/testcases.html", p=p, tcs=tcs)


@router.post("/problems/{problem_id}/testcases")
async def add_testcase(
    request: Request,
    problem_id: int,
    input_text: str = Form(""),
    output_text: str = Form(""),
    is_sample: str = Form(""),
    input_file: UploadFile | None = File(None),
    output_file: UploadFile | None = File(None),
    conn: Session = Depends(get_db),
):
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
async def upload_testcase_zip(
    request: Request,
    problem_id: int,
    archive: UploadFile = File(...),
    replace: str = Form(""),
    sample_count: int = Form(0),
    conn: Session = Depends(get_db),
):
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

    old: list[Testcase] = []
    with transaction(conn):
        if replace:
            old = list(conn.scalars(select(Testcase).where(Testcase.problem_id == problem_id)))
            for t in old:
                testcases.delete_testcase(conn, t)
        for i, stem in enumerate(pairs):
            testcases.add_testcase(conn, problem_id, inputs[stem], outputs[stem], is_sample=i < sample_count)
    flash(
        request,
        f"테스트케이스 {len(pairs)}개를 추가했습니다." + (f" (기존 {len(old)}개 삭제)" if replace else ""),
        "success",
    )
    return RedirectResponse(f"/admin/problems/{problem_id}/testcases", status_code=303)


def _get_testcase(conn: Session, testcase_id: int) -> Testcase:
    t = conn.get(Testcase, testcase_id)
    if t is None:
        raise HTTPException(404, "테스트케이스를 찾을 수 없습니다.")
    return t


@router.post("/testcases/{testcase_id}/delete")
def delete_testcase(request: Request, testcase_id: int, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    t = _get_testcase(conn, testcase_id)
    pid = t.problem_id
    with transaction(conn):
        testcases.delete_testcase(conn, t)
    flash(request, f"테스트케이스 #{testcase_id} 를 삭제했습니다.", "success")
    return RedirectResponse(f"/admin/problems/{pid}/testcases", status_code=303)


@router.post("/testcases/{testcase_id}/toggle-sample")
def toggle_sample(request: Request, testcase_id: int, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    t = _get_testcase(conn, testcase_id)
    with transaction(conn):
        t.is_sample = 0 if t.is_sample else 1
    return RedirectResponse(f"/admin/problems/{t.problem_id}/testcases", status_code=303)


@router.post("/testcases/{testcase_id}/move")
def move_testcase(
    request: Request,
    testcase_id: int,
    direction: str = Form(...),
    conn: Session = Depends(get_db),
):
    require_admin(request, conn)
    t = _get_testcase(conn, testcase_id)
    pid = t.problem_id
    with transaction(conn):
        rows = list(
            conn.scalars(select(Testcase).where(Testcase.problem_id == pid).order_by(Testcase.rank, Testcase.id))
        )
        ids = [r.id for r in rows]
        i = ids.index(testcase_id)
        j = i - 1 if direction == "up" else i + 1
        if 0 <= j < len(rows):
            rows[i], rows[j] = rows[j], rows[i]
        for rank, tc_obj in enumerate(rows, 1):
            tc_obj.rank = rank
    return RedirectResponse(f"/admin/problems/{pid}/testcases", status_code=303)


@router.get("/testcases/{testcase_id}/{kind}")
def download_testcase(request: Request, testcase_id: int, kind: str, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    if kind not in ("input", "output"):
        raise HTTPException(404)
    t = _get_testcase(conn, testcase_id)
    data = testcases.read(t.problem_id, t.id, kind)
    ext = "in" if kind == "input" else "out"
    return Response(
        data,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'inline; filename="{t.problem_id}-{t.rank}.{ext}"'},
    )


# --------------------------------------------------------------------------- users / judgehosts


def _load_users_with_restrictions(conn: Session) -> list[dict]:
    submit_cnt_sq = (
        select(func.count(Submission.id))
        .where(Submission.user_id == User.id)
        .correlate(User)
        .scalar_subquery()
    )
    solved_sq = (
        select(func.count(distinct(Submission.problem_id)))
        .where(Submission.user_id == User.id, Submission.result == "AC")
        .correlate(User)
        .scalar_subquery()
    )
    raw_rows = conn.execute(
        select(
            User.id,
            User.username,
            User.email,
            User.email_verified,
            User.is_admin,
            User.is_deleted,
            User.deleted_at,
            User.submit_ban_until,
            User.submit_banned,
            User.login_banned,
            User.created_at,
            submit_cnt_sq.label("submit_count"),
            solved_sq.label("solved"),
        ).order_by(User.id)
    ).mappings().all()
    tz = config.get_tz()
    now_dt = datetime.now(tz)
    rows: list[dict] = []
    for r in raw_rows:
        item = dict(r)
        remaining = 0
        until_str = item.get("submit_ban_until")
        if until_str:
            try:
                until_dt = datetime.strptime(until_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
                diff = (until_dt - now_dt).total_seconds()
                remaining = math.ceil(diff) if diff > 0 else 0
            except ValueError:
                remaining = 0
        item["submit_ban_remaining"] = remaining
        item["is_restricted"] = bool(item["login_banned"] or item["submit_banned"] or remaining > 0)
        rows.append(item)
    return rows


ADMIN_VERIFY_TTL_SECONDS = 600


def _admin_verify_ctx(request: Request, me: dict) -> dict:
    ec = config.get_email_config()
    enabled = bool(ec["enabled"])
    until = int(request.session.get("admin_verified_until") or 0)
    remaining = max(0, until - int(time.time()))
    return {
        "email_enabled": enabled,
        "admin_email_verified": (not enabled) or remaining > 0,
        "admin_verify_remaining_min": math.ceil(remaining / 60) if remaining > 0 else 0,
        "admin_email": (me.get("email") or "").strip(),
    }


def _check_admin_email_verified(request: Request, redirect_to: str) -> RedirectResponse | None:
    if not config.get_email_config()["enabled"]:
        return None
    until = int(request.session.get("admin_verified_until") or 0)
    if until > int(time.time()):
        return None
    flash(request, "보안을 위해 먼저 상단에서 관리자 이메일 인증을 완료해 주세요.", "error")
    return RedirectResponse(redirect_to, status_code=303)


@router.post("/security/send-code")
def send_admin_verify_code(
    request: Request,
    next: str = Form("/admin/users"),
    conn: Session = Depends(get_db),
):
    me = require_admin(request, conn)
    target = safe_next_url(next)
    if not target.startswith("/admin"):
        target = "/admin/users"
    if not config.get_email_config()["enabled"]:
        flash(request, "이메일 기능이 비활성화되어 있습니다.", "info")
        return RedirectResponse(target, status_code=303)
    email = (me.get("email") or "").strip().lower()
    if not email:
        flash(request, "관리자 계정에 등록된 이메일 주소가 없습니다. 프로필 설정에서 이메일을 먼저 등록해 주세요.", "error")
        return RedirectResponse(target, status_code=303)
    ratelimit.check_rate_limit("admin_verify_send", f"u:{me['id']}", limit=5, window_seconds=600)
    try:
        mailer.send_admin_verification_code(conn, user_id=me["id"], username=me["username"], email=email)
        flash(request, f"인증 코드(6자리)를 {email}로 발송했습니다.", "success")
    except mailer.EmailDeliveryError as exc:
        flash(request, f"인증 코드 발송에 실패했습니다: {exc}", "error")
    return RedirectResponse(target, status_code=303)


@router.post("/security/verify-code")
def verify_admin_verify_code(
    request: Request,
    code: str = Form(""),
    next: str = Form("/admin/users"),
    conn: Session = Depends(get_db),
):
    me = require_admin(request, conn)
    target = safe_next_url(next)
    if not target.startswith("/admin"):
        target = "/admin/users"
    ratelimit.check_rate_limit("admin_verify_check", f"u:{me['id']}", limit=10, window_seconds=300)
    if mailer.verify_admin_action_code(conn, user_id=me["id"], code=code):
        request.session["admin_verified_until"] = int(time.time()) + ADMIN_VERIFY_TTL_SECONDS
        flash(request, "관리자 이메일 인증이 완료되었습니다. (10분간 유효)", "success")
    else:
        flash(request, "인증 코드가 올바르지 않거나 만료되었습니다.", "error")
    return RedirectResponse(target, status_code=303)


@router.post("/security/lock")
def lock_admin_verify(
    request: Request,
    next: str = Form("/admin/users"),
    conn: Session = Depends(get_db),
):
    require_admin(request, conn)
    target = safe_next_url(next)
    if not target.startswith("/admin"):
        target = "/admin/users"
    request.session.pop("admin_verified_until", None)
    flash(request, "관리자 이메일 인증이 해제되었습니다.", "info")
    return RedirectResponse(target, status_code=303)


@router.get("/users")
def users(request: Request, conn: Session = Depends(get_db)):
    me = require_admin(request, conn)
    rows = _load_users_with_restrictions(conn)
    return render(request, conn, "admin/users.html", users=rows, verify_next="/admin/users", **_admin_verify_ctx(request, me))


@router.get("/copyright-contacts")
def copyright_contacts(request: Request, conn: Session = Depends(get_db)):
    """Admin-only view for separated problem-author copyright contact emails."""
    me = require_admin(request, conn)
    rows = conn.scalars(
        select(ProblemCopyrightContact).order_by(ProblemCopyrightContact.id.desc())
    ).all()
    return render(
        request,
        conn,
        "admin/copyright_contacts.html",
        contacts=rows,
        verify_next="/admin/copyright-contacts",
        **_admin_verify_ctx(request, me),
    )


@router.get("/restrictions")
def restrictions(request: Request, conn: Session = Depends(get_db)):
    me = require_admin(request, conn)
    rows = _load_users_with_restrictions(conn)
    return render(request, conn, "admin/restrictions.html", users=rows, verify_next="/admin/restrictions", **_admin_verify_ctx(request, me))


@router.post("/users/{user_id}/toggle-admin")
def toggle_admin(request: Request, user_id: int, conn: Session = Depends(get_db)):
    me = require_admin(request, conn)
    guard = _check_admin_email_verified(request, "/admin/users")
    if guard is not None:
        return guard
    if me["id"] == user_id:
        flash(request, "자기 자신의 관리자 권한은 변경할 수 없습니다.", "error")
    else:
        with transaction(conn):
            u = conn.get(User, user_id)
            if u is not None:
                u.is_admin = 0 if u.is_admin else 1
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/users/{user_id}/delete")
def delete_user(request: Request, user_id: int, conn: Session = Depends(get_db)):
    me = require_admin(request, conn)
    guard = _check_admin_email_verified(request, "/admin/users")
    if guard is not None:
        return guard
    if me["id"] == user_id:
        flash(request, "자기 자신의 계정은 삭제할 수 없습니다.", "error")
        return RedirectResponse("/admin/users", status_code=303)
    with transaction(conn):
        u = conn.get(User, user_id)
        if u is None:
            flash(request, "사용자를 찾을 수 없습니다.", "error")
            return RedirectResponse("/admin/users", status_code=303)
        if u.is_admin:
            admin_cnt = conn.scalar(select(func.count(User.id)).where(User.is_admin == 1)) or 0
            if admin_cnt <= 1:
                flash(request, "마지막 관리자 계정은 삭제할 수 없습니다.", "error")
                return RedirectResponse("/admin/users", status_code=303)
        uname = u.username
        conn.delete(u)
    flash(request, f"사용자 '{uname}' 계정이 삭제되었습니다.", "success")
    return RedirectResponse("/admin/users", status_code=303)


MAX_SUBMIT_BAN_SECONDS = 86400 * 365


@router.post("/restrictions/bulk")
def bulk_restrict_users(
    request: Request,
    user_ids: list[int] = Form(default=[]),
    action: str = Form(...),
    seconds: int = Form(0),
    conn: Session = Depends(get_db),
):
    me = require_admin(request, conn)
    guard = _check_admin_email_verified(request, "/admin/restrictions")
    if guard is not None:
        return guard
    target_ids = sorted(set(user_ids))
    if not target_ids:
        flash(request, "대상 사용자를 한 명 이상 선택해 주세요.", "error")
        return RedirectResponse("/admin/restrictions", status_code=303)

    valid_actions = {
        "temp_ban",
        "submit_ban",
        "login_ban",
        "clear_all",
        "clear_temp",
        "clear_submit_ban",
        "clear_login_ban",
    }
    if action not in valid_actions:
        flash(request, "올바르지 않은 제한 작업입니다.", "error")
        return RedirectResponse("/admin/restrictions", status_code=303)

    if action == "temp_ban" and (seconds < 1 or seconds > MAX_SUBMIT_BAN_SECONDS):
        flash(request, f"임시 제출 제한 시간은 1~{MAX_SUBMIT_BAN_SECONDS}초 범위여야 합니다.", "error")
        return RedirectResponse("/admin/restrictions", status_code=303)

    applying_action = action in ("temp_ban", "submit_ban", "login_ban")
    until_str = None
    if action == "temp_ban":
        until_dt = datetime.now(config.get_tz()) + timedelta(seconds=int(seconds))
        until_str = until_dt.strftime("%Y-%m-%d %H:%M:%S")

    updated = 0
    skipped_self = 0
    skipped_admin = 0
    with transaction(conn):
        for uid in target_ids:
            if uid == me["id"]:
                skipped_self += 1
                continue
            u = conn.get(User, uid)
            if u is None:
                continue
            if applying_action and u.is_admin:
                skipped_admin += 1
                continue
            if action == "temp_ban":
                u.submit_ban_until = until_str
            elif action == "submit_ban":
                u.submit_banned = 1
            elif action == "login_ban":
                u.login_banned = 1
            elif action == "clear_all":
                u.submit_ban_until = None
                u.submit_banned = 0
                u.login_banned = 0
            elif action == "clear_temp":
                u.submit_ban_until = None
            elif action == "clear_submit_ban":
                u.submit_banned = 0
            elif action == "clear_login_ban":
                u.login_banned = 0
            updated += 1

    label_map = {
        "temp_ban": f"{seconds}초 제출 제한 적용 ({until_str} 해제)",
        "submit_ban": "제출 무기한 제한 적용",
        "login_ban": "로그인 불가 적용",
        "clear_all": "모든 제한 해제",
        "clear_temp": "임시 제출 제한 해제",
        "clear_submit_ban": "무기한 제출 제한 해제",
        "clear_login_ban": "로그인 제한 해제",
    }
    msg = f"{updated}명에게 '{label_map[action]}' 처리를 완료했습니다."
    notes = []
    if skipped_self:
        notes.append("본인 제외")
    if skipped_admin:
        notes.append(f"관리자 {skipped_admin}명 제외")
    if notes:
        msg += f" ({', '.join(notes)})"
    flash(request, msg, "info" if updated > 0 else "error")
    return RedirectResponse("/admin/restrictions", status_code=303)


@router.post("/users/{user_id}/submit-ban-duration")
def set_user_submit_ban_duration(
    request: Request,
    user_id: int,
    seconds: int = Form(0),
    conn: Session = Depends(get_db),
):
    me = require_admin(request, conn)
    guard = _check_admin_email_verified(request, "/admin/restrictions")
    if guard is not None:
        return guard
    if me["id"] == user_id:
        flash(request, "자기 자신에게는 제한을 걸 수 없습니다.", "error")
        return RedirectResponse("/admin/restrictions", status_code=303)
    if seconds < 0 or seconds > MAX_SUBMIT_BAN_SECONDS:
        flash(request, f"제출 제한 시간은 0~{MAX_SUBMIT_BAN_SECONDS}초 범위여야 합니다.", "error")
        return RedirectResponse("/admin/restrictions", status_code=303)
    with transaction(conn):
        u = conn.get(User, user_id)
        if u is None:
            flash(request, "사용자를 찾을 수 없습니다.", "error")
        elif seconds == 0:
            u.submit_ban_until = None
            flash(request, f"{u.username}님의 임시 제출 제한을 해제했습니다.", "info")
        elif u.is_admin:
            flash(request, "관리자에게는 제한을 걸 수 없습니다. 먼저 관리자 권한을 해제해 주세요.", "error")
        else:
            until_dt = datetime.now(config.get_tz()) + timedelta(seconds=int(seconds))
            u.submit_ban_until = until_dt.strftime("%Y-%m-%d %H:%M:%S")
            flash(request, f"{u.username}님에게 {seconds}초 동안 제출 제한을 적용했습니다. ({u.submit_ban_until} 해제)", "info")
    return RedirectResponse("/admin/restrictions", status_code=303)


@router.post("/users/{user_id}/toggle-submit-ban")
def toggle_user_submit_ban(request: Request, user_id: int, conn: Session = Depends(get_db)):
    me = require_admin(request, conn)
    guard = _check_admin_email_verified(request, "/admin/restrictions")
    if guard is not None:
        return guard
    if me["id"] == user_id:
        flash(request, "자기 자신에게는 제한을 걸 수 없습니다.", "error")
        return RedirectResponse("/admin/restrictions", status_code=303)
    with transaction(conn):
        u = conn.get(User, user_id)
        if u is None:
            flash(request, "사용자를 찾을 수 없습니다.", "error")
        elif not u.submit_banned and u.is_admin:
            flash(request, "관리자에게는 제한을 걸 수 없습니다. 먼저 관리자 권한을 해제해 주세요.", "error")
        else:
            u.submit_banned = 0 if u.submit_banned else 1
            msg = "제출을 무기한 제한했습니다." if u.submit_banned else "무기한 제출 제한을 해제했습니다."
            flash(request, f"{u.username}님의 {msg}", "info")
    return RedirectResponse("/admin/restrictions", status_code=303)


@router.post("/users/{user_id}/toggle-login-ban")
def toggle_user_login_ban(request: Request, user_id: int, conn: Session = Depends(get_db)):
    me = require_admin(request, conn)
    guard = _check_admin_email_verified(request, "/admin/restrictions")
    if guard is not None:
        return guard
    if me["id"] == user_id:
        flash(request, "자기 자신에게는 제한을 걸 수 없습니다.", "error")
        return RedirectResponse("/admin/restrictions", status_code=303)
    with transaction(conn):
        u = conn.get(User, user_id)
        if u is None:
            flash(request, "사용자를 찾을 수 없습니다.", "error")
        elif not u.login_banned and u.is_admin:
            flash(request, "관리자에게는 제한을 걸 수 없습니다. 먼저 관리자 권한을 해제해 주세요.", "error")
        else:
            u.login_banned = 0 if u.login_banned else 1
            msg = "로그인을 불가하도록 설정했습니다." if u.login_banned else "로그인 제한을 해제했습니다."
            flash(request, f"{u.username}님의 {msg}", "info")
    return RedirectResponse("/admin/restrictions", status_code=303)


@router.post("/judgehosts/{hostname}/toggle")
def toggle_judgehost(request: Request, hostname: str, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    with transaction(conn):
        jh = conn.get(Judgehost, hostname)
        if jh is not None:
            jh.active = 0 if jh.active else 1
    return RedirectResponse("/admin", status_code=303)


@router.post("/rejudge-errors")
def rejudge_errors(request: Request, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    n = judging.rejudge_submissions(conn, Submission.result == "IE")
    flash(request, f"채점 오류 제출 {n}개를 재채점합니다.", "success")
    return RedirectResponse("/admin", status_code=303)


@router.post("/requeue-judging")
def requeue_judging(request: Request, conn: Session = Depends(get_db)):
    require_admin(request, conn)
    n = judging.rejudge_submissions(conn, Submission.result == "JG")
    flash(request, f"채점 중(JG) 상태 제출 {n}개를 대기열(PD)로 되돌렸습니다.", "success")
    return RedirectResponse("/admin", status_code=303)
