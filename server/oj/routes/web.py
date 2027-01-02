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

from .. import assets, config, db as db_mod, judging, mailer, ratelimit, sources as src_svc, testcases
from ..db import get_db, now, transaction
from ..markdown_render import render_markdown
from ..models import EmailToken, Judgehost, Judging, JudgingRun, Problem, ProblemCopyrightContact, Submission, Testcase, User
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
    user_needs_account_setup,
    user_needs_privacy_consent,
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


def withdrawn_username(user_id: int) -> str:
    """Return the anonymized placeholder username stored for a withdrawn user."""
    return f"__withdrawn_{int(user_id)}"


def find_authored_problems(conn: Session, username: str) -> list[Problem]:
    """Return all problems whose author list includes username (case-insensitive)."""
    target = (username or "").strip().lower()
    if not target:
        return []
    candidates = conn.scalars(select(Problem).where(Problem.author != "")).all()
    return [
        p for p in candidates
        if any(a.lower() == target for a in parse_author_names(p.author))
    ]


def replace_problem_author(problem: Problem, old_username: str, new_username: str) -> None:
    """Replace old_username token in problem.author with new_username (preserving other authors)."""
    target = (old_username or "").strip().lower()
    if not target:
        return
    updated: list[str] = []
    seen: set[str] = set()
    for name in parse_author_names(problem.author):
        mapped = new_username if name.lower() == target else name
        key = mapped.lower()
        if key not in seen:
            seen.add(key)
            updated.append(mapped)
    problem.author = ", ".join(updated)


def purge_copyright_contacts_if_no_problems(conn: Session, author_names: list[str]) -> int:
    """Purge separated copyright emails for withdrawn authors who no longer have any problems.

    Must be called after deleting a problem inside the same transaction.
    """
    if not author_names:
        return 0
    seen_ids: set[int] = set()
    purged = 0
    ts = now()
    for raw_name in author_names:
        name = (raw_name or "").strip()
        if not name:
            continue
        u = conn.scalar(select(User).where(User.username == name, User.is_deleted == 1))
        if u is None or u.id in seen_ids:
            continue
        seen_ids.add(u.id)
        if find_authored_problems(conn, u.username):
            continue
        contacts = conn.scalars(
            select(ProblemCopyrightContact).where(
                ProblemCopyrightContact.user_id == u.id,
                ProblemCopyrightContact.deleted_at.is_(None),
            )
        ).all()
        for c in contacts:
            c.email = ""
            c.deleted_at = ts
            purged += 1
    return purged


def resolve_problem_authors(conn: Session, raw: str | None) -> list[dict]:
    authors: list[dict] = []
    for name in parse_author_names(raw):
        u = conn.scalar(select(User).where(User.username == name))
        if u is not None:
            if u.is_deleted:
                authors.append({"name": config.WITHDRAWN_USER_LABEL, "is_deleted": True, "url": None})
            else:
                authors.append({"name": u.username, "is_deleted": False, "url": f"/users/{quote(u.username, safe='')}"})
        else:
            authors.append({"name": name, "is_deleted": False, "url": None})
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

    user_count = conn.scalar(select(func.count(User.id)).where(User.is_deleted == 0)) or 0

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
        conds.append(User.is_deleted == 0)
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
            User.is_deleted.label("user_is_deleted"),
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
        select(Submission, User.username, User.is_deleted.label("user_is_deleted"), Problem.title, Problem.is_public)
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
        "user_is_deleted": bool(row.user_is_deleted),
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
    if profile.is_deleted:
        raise HTTPException(404, "탈퇴한 사용자입니다.")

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
    ec = config.get_email_config()
    authored_count = len(find_authored_problems(conn, row.username))
    return render(
        request,
        conn,
        "profile_settings.html",
        profile=row,
        avatar=avatar,
        email_enabled=ec["enabled"],
        has_password=bool((row.password_hash or "").strip()),
        email_required=config.is_email_verification_required() or config.is_account_setup_required(),
        has_authored_problems=authored_count > 0,
        authored_problem_count=authored_count,
    )


