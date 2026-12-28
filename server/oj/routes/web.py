"""Public pages: problems, submit, status, auth (SQLAlchemy 2.0 ORM)."""

from __future__ import annotations

import hashlib
import math
import re
import threading
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import String, case, cast, distinct, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import assets, config, db as db_mod, judging, ratelimit, sources as src_svc, testcases
from ..db import get_db, now, transaction
from ..markdown_render import render_markdown
from ..models import Judgehost, Judging, JudgingRun, Problem, Submission, Testcase, User
from ..security import (
    MAX_PASSWORD_LEN,
    MIN_PASSWORD_LEN,
    USERNAME_RE,
    current_user,
    flash,
    hash_password,
    login_session,
    needs_rehash,
    require_user,
    safe_next_url,
    verify_csrf,
    verify_password,
)
from ..templating import get_user_problem_states, render

router = APIRouter(dependencies=[Depends(verify_csrf)])
_submit_lock = threading.Lock()
ACTIVE_SUBMISSION_RESULTS = ("PD", "JG")
PAGE_SIZE = 50
STATUS_PAGE_SIZE = 20
JUDGEHOST_ONLINE_SECONDS = 60

SUBMISSION_SORTS: dict[str, tuple[str, tuple]] = {
    "submitted_desc": ("제출 시간 (최신순)", (Submission.submitted_at.desc(), Submission.id.desc())),
    "submitted_asc": ("제출 시간 (오래된순)", (Submission.submitted_at.asc(), Submission.id.asc())),
    "time_asc": ("실행 시간 (빠른순)", (Submission.time_ms.is_(None).asc(), Submission.time_ms.asc(), Submission.id.desc())),
    "time_desc": ("실행 시간 (느린순)", (Submission.time_ms.is_(None).asc(), Submission.time_ms.desc(), Submission.id.desc())),
    "code_asc": ("코드 길이 (짧은순)", (Submission.code_length.asc(), Submission.id.desc())),
    "code_desc": ("코드 길이 (긴순)", (Submission.code_length.desc(), Submission.id.desc())),
    "memory_asc": ("메모리 (적은순)", (Submission.memory_kb.is_(None).asc(), Submission.memory_kb.asc(), Submission.id.desc())),
    "memory_desc": ("메모리 (많은순)", (Submission.memory_kb.is_(None).asc(), Submission.memory_kb.desc(), Submission.id.desc())),
}