@router.post("/settings/withdraw")
def withdraw_account(request: Request, conn: Session = Depends(get_db)):
    """Immediately withdraw the currently logged-in user (soft delete, PII purge, copyright email separation)."""
    me = require_user(request, conn)
    with transaction(conn):
        u = conn.get(User, me["id"])
        if u is None or u.is_deleted:
            request.session.clear()
            return RedirectResponse("/", status_code=303)

        ts = now()
        orig_username = u.username
        orig_email = (u.email or "").strip().lower()
        anon_username = withdrawn_username(u.id)

        authored_problems = find_authored_problems(conn, orig_username)
        # Separate original email ONLY if the user has authored 1 or more problems
        if authored_problems and orig_email:
            conn.add(
                ProblemCopyrightContact(
                    user_id=u.id,
                    email=orig_email,
                    created_at=ts,
                    deleted_at=None,
                )
            )

        # Anonymize author reference on authored problems so future users cannot inherit them
        for prob in authored_problems:
            replace_problem_author(prob, orig_username, anon_username)

        # Delete any issued email tokens containing the user's email
        tokens = conn.scalars(select(EmailToken).where(EmailToken.user_id == u.id)).all()
        for tok in tokens:
            conn.delete(tok)

        # Purge PII fields while preserving the users.id PK for FK integrity
        u.username = anon_username
        u.password_hash = ""
        u.email = ""
        u.email_verified = 0
        u.email_verified_at = None
        u.bio = ""
        u.is_admin = 0
        u.submit_ban_until = None
        u.submit_banned = 0
        u.login_banned = 1
        u.privacy_policy_version = ""
        u.privacy_policy_agreed_at = None
        u.is_deleted = 1
        u.deleted_at = ts

    request.session.clear()
    flash(request, "회원 탈퇴가 완료되었습니다. 그동안 이용해 주셔서 감사합니다.", "info")
    return RedirectResponse("/", status_code=303)


@router.post("/settings/profile")
def profile_settings_save(
    request: Request,
    email: str = Form(""),
    bio: str = Form(""),
    conn: Session = Depends(get_db),
):
    me = require_user(request, conn)
    email = email.strip().lower()[:120]
    bio = bio.replace("\r\n", "\n").strip()[:500]
    ec = config.get_email_config()

    u = conn.get(User, me["id"])
    if u is None:
        raise HTTPException(404, "사용자를 찾을 수 없습니다.")

    old_email = (u.email or "").strip().lower()
    email_changed = email != old_email

    if email_changed and email:
        ok, err = config.is_email_allowed(email)
        if not ok:
            flash(request, err or "허용되지 않은 이메일 주소입니다.", "error")
            return RedirectResponse("/settings/profile", status_code=303)
        dup = conn.scalar(
            select(User.id).where(func.lower(User.email) == email, User.id != me["id"])
        )
        if dup is not None:
            flash(request, "이미 다른 계정에서 사용 중인 이메일 주소입니다.", "error")
            return RedirectResponse("/settings/profile", status_code=303)
    elif email_changed and not email and (ec["require_verification_on_signup"] or ec["require_account_setup"]):
        flash(request, "현재 시스템 설정상 이메일 주소는 비워둘 수 없습니다.", "error")
        return RedirectResponse("/settings/profile", status_code=303)

    with transaction(conn):
        u.email = email
        u.bio = bio
        if email_changed:
            u.email_verified = 0
            u.email_verified_at = None

    if email_changed and email and ec["enabled"]:
        try:
            ratelimit.check_rate_limit("verify_email", f"u:{me['id']}", limit=5, window_seconds=600)
            mailer.send_verification_email(request, conn, user_id=u.id, username=u.username, email=email)
            flash(request, "프로필이 저장되었으며 새 이메일 주소로 인증 메일을 발송했습니다.", "success")
        except HTTPException:
            flash(request, "프로필은 저장되었지만 인증 메일 재발송 한도를 초과했습니다. 잠시 후 다시 시도해 주세요.", "error")
        except mailer.EmailDeliveryError as exc:
            flash(request, f"프로필은 저장되었지만 인증 메일 발송에 실패했습니다: {exc}", "error")
    else:
        flash(request, "프로필이 저장되었습니다.", "success")
    return RedirectResponse(f"/users/{me['username']}", status_code=303)


@router.post("/settings/password")
def password_change_save(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    new_password2: str = Form(""),
    next: str = Form("/settings/profile"),
    conn: Session = Depends(get_db),
):
    me = require_user(request, conn)
    ratelimit.check_rate_limit("pw_change", f"u:{me['id']}", limit=10, window_seconds=300)
    target = _safe_next(next)
    u = conn.get(User, me["id"])
    if u is None:
        raise HTTPException(404, "사용자를 찾을 수 없습니다.")

    has_pw = bool((u.password_hash or "").strip())
    if has_pw and not verify_password(current_password, u.password_hash):
        flash(request, "현재 비밀번호가 올바르지 않습니다.", "error")
        return RedirectResponse(target, status_code=303)
    if len(new_password) < MIN_PASSWORD_LEN:
        flash(request, f"새 비밀번호는 {MIN_PASSWORD_LEN}자 이상이어야 합니다.", "error")
        return RedirectResponse(target, status_code=303)
    if len(new_password) > MAX_PASSWORD_LEN:
        flash(request, f"새 비밀번호는 최대 {MAX_PASSWORD_LEN}자까지 입력할 수 있습니다.", "error")
        return RedirectResponse(target, status_code=303)
    if new_password != new_password2:
        flash(request, "새 비밀번호가 일치하지 않습니다.", "error")
        return RedirectResponse(target, status_code=303)

    pw_hash = hash_password(new_password)
    with transaction(conn):
        u.password_hash = pw_hash
    login_session(request, u.id, pw_hash)
    flash(request, "비밀번호가 변경되었습니다.", "success")
    return RedirectResponse(target, status_code=303)


@router.get("/settings/setup")
def account_setup_form(request: Request, conn: Session = Depends(get_db)):
    me = require_user(request, conn)
    u = conn.get(User, me["id"])
    assert u is not None
    ec = config.get_email_config()
    needs_password = not bool((u.password_hash or "").strip())
    needs_email = not bool((u.email or "").strip())
    needs_verify = bool(ec["enabled"] and ec["require_verification_on_signup"] and not u.email_verified)
    if not (needs_password or needs_email or needs_verify):
        return RedirectResponse("/", status_code=303)
    return render(
        request,
        conn,
        "account_setup.html",
        profile=u,
        email_enabled=ec["enabled"],
        needs_password=needs_password,
        needs_email=needs_email,
        needs_verify=needs_verify,
    )


@router.post("/settings/setup")
def account_setup_save(
    request: Request,
    email: str = Form(""),
    new_password: str = Form(""),
    new_password2: str = Form(""),
    conn: Session = Depends(get_db),
):
    me = require_user(request, conn)
    u = conn.get(User, me["id"])
    if u is None:
        raise HTTPException(404, "사용자를 찾을 수 없습니다.")
    ec = config.get_email_config()
    needs_password = not bool((u.password_hash or "").strip())
    old_email = (u.email or "").strip().lower()
    email_clean = email.strip().lower()[:120]

    errors: list[str] = []
    if needs_password:
        if len(new_password) < MIN_PASSWORD_LEN:
            errors.append(f"비밀번호는 {MIN_PASSWORD_LEN}자 이상이어야 합니다.")
        elif len(new_password) > MAX_PASSWORD_LEN:
            errors.append(f"비밀번호는 최대 {MAX_PASSWORD_LEN}자까지 입력할 수 있습니다.")
        elif new_password != new_password2:
            errors.append("비밀번호가 일치하지 않습니다.")

    if not email_clean:
        errors.append("이메일 주소를 입력해 주세요.")
    elif email_clean != old_email:
        ok, err = config.is_email_allowed(email_clean)
        if not ok:
            errors.append(err or "허용되지 않은 이메일 주소입니다.")
        elif conn.scalar(select(User.id).where(func.lower(User.email) == email_clean, User.id != u.id)) is not None:
            errors.append("이미 다른 계정에서 사용 중인 이메일 주소입니다.")

    if errors:
        for msg in errors:
            flash(request, msg, "error")
        return RedirectResponse("/settings/setup", status_code=303)

    new_hash = u.password_hash
    email_changed = email_clean != old_email
    with transaction(conn):
        if needs_password:
            new_hash = hash_password(new_password)
            u.password_hash = new_hash
        if email_changed:
            u.email = email_clean
            u.email_verified = 0
            u.email_verified_at = None

    if needs_password:
        login_session(request, u.id, new_hash)

    if ec["enabled"] and (email_changed or (ec["require_verification_on_signup"] and not u.email_verified)):
        try:
            ratelimit.check_rate_limit("verify_email", f"u:{u.id}", limit=5, window_seconds=600)
            mailer.send_verification_email(request, conn, user_id=u.id, username=u.username, email=email_clean)
            flash(request, "설정을 저장하고 인증 메일을 발송했습니다. 메일함의 링크를 클릭해 주세요.", "success")
        except HTTPException:
            flash(request, "인증 메일 발송 한도를 초과했습니다. 잠시 후 다시 시도해 주세요.", "error")
        except mailer.EmailDeliveryError as exc:
            flash(request, f"설정은 저장되었지만 인증 메일 발송에 실패했습니다: {exc}", "error")
        return RedirectResponse("/settings/setup", status_code=303)

    flash(request, "계정 설정이 완료되었습니다.", "success")
    return RedirectResponse("/", status_code=303)