def judging_progress(conn: Session, submission_ids: list[int]) -> dict[int, int]:
    if not submission_ids:
        return {}
    total_sq = (
        select(func.count(Testcase.id))
        .where(Testcase.problem_id == Submission.problem_id)
        .correlate(Submission)
        .scalar_subquery()
    )
    latest_jid_sq = (
        select(Judging.id)
        .where(Judging.submission_id == Submission.id, Judging.valid == 1)
        .correlate(Submission)
        .order_by(Judging.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    done_sq = (
        select(func.count(JudgingRun.id))
        .where(JudgingRun.judging_id == latest_jid_sq)
        .scalar_subquery()
    )
    rows = conn.execute(
        select(Submission.id, total_sq.label("total"), done_sq.label("done"))
        .where(Submission.id.in_(submission_ids), Submission.result == "JG")
    ).all()
    out: dict[int, int] = {}
    for sid, total, done in rows:
        total = total or 0
        done = done or 0
        out[sid] = min(99, int(done * 100 // total)) if total > 0 else 0
    return out


def paginate(total: int, page: int, size: int) -> dict:
    pages = max(1, math.ceil(total / size))
    page = min(max(1, page), pages)
    return {
        "page": page,
        "pages": pages,
        "total": total,
        "offset": (page - 1) * size,
        "range": list(range(max(1, page - 5), min(pages, page + 5) + 1)),
    }


def ratio(ac: int, judged: int) -> str:
    return f"{ac / judged * 100:.3f}%" if judged else "-"


def get_visible_problem(conn: Session, problem_id: int, user) -> Problem:
    p = conn.get(Problem, problem_id)
    if p is None or (not p.is_public and not (user and user["is_admin"])):
        raise HTTPException(404, "문제를 찾을 수 없습니다.")
    return p


def can_view_source(user, user_id: int) -> bool:
    return bool(user and (user["is_admin"] or user["id"] == user_id))


def parse_author_names(raw: str | None) -> list[str]:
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
    return names


def resolve_problem_authors(conn: Session, raw: str | None) -> list[dict]:
    authors: list[dict] = []
    for name in parse_author_names(raw):
        uname = conn.scalar(select(User.username).where(User.username == name))
        if uname is not None:
            authors.append({"name": uname, "url": f"/users/{quote(uname, safe='')}"})
        else:
            authors.append({"name": name, "url": None})
    return authors


# --------------------------------------------------------------------------- problems


@router.get("/")
def index():
    return RedirectResponse("/problems", status_code=302)


@router.get("/problems")
def problem_list(
    request: Request,
    page: int = 1,
    q: str = "",
    category: str = "",
    conn: Session = Depends(get_db),
):
    user = current_user(request, conn)
    base_conds = []
    if not (user and user["is_admin"]):
        base_conds.append(Problem.is_public == 1)
    q = q.strip()
    if q:
        pat = f"%{q}%"
        base_conds.append(
            or_(
                Problem.title.like(pat),
                Problem.source.like(pat),
                Problem.author.like(pat),
                cast(Problem.id, String) == q,
            )
        )

    cat = category.strip().upper()
    if cat not in config.PROBLEM_CATEGORIES:
        cat = ""

    cat_rows = conn.execute(
        select(Problem.category, func.count(Problem.id).label("cnt"))
        .where(*base_conds)
        .group_by(Problem.category)
    ).all()
    counts = {"ALL": 0, "OFFICIAL": 0, "UNOFFICIAL": 0}
    for c_val, cnt in cat_rows:
        c = c_val if c_val in config.PROBLEM_CATEGORIES else "OFFICIAL"
        counts[c] = counts.get(c, 0) + cnt
        counts["ALL"] += cnt

    conds = list(base_conds)
    if cat:
        conds.append(Problem.category == cat)

    total = conn.scalar(select(func.count(Problem.id)).where(*conds)) or 0
    pg = paginate(total, page, PAGE_SIZE)

    rows = conn.execute(
        select(
            Problem.id,
            Problem.title,
            Problem.source,
            Problem.source_group_id,
            Problem.is_public,
            Problem.is_preparing,
            Problem.category,
            Problem.is_special_judge,
            func.count(Submission.id).label("submit_count"),
            func.coalesce(func.sum(case((Submission.result == "AC", 1), else_=0)), 0).label("ac_count"),
            func.coalesce(
                func.sum(case((Submission.result.in_(config.FINAL_RESULTS), 1), else_=0)), 0
            ).label("judged_count"),
            func.count(distinct(case((Submission.result == "AC", Submission.user_id), else_=None))).label(
                "solved_users"
            ),
        )
        .select_from(Problem)
        .outerjoin(Submission, Submission.problem_id == Problem.id)
        .where(*conds)
        .group_by(Problem.id)
        .order_by(Problem.id)
        .limit(PAGE_SIZE)
        .offset(pg["offset"])
    ).mappings().all()

    my_problems = get_user_problem_states(conn, user["id"]) if user else {}
    groups_by_id = src_svc.load_groups_map(conn)
    problems = [
        {
            **dict(r),
            "source_group_label": src_svc.get_path_label(groups_by_id, r["source_group_id"])
            if r["source_group_id"]
            else "",
            "ratio": ratio(r["ac_count"], r["judged_count"]),
            "my": "solved"
            if my_problems.get(r["id"]) == "solved"
            else ("tried" if my_problems.get(r["id"]) == "failed" else None),
        }
        for r in rows
    ]
    query_params = {}
    if q:
        query_params["q"] = q
    if cat:
        query_params["category"] = cat
    query = urlencode(query_params)
    q_only = urlencode({"q": q}) if q else ""
    return render(
        request,
        conn,
        "problems.html",
        problems=problems,
        pg=pg,
        q=q,
        category=cat,
        counts=counts,
        query=query,
        q_only=q_only,
        my_problems=my_problems,
    )


@router.get("/problems/{problem_id}")
def problem_detail(
    request: Request,
    problem_id: int,
    view: str = "",
    conn: Session = Depends(get_db),
):
    user = current_user(request, conn)
    p = get_visible_problem(conn, problem_id, user)
    stats_row = conn.execute(
        select(
            func.count(Submission.id).label("submit_count"),
            func.coalesce(func.sum(case((Submission.result == "AC", 1), else_=0)), 0).label("ac_count"),
            func.coalesce(
                func.sum(case((Submission.result.in_(config.FINAL_RESULTS), 1), else_=0)), 0
            ).label("judged_count"),
            func.count(distinct(case((Submission.result == "AC", Submission.user_id), else_=None))).label(
                "solved_users"
            ),
        ).where(Submission.problem_id == problem_id)
    ).mappings().one()

    sample_rows = conn.scalars(
        select(Testcase)
        .where(Testcase.problem_id == problem_id, Testcase.is_sample == 1)
        .order_by(Testcase.rank, Testcase.id)
    ).all()
    samples = [
        {
            "input": testcases.read(problem_id, t.id, "input").decode("utf-8", "replace"),
            "output": testcases.read(problem_id, t.id, "output").decode("utf-8", "replace"),
        }
        for t in sample_rows
    ]

    pdf_name = (p.statement_pdf or "").strip()
    pdf_path = assets.asset_path(problem_id, pdf_name) if pdf_name else None
    has_pdf = bool(pdf_path is not None and pdf_path.is_file())
    has_md = bool(
        (p.description or "").strip()
        or (p.input_spec or "").strip()
        or (p.output_spec or "").strip()
    )
    prefer_pdf = bool(p.prefer_pdf)
    view_mode = view.strip().lower()
    if not has_pdf:
        show_pdf = False
    elif view_mode == "pdf":
        show_pdf = True
    elif view_mode == "md" and has_md:
        show_pdf = False
    else:
        show_pdf = prefer_pdf or (not has_md)

    html = {k: render_markdown(getattr(p, k)) for k in ("description", "input_spec", "output_spec", "hint", "note")}
    authors = resolve_problem_authors(conn, p.author)
    allowed_languages = config.get_allowed_languages(p.allowed_languages)
    is_lang_restricted = config.parse_allowed_languages(p.allowed_languages) is not None
    source_breadcrumb = (
        src_svc.get_breadcrumb(src_svc.load_groups_map(conn), p.source_group_id)
        if p.source_group_id
        else []
    )
    return render(
        request,
        conn,
        "problem.html",
        p=p,
        html=html,
        authors=authors,
        source_breadcrumb=source_breadcrumb,
        samples=samples,
        has_pdf=has_pdf,
        has_md=has_md,
        show_pdf=show_pdf,
        allowed_languages=allowed_languages,
        is_lang_restricted=is_lang_restricted,
        stats={**dict(stats_row), "ratio": ratio(stats_row["ac_count"], stats_row["judged_count"])},
    )


@router.get("/problems/{problem_id}/statement.pdf")
def problem_statement_pdf(
    request: Request,
    problem_id: int,
    download: int = 0,
    conn: Session = Depends(get_db),
):
    user = current_user(request, conn)
    p = get_visible_problem(conn, problem_id, user)
    pdf_name = (p.statement_pdf or "").strip()
    if not pdf_name:
        raise HTTPException(404, "PDF 지문이 등록되어 있지 않습니다.")
    target = assets.asset_path(problem_id, pdf_name)
    if target is None or not target.is_file():
        raise HTTPException(404, "PDF 파일을 찾을 수 없습니다.")
    disp = "attachment" if download else "inline"
    return Response(
        target.read_bytes(),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'{disp}; filename="problem-{problem_id}.pdf"',
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "SAMEORIGIN",
            "Content-Security-Policy": "default-src 'none'; frame-ancestors 'self'",
            "Cache-Control": "private, max-age=3600",
        },
    )


@router.get("/problems/{problem_id}/assets/{filename}")
def problem_asset(request: Request, problem_id: int, filename: str, conn: Session = Depends(get_db)):
    user = current_user(request, conn)
    get_visible_problem(conn, problem_id, user)
    mtype = assets.media_type_for(filename)
    if not mtype:
        raise HTTPException(404, "파일을 찾을 수 없습니다.")
    target = assets.asset_path(problem_id, filename)
    if target is None or not target.is_file():
        raise HTTPException(404, "파일을 찾을 수 없습니다.")
    return Response(
        target.read_bytes(),
        media_type=mtype,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
            "Cache-Control": "private, max-age=3600",
        },
    )


# --------------------------------------------------------------------------- submit


def _get_active_submission(conn: Session, user_id: int) -> Submission | None:
    return conn.scalars(
        select(Submission)
        .where(
            Submission.user_id == user_id,
            Submission.result.in_(ACTIVE_SUBMISSION_RESULTS),
        )
        .order_by(Submission.id.desc())
        .limit(1)
    ).first()


def _get_submit_ban_remaining(user: dict) -> int:
    until_str = user.get("submit_ban_until")
    if not until_str:
        return 0
    tz = config.get_tz()
    try:
        until_dt = datetime.strptime(until_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
    except ValueError:
        return 0
    remaining = (until_dt - datetime.now(tz)).total_seconds()
    return math.ceil(remaining) if remaining > 0 else 0


@router.get("/problems/{problem_id}/submit")
def submit_form(request: Request, problem_id: int, conn: Session = Depends(get_db)):
    user = require_user(request, conn)
    p = get_visible_problem(conn, problem_id, user)
    if p.is_preparing:
        raise HTTPException(403, "이 문제는 현재 채점 준비중이어서 제출할 수 없습니다.")
    allowed_languages = config.get_allowed_languages(p.allowed_languages)
    is_lang_restricted = config.parse_allowed_languages(p.allowed_languages) is not None
    last_lang = request.session.get("last_language", "cpp17")
    language = last_lang if last_lang in allowed_languages else next(iter(allowed_languages))
    active_submission = _get_active_submission(conn, user["id"])
    ban_remaining = _get_submit_ban_remaining(user)
    return render(
        request,
        conn,
        "submit.html",
        p=p,
        language=language,
        source="",
        allowed_languages=allowed_languages,
        is_lang_restricted=is_lang_restricted,
        active_submission=active_submission,
        ban_remaining=ban_remaining,
    )


@router.post("/problems/{problem_id}/submit")
def submit(
    request: Request,
    problem_id: int,
    language: str = Form(...),
    source: str = Form(""),
    conn: Session = Depends(get_db),
):
    user = require_user(request, conn)
    ratelimit.check_rate_limit("submit", f"user:{user['id']}", limit=15, window_seconds=60)
    p = get_visible_problem(conn, problem_id, user)
    if p.is_preparing:
        raise HTTPException(403, "이 문제는 현재 채점 준비중이어서 제출할 수 없습니다.")
    allowed_languages = config.get_allowed_languages(p.allowed_languages)
    is_lang_restricted = config.parse_allowed_languages(p.allowed_languages) is not None
    error = None
    source = source.replace("\r\n", "\n")
    if language not in config.LANGUAGES:
        error = "지원하지 않는 언어입니다."
    elif not config.is_language_allowed(p.allowed_languages, language):
        allowed_names = ", ".join(lang["name"] for lang in allowed_languages.values())
        error = f"이 문제에서는 '{config.LANGUAGES[language]['name']}' 언어로 제출할 수 없습니다. (허용 언어: {allowed_names})"
    elif not source.strip():
        error = "소스 코드를 입력해 주세요."
    elif len(source.encode("utf-8")) > config.MAX_SOURCE_BYTES:
        error = f"소스 코드는 최대 {config.MAX_SOURCE_BYTES // 1024}KB 까지 제출할 수 있습니다."
    if error:
        flash(request, error, "error")
        fallback_lang = language if language in allowed_languages else next(iter(allowed_languages))
        return render(
            request,
            conn,
            "submit.html",
            status_code=400,
            p=p,
            language=fallback_lang,
            source=source,
            allowed_languages=allowed_languages,
            is_lang_restricted=is_lang_restricted,
            active_submission=_get_active_submission(conn, user["id"]),
            ban_remaining=_get_submit_ban_remaining(user),
        )

    if user.get("submit_banned"):
        flash(request, "관리자에 의해 제출이 무기한 제한된 계정입니다.", "error")
        return render(
            request,
            conn,
            "submit.html",
            status_code=403,
            p=p,
            language=language,
            source=source,
            allowed_languages=allowed_languages,
            is_lang_restricted=is_lang_restricted,
            active_submission=_get_active_submission(conn, user["id"]),
            ban_remaining=_get_submit_ban_remaining(user),
        )

    ban_remaining = _get_submit_ban_remaining(user)
    if ban_remaining > 0:
        flash(
            request,
            f"관리자에 의해 제출이 제한된 상태입니다. {ban_remaining}초 후({user['submit_ban_until']}) 다시 제출할 수 있습니다.",
            "error",
        )
        return render(
            request,
            conn,
            "submit.html",
            status_code=403,
            p=p,
            language=language,
            source=source,
            allowed_languages=allowed_languages,
            is_lang_restricted=is_lang_restricted,
            active_submission=_get_active_submission(conn, user["id"]),
            ban_remaining=ban_remaining,
        )

    with _submit_lock:
        active_sub = _get_active_submission(conn, user["id"])
        if active_sub is not None:
            flash(
                request,
                f"채점 중인 제출(#{active_sub.id})이 있습니다. 채점이 끝난 후 다시 제출해 주세요.",
                "error",
            )
            return render(
                request,
                conn,
                "submit.html",
                status_code=409,
                p=p,
                language=language,
                source=source,
                allowed_languages=allowed_languages,
                is_lang_restricted=is_lang_restricted,
                active_submission=active_sub,
                ban_remaining=0,
            )
        with transaction(conn):
            conn.add(
                Submission(
                    problem_id=problem_id,
                    user_id=user["id"],
                    language=language,
                    source=source,
                    code_length=len(source.encode("utf-8")),
                    result="PD",
                    submitted_at=now(),
                )
            )
    request.session["last_language"] = language
    return RedirectResponse(f"/submissions?user={user['username']}", status_code=303)


# --------------------------------------------------------------------------- status


@router.get("/status")
def site_status(request: Request, conn: Session = Depends(get_db)):
    me = current_user(request, conn)
    is_admin = bool(me and me["is_admin"])
    cutoff = (datetime.now(config.get_tz()) - timedelta(seconds=JUDGEHOST_ONLINE_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")
    available_judges = (
        conn.scalar(
            select(func.count(Judgehost.hostname)).where(
                Judgehost.active == 1,
                Judgehost.polltime.is_not(None),
                Judgehost.polltime >= cutoff,
            )
        )
        or 0
    )
    total_judges = conn.scalar(select(func.count(Judgehost.hostname))) or 0

    if is_admin:
        problem_count = conn.scalar(select(func.count(Problem.id))) or 0
        submission_count = conn.scalar(select(func.count(Submission.id))) or 0
    else:
        problem_count = conn.scalar(select(func.count(Problem.id)).where(Problem.is_public == 1)) or 0
        submission_count = (
            conn.scalar(
                select(func.count(Submission.id))
                .join(Problem, Problem.id == Submission.problem_id)
                .where(Problem.is_public == 1)
            )
            or 0
        )

    user_count = conn.scalar(select(func.count(User.id))) or 0

    stats = {
        "available_judges": available_judges,
        "total_judges": total_judges,
        "problem_count": problem_count,
        "submission_count": submission_count,
        "user_count": user_count,
        "online_window_sec": JUDGEHOST_ONLINE_SECONDS,
    }
    return render(request, conn, "status.html", stats=stats)


# --------------------------------------------------------------------------- submissions


@router.get("/submissions")
def submission_list(
    request: Request,
    page: int = 1,
    problem_id: str = "",
    user: str = "",
    language: str = "",
    result: str = "",
    sort: str = "submitted_desc",
    conn: Session = Depends(get_db),
):
    me = current_user(request, conn)
    conds = []
    if not (me and me["is_admin"]):
        conds.append(Problem.is_public == 1)
    if problem_id.strip().isdigit():
        conds.append(Submission.problem_id == int(problem_id))
    if user.strip():
        conds.append(User.username == user.strip())
    if language in config.LANGUAGES:
        conds.append(Submission.language == language)
    if result in config.RESULTS:
        conds.append(Submission.result == result)

    sort_key = sort if sort in SUBMISSION_SORTS else "submitted_desc"
    order_cols = SUBMISSION_SORTS[sort_key][1]

    total = (
        conn.scalar(
            select(func.count(Submission.id))
            .select_from(Submission)
            .join(User, User.id == Submission.user_id)
            .join(Problem, Problem.id == Submission.problem_id)
            .where(*conds)
        )
        or 0
    )
    pg = paginate(total, page, STATUS_PAGE_SIZE)

    rows = conn.execute(
        select(
            Submission.id,
            Submission.problem_id,
            Submission.user_id,
            Submission.language,
            Submission.result,
            Submission.time_ms,
            Submission.memory_kb,
            Submission.code_length,
            Submission.submitted_at,
            User.username,
            Problem.title,
        )
        .join(User, User.id == Submission.user_id)
        .join(Problem, Problem.id == Submission.problem_id)
        .where(*conds)
        .order_by(*order_cols)
        .limit(STATUS_PAGE_SIZE)
        .offset(pg["offset"])
    ).mappings().all()

    progress = judging_progress(conn, [r["id"] for r in rows if r["result"] == "JG"])
    subs = [
        {**dict(r), "can_view": can_view_source(me, r["user_id"]), "progress": progress.get(r["id"])}
        for r in rows
    ]
    base_filters = {"problem_id": problem_id, "user": user, "language": language, "result": result}
    filters = {**base_filters, "sort": sort_key}
    query_dict = {k: v for k, v in base_filters.items() if v}
    if sort_key != "submitted_desc":
        query_dict["sort"] = sort_key
    query = urlencode(query_dict)

    def sort_href(asc_key: str, desc_key: str, default_key: str) -> str:
        next_key = desc_key if sort_key == asc_key else (asc_key if sort_key == desc_key else default_key)
        q = {k: v for k, v in base_filters.items() if v}
        if next_key != "submitted_desc":
            q["sort"] = next_key
        qs = urlencode(q)
        return f"/submissions?{qs}" if qs else "/submissions"

    sort_links = {
        "memory": sort_href("memory_asc", "memory_desc", "memory_asc"),
        "time": sort_href("time_asc", "time_desc", "time_asc"),
        "code": sort_href("code_asc", "code_desc", "code_asc"),
        "submitted": sort_href("submitted_asc", "submitted_desc", "submitted_desc"),
    }
    return render(
        request,
        conn,
        "submissions.html",
        subs=subs,
        pg=pg,
        filters=filters,
        query=query,
        sort_options=[(k, v[0]) for k, v in SUBMISSION_SORTS.items()],
        sort_links=sort_links,
    )


@router.get("/submissions/poll")
def submissions_poll(request: Request, ids: str = "", conn: Session = Depends(get_db)):
    id_list = [int(x) for x in re.findall(r"\d+", ids)][:100]
    if not id_list:
        return JSONResponse([])
    me = current_user(request, conn)
    conds = [Submission.id.in_(id_list)]
    if not (me and me["is_admin"]):
        conds.append(Problem.is_public == 1)
    rows = conn.execute(
        select(Submission.id, Submission.result, Submission.time_ms, Submission.memory_kb)
        .join(Problem, Problem.id == Submission.problem_id)
        .where(*conds)
    ).mappings().all()
    progress = judging_progress(conn, [r["id"] for r in rows if r["result"] == "JG"])
    items = []
    for r in rows:
        pct = progress.get(r["id"])
        label = config.RESULTS[r["result"]]["label"]
        if r["result"] == "JG" and pct is not None:
            label = f"{label} ({pct}%)"
        items.append({
            "id": r["id"],
            "result": r["result"],
            "label": label,
            "progress": pct,
            "cls": config.RESULTS[r["result"]]["cls"],
            "time_ms": r["time_ms"],
            "memory_kb": r["memory_kb"],
            "done": r["result"] not in ("PD", "JG"),
        })
    return JSONResponse(items)


@router.get("/submissions/{submission_id}")
def submission_detail(request: Request, submission_id: int, conn: Session = Depends(get_db)):
    me = current_user(request, conn)
    row = conn.execute(
        select(Submission, User.username, Problem.title, Problem.is_public)
        .join(User, User.id == Submission.user_id)
        .join(Problem, Problem.id == Submission.problem_id)
        .where(Submission.id == submission_id)
    ).first()
    if row is None or (not row.is_public and not (me and me["is_admin"])):
        raise HTTPException(404, "제출을 찾을 수 없습니다.")
    sub_obj = row.Submission
    sub = {
        "id": sub_obj.id,
        "problem_id": sub_obj.problem_id,
        "user_id": sub_obj.user_id,
        "language": sub_obj.language,
        "source": sub_obj.source,
        "code_length": sub_obj.code_length,
        "result": sub_obj.result,
        "time_ms": sub_obj.time_ms,
        "memory_kb": sub_obj.memory_kb,
        "submitted_at": sub_obj.submitted_at,
        "judged_at": sub_obj.judged_at,
        "username": row.username,
        "title": row.title,
        "is_public": row.is_public,
    }
    can_view = can_view_source(me, sub_obj.user_id)
    j = judging.latest_judging(conn, submission_id) if can_view else None
    runs = []
    if j is not None and me and me["is_admin"]:
        run_rows = conn.execute(
            select(JudgingRun, Testcase.rank, Testcase.is_sample)
            .outerjoin(Testcase, Testcase.id == JudgingRun.testcase_id)
            .where(JudgingRun.judging_id == j.id)
            .order_by(Testcase.rank, JudgingRun.id)
        ).all()
        runs = [
            {
                "id": r.JudgingRun.id,
                "judging_id": r.JudgingRun.judging_id,
                "testcase_id": r.JudgingRun.testcase_id,
                "runresult": r.JudgingRun.runresult,
                "runtime": r.JudgingRun.runtime,
                "memory_kb": r.JudgingRun.memory_kb,
                "output_error": r.JudgingRun.output_error,
                "output_system": r.JudgingRun.output_system,
                "output_diff": r.JudgingRun.output_diff,
                "created_at": r.JudgingRun.created_at,
                "rank": r.rank,
                "is_sample": r.is_sample,
            }
            for r in run_rows
        ]
    progress = judging_progress(conn, [submission_id]).get(submission_id) if sub_obj.result == "JG" else None
    return render(request, conn, "submission.html", sub=sub, can_view=can_view, judging=j, runs=runs, progress=progress)


# --------------------------------------------------------------------------- users & profile


def gravatar_url(email: str, username: str, size: int = 160) -> str:
    clean = (email or "").strip().lower()
    if clean:
        h = hashlib.sha256(clean.encode("utf-8")).hexdigest()
        return f"https://www.gravatar.com/avatar/{h}?s={size}&d=identicon"
    h = hashlib.sha256(username.strip().lower().encode("utf-8")).hexdigest()
    return f"https://www.gravatar.com/avatar/{h}?s={size}&d=identicon&f=y"


def build_streak_data(conn: Session, user_id: int, *, public_only: bool = False) -> dict:
    today = db_mod.today()
    start_365 = today - timedelta(days=364)
    grid_start = start_365 - timedelta(days=(start_365.weekday() + 1) % 7)

    day_expr = func.substr(Submission.submitted_at, 1, 10).label("d")
    stmt = select(
        day_expr,
        func.count(Submission.id).label("total"),
        func.coalesce(func.sum(case((Submission.result == "AC", 1), else_=0)), 0).label("ac"),
    ).select_from(Submission)
    if public_only:
        stmt = stmt.join(Problem, Problem.id == Submission.problem_id).where(Problem.is_public == 1)
    stmt = stmt.where(Submission.user_id == user_id).group_by(day_expr).order_by(day_expr)

    daily: dict[str, tuple[int, int]] = {}
    all_ac_dates: list[date] = []
    for d_str, total_cnt, ac_cnt in conn.execute(stmt):
        daily[d_str] = (total_cnt, ac_cnt)
        if ac_cnt > 0:
            try:
                all_ac_dates.append(date.fromisoformat(d_str))
            except ValueError:
                pass

    longest = 0
    run = 0
    prev: date | None = None
    for d in all_ac_dates:
        if prev is not None and (d - prev).days == 1:
            run += 1
        else:
            run = 1
        if run > longest:
            longest = run
        prev = d

    current = 0
    ac_set = set(all_ac_dates)
    cursor = today if today in ac_set else (today - timedelta(days=1))
    while cursor in ac_set:
        current += 1
        cursor -= timedelta(days=1)

    weeks: list[list[dict]] = []
    month_labels: list[dict] = []
    last_month = None
    cur = grid_start
    col = 0
    year_submits = 0
    year_ac_days = 0
    while cur <= today:
        week: list[dict] = []
        month_shown = False
        for _ in range(7):
            ds = cur.isoformat()
            in_range = start_365 <= cur <= today
            total, ac = daily.get(ds, (0, 0))
            if in_range:
                year_submits += total
                if ac > 0:
                    year_ac_days += 1
                if not month_shown and cur.month != last_month and cur.day <= 7:
                    month_labels.append({"col": col, "label": f"{cur.month}월"})
                    last_month = cur.month
                    month_shown = True
            if not in_range or total == 0:
                level = 0
            elif ac == 0:
                level = 1
            elif ac == 1:
                level = 2
            elif ac <= 3:
                level = 3
            else:
                level = 4
            week.append({
                "date": ds,
                "in_range": in_range,
                "total": total,
                "ac": ac,
                "level": level,
            })
            cur += timedelta(days=1)
        weeks.append(week)
        col += 1

    return {
        "weeks": weeks,
        "month_labels": month_labels,
        "current": current,
        "longest": longest,
        "year_submits": year_submits,
        "year_ac_days": year_ac_days,
    }


@router.get("/users/{username}")
def user_profile(request: Request, username: str, conn: Session = Depends(get_db)):
    me = current_user(request, conn)
    profile = conn.scalar(select(User).where(User.username == username))
    if profile is None:
        raise HTTPException(404, "사용자를 찾을 수 없습니다.")

    public_only = not (me and me["is_admin"])
    pub_cond = [Problem.is_public == 1] if public_only else []

    ac_exists = exists().where(
        Submission.user_id == profile.id,
        Submission.problem_id == Problem.id,
        Submission.result == "AC",
    )
    any_exists = exists().where(
        Submission.user_id == profile.id,
        Submission.problem_id == Problem.id,
    )

    solved = conn.execute(
        select(Problem.id, Problem.title).where(ac_exists, *pub_cond).order_by(Problem.id)
    ).mappings().all()

    failed = conn.execute(
        select(Problem.id, Problem.title).where(any_exists, ~ac_exists, *pub_cond).order_by(Problem.id)
    ).mappings().all()

    lang_rows = conn.execute(
        select(
            Submission.language,
            func.count(Submission.id).label("total"),
            func.coalesce(func.sum(case((Submission.result == "AC", 1), else_=0)), 0).label("ac"),
            func.count(distinct(case((Submission.result == "AC", Submission.problem_id), else_=None))).label(
                "solved_problems"
            ),
        )
        .join(Problem, Problem.id == Submission.problem_id)
        .where(Submission.user_id == profile.id, *pub_cond)
        .group_by(Submission.language)
        .order_by(func.count(Submission.id).desc(), Submission.language)
    ).mappings().all()

    total_submits = sum(r["total"] for r in lang_rows)
    languages = [
        {
            "id": r["language"],
            "name": config.LANGUAGES.get(r["language"], {}).get("name", r["language"]),
            "total": r["total"],
            "ac": r["ac"],
            "solved_problems": r["solved_problems"],
            "pct": round(r["total"] * 100 / total_submits, 1) if total_submits else 0.0,
        }
        for r in lang_rows
    ]

    streak = build_streak_data(conn, profile.id, public_only=public_only)
    avatar = gravatar_url(profile.email, profile.username, size=180)
    is_me = bool(me and me["id"] == profile.id)

    target_author = profile.username.lower()
    authored_candidates = conn.execute(
        select(Problem.id, Problem.title, Problem.author)
        .where(Problem.author != "", *pub_cond)
        .order_by(Problem.id)
    ).mappings().all()
    authored = [
        r for r in authored_candidates
        if any(a.lower() == target_author for a in parse_author_names(r["author"]))
    ]

    submit_ban_remaining = _get_submit_ban_remaining({"submit_ban_until": profile.submit_ban_until})
    if profile.login_banned or profile.submit_banned:
        is_restricted = True
        restriction_message = "이 사용자는 무기한 제한되었습니다."
    elif submit_ban_remaining > 0:
        is_restricted = True
        restriction_message = f"이 사용자는 {profile.submit_ban_until}까지 제한되었습니다."
    else:
        is_restricted = False
        restriction_message = ""

    return render(
        request,
        conn,
        "user.html",
        profile=profile,
        avatar=avatar,
        is_me=is_me,
        solved=solved,
        failed=failed,
        authored=authored,
        languages=languages,
        total_submits=total_submits,
        streak=streak,
        is_restricted=is_restricted,
        restriction_message=restriction_message,
    )


@router.get("/settings/profile")
def profile_settings_form(request: Request, conn: Session = Depends(get_db)):
    me = require_user(request, conn)
    row = conn.get(User, me["id"])
    assert row is not None
    avatar = gravatar_url(row.email, row.username, size=160)
    return render(request, conn, "profile_settings.html", profile=row, avatar=avatar)


@router.post("/settings/profile")
def profile_settings_save(
    request: Request,
    email: str = Form(""),
    bio: str = Form(""),
    conn: Session = Depends(get_db),
):
    me = require_user(request, conn)
    email = email.strip()[:120]
    bio = bio.replace("\r\n", "\n").strip()[:500]
    with transaction(conn):
        u = conn.get(User, me["id"])
        if u is not None:
            u.email = email
            u.bio = bio
    flash(request, "프로필이 저장되었습니다.", "success")
    return RedirectResponse(f"/users/{me['username']}", status_code=303)


# --------------------------------------------------------------------------- auth


def _safe_next(next_url: str) -> str:
    return safe_next_url(next_url)


@router.get("/login")
def login_form(request: Request, next: str = "/", conn: Session = Depends(get_db)):
    return render(request, conn, "login.html", next=_safe_next(next))


@router.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
    conn: Session = Depends(get_db),
):
    uname = username.strip()
    ratelimit.check_rate_limit("login", ratelimit.client_ip(request), limit=10, window_seconds=60)
    if uname:
        ratelimit.check_rate_limit("login_user", uname.lower()[:64], limit=15, window_seconds=300)
    if len(password) > MAX_PASSWORD_LEN:
        flash(request, "아이디 또는 비밀번호가 올바르지 않습니다.", "error")
        return render(request, conn, "login.html", next=_safe_next(next), username=uname)
    user_obj = conn.scalar(select(User).where(User.username == uname))
    if user_obj is None or not verify_password(password, user_obj.password_hash):
        flash(request, "아이디 또는 비밀번호가 올바르지 않습니다.", "error")
        return render(request, conn, "login.html", next=_safe_next(next), username=uname)
    if user_obj.login_banned:
        flash(request, "로그인이 제한된 계정입니다.", "error")
        return render(request, conn, "login.html", status_code=403, next=_safe_next(next), username=uname)
    pw_hash = user_obj.password_hash
    if needs_rehash(pw_hash):
        pw_hash = hash_password(password)
        with transaction(conn):
            user_obj.password_hash = pw_hash
    login_session(request, user_obj.id, pw_hash)
    return RedirectResponse(_safe_next(next), status_code=303)


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@router.get("/register")
def register_form(request: Request, conn: Session = Depends(get_db)):
    first = (conn.scalar(select(func.count(User.id))) or 0) == 0
    if not first and not config.get_site_config()["allow_register"]:
        raise HTTPException(403, "현재 회원가입이 비활성화되어 있습니다.")
    return render(request, conn, "register.html", first=first)


@router.post("/register")
def register(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    password2: str = Form(...),
    conn: Session = Depends(get_db),
):
    ratelimit.check_rate_limit("register", ratelimit.client_ip(request), limit=10, window_seconds=3600)
    username = username.strip()
    first = (conn.scalar(select(func.count(User.id))) or 0) == 0
    if not first and not config.get_site_config()["allow_register"]:
        raise HTTPException(403, "현재 회원가입이 비활성화되어 있습니다.")
    error = None
    if not USERNAME_RE.match(username):
        error = "아이디는 영문/숫자/밑줄 3~20자여야 합니다."
    elif len(password) < MIN_PASSWORD_LEN:
        error = f"비밀번호는 {MIN_PASSWORD_LEN}자 이상이어야 합니다."
    elif len(password) > MAX_PASSWORD_LEN:
        error = f"비밀번호는 최대 {MAX_PASSWORD_LEN}자까지 입력할 수 있습니다."
    elif password != password2:
        error = "비밀번호가 일치하지 않습니다."
    elif conn.scalar(select(User.id).where(User.username == username)) is not None:
        error = "이미 사용 중인 아이디입니다."
    if error:
        flash(request, error, "error")
        return render(request, conn, "register.html", first=first, username=username)

    pw_hash = hash_password(password)
    try:
        with transaction(conn):
            first = (conn.scalar(select(func.count(User.id))) or 0) == 0
            if not first and not config.get_site_config()["allow_register"]:
                raise HTTPException(403, "현재 회원가입이 비활성화되어 있습니다.")
            u = User(
                username=username,
                password_hash=pw_hash,
                is_admin=1 if first else 0,
                created_at=now(),
            )
            conn.add(u)
            conn.flush()
            uid = u.id
    except IntegrityError:
        flash(request, "이미 사용 중인 아이디입니다.", "error")
        return render(request, conn, "register.html", first=False, username=username)

    login_session(request, uid, pw_hash)
    flash(request, "가입을 환영합니다!" + (" 첫 번째 사용자이므로 관리자 권한이 부여되었습니다." if first else ""), "success")
    return RedirectResponse("/", status_code=303)