# --------------------------------------------------------------------------- auth


def _safe_next(next_url: str) -> str:
    return safe_next_url(next_url)


@router.get("/login")
def login_form(request: Request, next: str = "/", conn: Session = Depends(get_db)):
    ec = config.get_email_config()
    return render(request, conn, "login.html", next=_safe_next(next), email_enabled=ec["enabled"])


@router.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
    conn: Session = Depends(get_db),
):
    ec = config.get_email_config()
    uname = username.strip()
    ratelimit.check_rate_limit("login", ratelimit.client_ip(request), limit=10, window_seconds=60)
    if uname:
        ratelimit.check_rate_limit("login_user", uname.lower()[:64], limit=15, window_seconds=300)
    if len(password) > MAX_PASSWORD_LEN:
        flash(request, "아이디 또는 비밀번호가 올바르지 않습니다.", "error")
        return render(request, conn, "login.html", next=_safe_next(next), username=uname, email_enabled=ec["enabled"])
    user_obj = conn.scalar(select(User).where(User.username == uname))
    if user_obj is None or user_obj.is_deleted or not verify_password(password, user_obj.password_hash):
        flash(request, "아이디 또는 비밀번호가 올바르지 않습니다.", "error")
        return render(request, conn, "login.html", next=_safe_next(next), username=uname, email_enabled=ec["enabled"])
    if user_obj.login_banned:
        flash(request, "로그인이 제한된 계정입니다.", "error")
        return render(request, conn, "login.html", status_code=403, next=_safe_next(next), username=uname, email_enabled=ec["enabled"])
    pw_hash = user_obj.password_hash
    if needs_rehash(pw_hash):
        pw_hash = hash_password(password)
        with transaction(conn):
            user_obj.password_hash = pw_hash
    login_session(request, user_obj.id, pw_hash)
    user_info = {
        "email": user_obj.email or "",
        "email_verified": int(user_obj.email_verified or 0),
        "has_password": bool((pw_hash or "").strip()),
        "privacy_policy_version": user_obj.privacy_policy_version or "",
    }
    if user_needs_account_setup(user_info):
        flash(request, "계속 이용하려면 이메일 및 비밀번호 설정(또는 인증)을 완료해 주세요.", "info")
        return RedirectResponse("/settings/setup", status_code=303)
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
    ec = config.get_email_config()
    email_required = bool(
        not first and (ec["require_verification_on_signup"] or ec["require_account_setup"])
    )
    return render(
        request,
        conn,
        "register.html",
        first=first,
        email_enabled=ec["enabled"],
        email_required=email_required,
    )


@router.post("/register")
def register(
    request: Request,
    username: str = Form(...),
    email: str = Form(""),
    password: str = Form(...),
    password2: str = Form(...),
    agree_privacy: str = Form(""),
    conn: Session = Depends(get_db),
):
    ratelimit.check_rate_limit("register", ratelimit.client_ip(request), limit=10, window_seconds=3600)
    username = username.strip()
    email_clean = email.strip().lower()[:120]
    first = (conn.scalar(select(func.count(User.id))) or 0) == 0
    if not first and not config.get_site_config()["allow_register"]:
        raise HTTPException(403, "현재 회원가입이 비활성화되어 있습니다.")
    ec = config.get_email_config()
    email_required = bool(
        not first and (ec["require_verification_on_signup"] or ec["require_account_setup"])
    )
    privacy_agreed = (
        agree_privacy.strip().lower() in ("1", "true", "on", "yes")
        if isinstance(agree_privacy, str)
        else False
    )
    error = None
    if not USERNAME_RE.match(username):
        error = "아이디는 영문/숫자/밑줄 3~20자여야 합니다."
    elif not privacy_agreed:
        error = "만 14세 이상 확인 및 이용약관·개인정보 처리방침에 동의해 주세요."
    elif email_required and not email_clean:
        error = "이메일 주소를 입력해 주세요."
    elif email_clean:
        ok, email_err = config.is_email_allowed(email_clean)
        if not ok:
            error = email_err
    if error is None and len(password) < MIN_PASSWORD_LEN:
        error = f"비밀번호는 {MIN_PASSWORD_LEN}자 이상이어야 합니다."
    elif error is None and len(password) > MAX_PASSWORD_LEN:
        error = f"비밀번호는 최대 {MAX_PASSWORD_LEN}자까지 입력할 수 있습니다."
    elif error is None and password != password2:
        error = "비밀번호가 일치하지 않습니다."
    elif error is None and conn.scalar(select(User.id).where(User.username == username)) is not None:
        error = "이미 사용 중인 아이디입니다."
    elif error is None and email_clean and conn.scalar(select(User.id).where(func.lower(User.email) == email_clean)) is not None:
        error = "이미 사용 중인 이메일 주소입니다."
    if error:
        flash(request, error, "error")
        return render(
            request,
            conn,
            "register.html",
            first=first,
            username=username,
            email=email_clean,
            email_enabled=ec["enabled"],
            email_required=email_required,
        )

    pw_hash = hash_password(password)
    try:
        with transaction(conn):
            first = (conn.scalar(select(func.count(User.id))) or 0) == 0
            if not first and not config.get_site_config()["allow_register"]:
                raise HTTPException(403, "현재 회원가입이 비활성화되어 있습니다.")
            u = User(
                username=username,
                password_hash=pw_hash,
                email=email_clean,
                email_verified=0,
                is_admin=1 if first else 0,
                privacy_policy_version=config.PRIVACY_POLICY_VERSION if privacy_agreed else "",
                privacy_policy_agreed_at=now() if privacy_agreed else None,
                created_at=now(),
            )
            conn.add(u)
            conn.flush()
            uid = u.id
    except IntegrityError:
        flash(request, "이미 사용 중인 아이디입니다.", "error")
        return render(
            request,
            conn,
            "register.html",
            first=False,
            username=username,
            email=email_clean,
            email_enabled=ec["enabled"],
            email_required=email_required,
        )

    login_session(request, uid, pw_hash)

    if ec["enabled"] and email_clean:
        try:
            mailer.send_verification_email(request, conn, user_id=uid, username=username, email=email_clean)
            flash(
                request,
                "가입을 환영합니다! 이메일로 인증 링크를 발송했습니다."
                + (" 첫 번째 사용자이므로 관리자 권한이 부여되었습니다." if first else ""),
                "success",
            )
        except mailer.EmailDeliveryError as exc:
            flash(request, f"가입은 완료되었지만 인증 메일 발송에 실패했습니다: {exc}", "error")
        if ec["require_verification_on_signup"] and not first:
            return RedirectResponse("/settings/setup", status_code=303)
        return RedirectResponse("/", status_code=303)

    flash(request, "가입을 환영합니다!" + (" 첫 번째 사용자이므로 관리자 권한이 부여되었습니다." if first else ""), "success")
    return RedirectResponse("/", status_code=303)


@router.get("/verify-email")
def verify_email(request: Request, token: str = "", conn: Session = Depends(get_db)):
    tok = mailer.consume_email_token(conn, token, "verify_email")
    if tok is None:
        flash(request, "유효하지 않거나 만료된 인증 링크입니다.", "error")
        return RedirectResponse("/", status_code=303)
    with transaction(conn):
        u = conn.get(User, tok.user_id)
        if u is None or u.is_deleted:
            flash(request, "사용자를 찾을 수 없습니다.", "error")
            return RedirectResponse("/", status_code=303)
        u.email = tok.email
        u.email_verified = 1
        u.email_verified_at = now()
    flash(request, "이메일 인증이 완료되었습니다.", "success")
    if current_user(request, conn) is not None:
        return RedirectResponse("/", status_code=303)
    return RedirectResponse("/login", status_code=303)


@router.post("/verify-email/resend")
def resend_verification_email(request: Request, next: str = "/settings/setup", conn: Session = Depends(get_db)):
    me = require_user(request, conn)
    target = _safe_next(next)
    ratelimit.check_rate_limit("verify_email_ip", ratelimit.client_ip(request), limit=10, window_seconds=600)
    ratelimit.check_rate_limit("verify_email", f"u:{me['id']}", limit=3, window_seconds=600)
    u = conn.get(User, me["id"])
    if u is None:
        raise HTTPException(404, "사용자를 찾을 수 없습니다.")
    email = (u.email or "").strip().lower()
    if not email:
        flash(request, "등록된 이메일 주소가 없습니다.", "error")
        return RedirectResponse(target, status_code=303)
    if u.email_verified:
        flash(request, "이미 인증된 이메일 주소입니다.", "info")
        return RedirectResponse(target, status_code=303)
    try:
        mailer.send_verification_email(request, conn, user_id=u.id, username=u.username, email=email)
        flash(request, "인증 메일을 다시 발송했습니다. 메일함을 확인해 주세요.", "success")
    except mailer.EmailDeliveryError as exc:
        flash(request, f"인증 메일 발송에 실패했습니다: {exc}", "error")
    return RedirectResponse(target, status_code=303)


@router.get("/forgot-password")
def forgot_password_form(request: Request, conn: Session = Depends(get_db)):
    ec = config.get_email_config()
    if not ec["enabled"]:
        raise HTTPException(404, "이메일 기반 비밀번호 재설정이 비활성화되어 있습니다.")
    return render(request, conn, "forgot_password.html")


@router.post("/forgot-password")
def forgot_password_submit(
    request: Request,
    identifier: str = Form(""),
    conn: Session = Depends(get_db),
):
    ec = config.get_email_config()
    if not ec["enabled"]:
        raise HTTPException(404, "이메일 기반 비밀번호 재설정이 비활성화되어 있습니다.")
    ratelimit.check_rate_limit("forgot_pw", ratelimit.client_ip(request), limit=5, window_seconds=600)
    ident = identifier.strip()
    if ident:
        ratelimit.check_rate_limit("forgot_pw_id", ident.lower()[:120], limit=3, window_seconds=600)
        u = conn.scalar(
            select(User).where(
                User.is_deleted == 0,
                or_(User.username == ident, func.lower(User.email) == ident.lower()),
            )
        )
        if u is not None and (u.email or "").strip():
            try:
                mailer.send_password_reset_email(
                    request, conn, user_id=u.id, username=u.username, email=u.email.strip().lower()
                )
            except mailer.EmailDeliveryError:
                pass
    flash(request, "입력하신 정보와 일치하는 계정이 있다면 비밀번호 재설정 메일을 발송했습니다.", "info")
    return RedirectResponse("/login", status_code=303)


@router.get("/reset-password")
def reset_password_form(request: Request, token: str = "", conn: Session = Depends(get_db)):
    tok = mailer.peek_email_token(conn, token, "reset_password")
    if tok is None:
        flash(request, "유효하지 않거나 만료된 비밀번호 재설정 링크입니다.", "error")
        return RedirectResponse("/login", status_code=303)
    return render(request, conn, "reset_password.html", token=token)


@router.post("/reset-password")
def reset_password_submit(
    request: Request,
    token: str = Form(""),
    new_password: str = Form(""),
    new_password2: str = Form(""),
    conn: Session = Depends(get_db),
):
    ratelimit.check_rate_limit("reset_pw", ratelimit.client_ip(request), limit=10, window_seconds=600)
    tok = mailer.peek_email_token(conn, token, "reset_password")
    if tok is None:
        flash(request, "유효하지 않거나 만료된 비밀번호 재설정 링크입니다.", "error")
        return RedirectResponse("/login", status_code=303)
    if len(new_password) < MIN_PASSWORD_LEN:
        flash(request, f"비밀번호는 {MIN_PASSWORD_LEN}자 이상이어야 합니다.", "error")
        return render(request, conn, "reset_password.html", token=token)
    if len(new_password) > MAX_PASSWORD_LEN:
        flash(request, f"비밀번호는 최대 {MAX_PASSWORD_LEN}자까지 입력할 수 있습니다.", "error")
        return render(request, conn, "reset_password.html", token=token)
    if new_password != new_password2:
        flash(request, "비밀번호가 일치하지 않습니다.", "error")
        return render(request, conn, "reset_password.html", token=token)

    consumed = mailer.consume_email_token(conn, token, "reset_password")
    if consumed is None:
        flash(request, "유효하지 않거나 만료된 비밀번호 재설정 링크입니다.", "error")
        return RedirectResponse("/login", status_code=303)
    pw_hash = hash_password(new_password)
    with transaction(conn):
        u = conn.get(User, consumed.user_id)
        if u is None or u.is_deleted:
            flash(request, "사용자를 찾을 수 없습니다.", "error")
            return RedirectResponse("/login", status_code=303)
        u.password_hash = pw_hash
    flash(request, "비밀번호가 재설정되었습니다. 새 비밀번호로 로그인해 주세요.", "success")
    return RedirectResponse("/login", status_code=303)


# --------------------------------------------------------------------------- privacy policy


@router.get("/privacy")
def privacy_policy(request: Request, conn: Session = Depends(get_db)):
    custom_url = config.get_policy_config()["privacy_url"]
    if custom_url:
        return RedirectResponse(custom_url, status_code=302)
    return render(request, conn, "privacy.html")


@router.get("/terms")
def terms_of_service(request: Request, conn: Session = Depends(get_db)):
    custom_url = config.get_policy_config()["terms_url"]
    if custom_url:
        return RedirectResponse(custom_url, status_code=302)
    return render(request, conn, "terms.html")


@router.get("/privacy/consent")
def privacy_consent_form(request: Request, next: str = "/", conn: Session = Depends(get_db)):
    me = require_user(request, conn)
    target = _safe_next(next)
    if not config.is_privacy_consent_required() or not user_needs_privacy_consent(me):
        return RedirectResponse(target, status_code=303)
    return render(request, conn, "privacy_consent.html", next=target)


@router.post("/privacy/consent")
def privacy_consent_submit(
    request: Request,
    agree: str = Form(""),
    next: str = Form("/"),
    conn: Session = Depends(get_db),
):
    me = require_user(request, conn)
    target = _safe_next(next)
    if not isinstance(agree, str) or agree.strip().lower() not in ("1", "true", "on", "yes"):
        flash(request, "개인정보 처리방침에 동의해 주세요.", "error")
        return render(request, conn, "privacy_consent.html", status_code=400, next=target)
    with transaction(conn):
        u = conn.get(User, me["id"])
        if u is None:
            raise HTTPException(404, "사용자를 찾을 수 없습니다.")
        u.privacy_policy_version = config.PRIVACY_POLICY_VERSION
        u.privacy_policy_agreed_at = now()
    flash(request, "개인정보 처리방침에 동의하셨습니다.", "success")
    return RedirectResponse(target, status_code=303)
