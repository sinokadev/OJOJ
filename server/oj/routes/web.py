"""Public pages: problems, submit, status, auth."""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from .. import assets, config, db, judging, ratelimit, testcases
from ..db import get_db, now, transaction
from ..markdown_render import render_markdown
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
PAGE_SIZE = 50
STATUS_PAGE_SIZE = 20
JUDGEHOST_ONLINE_SECONDS = 60

SUBMISSION_SORTS: dict[str, tuple[str, str]] = {
    "submitted_desc": ("제출 시간 (최신순)", "s.submitted_at DESC, s.id DESC"),
    "submitted_asc": ("제출 시간 (오래된순)", "s.submitted_at ASC, s.id ASC"),
    "time_asc": ("실행 시간 (빠른순)", "(s.time_ms IS NULL) ASC, s.time_ms ASC, s.id DESC"),
    "time_desc": ("실행 시간 (느린순)", "(s.time_ms IS NULL) ASC, s.time_ms DESC, s.id DESC"),
    "code_asc": ("코드 길이 (짧은순)", "s.code_length ASC, s.id DESC"),
    "code_desc": ("코드 길이 (긴순)", "s.code_length DESC, s.id DESC"),
    "memory_asc": ("메모리 (적은순)", "(s.memory_kb IS NULL) ASC, s.memory_kb ASC, s.id DESC"),
    "memory_desc": ("메모리 (많은순)", "(s.memory_kb IS NULL) ASC, s.memory_kb DESC, s.id DESC"),
}


def judging_progress(conn: sqlite3.Connection, submission_ids: list[int]) -> dict[int, int]:
    if not submission_ids:
        return {}
    marks = ",".join("?" * len(submission_ids))
    rows = conn.execute(
        f"""
        SELECT s.id,
               (SELECT COUNT(*) FROM testcases t WHERE t.problem_id = s.problem_id) AS total,
               (SELECT COUNT(*) FROM judging_runs r
                WHERE r.judging_id = (
                    SELECT j.id FROM judgings j
                    WHERE j.submission_id = s.id AND j.valid = 1
                    ORDER BY j.id DESC LIMIT 1
                )) AS done
        FROM submissions s
        WHERE s.id IN ({marks}) AND s.result = 'JG'
        """,
        submission_ids,
    ).fetchall()
    out: dict[int, int] = {}
    for r in rows:
        total = r["total"] or 0
        out[r["id"]] = min(99, int(r["done"] * 100 // total)) if total > 0 else 0
    return out


def paginate(total: int, page: int, size: int) -> dict:
    pages = max(1, math.ceil(total / size))
    page = min(max(1, page), pages)
    return {"page": page, "pages": pages, "total": total, "offset": (page - 1) * size,
            "range": list(range(max(1, page - 5), min(pages, page + 5) + 1))}


def ratio(ac: int, judged: int) -> str:
    return f"{ac / judged * 100:.3f}%" if judged else "-"


def get_visible_problem(conn: sqlite3.Connection, problem_id: int, user) -> sqlite3.Row:
    p = conn.execute("SELECT * FROM problems WHERE id = ?", (problem_id,)).fetchone()
    if p is None or (not p["is_public"] and not (user and user["is_admin"])):
        raise HTTPException(404, "문제를 찾을 수 없습니다.")
    return p


def can_view_source(user, sub) -> bool:
    return bool(user and (user["is_admin"] or user["id"] == sub["user_id"]))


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


def resolve_problem_authors(conn: sqlite3.Connection, raw: str | None) -> list[dict]:
    authors: list[dict] = []
    for name in parse_author_names(raw):
        row = conn.execute("SELECT username FROM users WHERE username = ?", (name,)).fetchone()
        if row is not None:
            uname = row["username"]
            authors.append({"name": uname, "url": f"/users/{quote(uname, safe='')}"})
        else:
            authors.append({"name": name, "url": None})
    return authors


# --------------------------------------------------------------------------- problems


@router.get("/")
def index():
    return RedirectResponse("/problems", status_code=302)


@router.get("/problems")
def problem_list(request: Request, page: int = 1, q: str = "", category: str = "",
                 conn: sqlite3.Connection = Depends(get_db)):
    user = current_user(request, conn)
    base_where, base_params = [], []
    if not (user and user["is_admin"]):
        base_where.append("p.is_public = 1")
    q = q.strip()
    if q:
        base_where.append("(p.title LIKE ? OR p.source LIKE ? OR p.author LIKE ? OR CAST(p.id AS TEXT) = ?)")
        base_params += [f"%{q}%", f"%{q}%", f"%{q}%", q]

    cat = category.strip().upper()
    if cat not in config.PROBLEM_CATEGORIES:
        cat = ""

    base_where_sql = ("WHERE " + " AND ".join(base_where)) if base_where else ""
    cat_rows = conn.execute(
        f"SELECT p.category, COUNT(*) AS cnt FROM problems p {base_where_sql} GROUP BY p.category",
        base_params,
    ).fetchall()
    counts = {"ALL": 0, "OFFICIAL": 0, "UNOFFICIAL": 0}
    for r in cat_rows:
        c = r["category"] if r["category"] in config.PROBLEM_CATEGORIES else "OFFICIAL"
        counts[c] = counts.get(c, 0) + r["cnt"]
        counts["ALL"] += r["cnt"]

    where, params = list(base_where), list(base_params)
    if cat:
        where.append("p.category = ?")
        params.append(cat)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    total = conn.execute(f"SELECT COUNT(*) FROM problems p {where_sql}", params).fetchone()[0]
    pg = paginate(total, page, PAGE_SIZE)
    rows = conn.execute(
        f"""
        SELECT p.id, p.title, p.source, p.is_public, p.is_preparing, p.category, p.is_special_judge,
               COUNT(s.id) AS submit_count,
               COALESCE(SUM(s.result = 'AC'), 0) AS ac_count,
               COALESCE(SUM(s.result IN ('AC','WA','TLE','MLE','OLE','RE','CE')), 0) AS judged_count,
               COUNT(DISTINCT CASE WHEN s.result = 'AC' THEN s.user_id END) AS solved_users
        FROM problems p LEFT JOIN submissions s ON s.problem_id = p.id
        {where_sql}
        GROUP BY p.id ORDER BY p.id LIMIT ? OFFSET ?
        """,
        params + [PAGE_SIZE, pg["offset"]],
    ).fetchall()
    my_problems = get_user_problem_states(conn, user["id"]) if user else {}
    problems = [
        dict(
            r,
            ratio=ratio(r["ac_count"], r["judged_count"]),
            my="solved" if my_problems.get(r["id"]) == "solved" else ("tried" if my_problems.get(r["id"]) == "failed" else None),
        )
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
def problem_detail(request: Request, problem_id: int, view: str = "", conn: sqlite3.Connection = Depends(get_db)):
    user = current_user(request, conn)
    p = get_visible_problem(conn, problem_id, user)
    stats = conn.execute(
        """SELECT COUNT(*) AS submit_count, COALESCE(SUM(result='AC'),0) AS ac_count,
                  COALESCE(SUM(result IN ('AC','WA','TLE','MLE','OLE','RE','CE')),0) AS judged_count,
                  COUNT(DISTINCT CASE WHEN result='AC' THEN user_id END) AS solved_users
           FROM submissions WHERE problem_id = ?""",
        (problem_id,),
    ).fetchone()
    samples = []
    for t in conn.execute(
        "SELECT * FROM testcases WHERE problem_id = ? AND is_sample = 1 ORDER BY rank, id", (problem_id,)
    ):
        samples.append({
            "input": testcases.read(problem_id, t["id"], "input").decode("utf-8", "replace"),
            "output": testcases.read(problem_id, t["id"], "output").decode("utf-8", "replace"),
        })
    pdf_name = (p["statement_pdf"] or "").strip() if "statement_pdf" in p.keys() else ""
    pdf_path = assets.asset_path(problem_id, pdf_name) if pdf_name else None
    has_pdf = bool(pdf_path is not None and pdf_path.is_file())
    has_md = bool(
        (p["description"] or "").strip()
        or (p["input_spec"] or "").strip()
        or (p["output_spec"] or "").strip()
    )
    prefer_pdf = bool(p["prefer_pdf"]) if "prefer_pdf" in p.keys() else False
    view_mode = view.strip().lower()
    if not has_pdf:
        show_pdf = False
    elif view_mode == "pdf":
        show_pdf = True
    elif view_mode == "md" and has_md:
        show_pdf = False
    else:
        show_pdf = prefer_pdf or (not has_md)

    html = {k: render_markdown(p[k]) for k in ("description", "input_spec", "output_spec", "hint")}
    authors = resolve_problem_authors(conn, p["author"] if "author" in p.keys() else "")
    return render(
        request,
        conn,
        "problem.html",
        p=p,
        html=html,
        authors=authors,
        samples=samples,
        has_pdf=has_pdf,
        has_md=has_md,
        show_pdf=show_pdf,
        stats=dict(stats, ratio=ratio(stats["ac_count"], stats["judged_count"])),
    )


@router.get("/problems/{problem_id}/statement.pdf")
def problem_statement_pdf(
    request: Request,
    problem_id: int,
    download: int = 0,
    conn: sqlite3.Connection = Depends(get_db),
):
    user = current_user(request, conn)
    p = get_visible_problem(conn, problem_id, user)
    pdf_name = (p["statement_pdf"] or "").strip() if "statement_pdf" in p.keys() else ""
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
def problem_asset(request: Request, problem_id: int, filename: str, conn: sqlite3.Connection = Depends(get_db)):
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


@router.get("/problems/{problem_id}/submit")
def submit_form(request: Request, problem_id: int, conn: sqlite3.Connection = Depends(get_db)):
    user = require_user(request, conn)
    p = get_visible_problem(conn, problem_id, user)
    if p["is_preparing"]:
        raise HTTPException(403, "이 문제는 현재 채점 준비중이어서 제출할 수 없습니다.")
    language = request.session.get("last_language", "cpp17")
    return render(request, conn, "submit.html", p=p, language=language, source="")


@router.post("/problems/{problem_id}/submit")
def submit(request: Request, problem_id: int, language: str = Form(...), source: str = Form(""),
           conn: sqlite3.Connection = Depends(get_db)):
    user = require_user(request, conn)
    ratelimit.check_rate_limit("submit", f"user:{user['id']}", limit=15, window_seconds=60)
    p = get_visible_problem(conn, problem_id, user)
    if p["is_preparing"]:
        raise HTTPException(403, "이 문제는 현재 채점 준비중이어서 제출할 수 없습니다.")
    error = None
    source = source.replace("\r\n", "\n")
    if language not in config.LANGUAGES:
        error = "지원하지 않는 언어입니다."
    elif not source.strip():
        error = "소스 코드를 입력해 주세요."
    elif len(source.encode("utf-8")) > config.MAX_SOURCE_BYTES:
        error = f"소스 코드는 최대 {config.MAX_SOURCE_BYTES // 1024}KB 까지 제출할 수 있습니다."
    if error:
        flash(request, error, "error")
        return render(request, conn, "submit.html", p=p, language=language, source=source)

    conn.execute(
        "INSERT INTO submissions (problem_id, user_id, language, source, code_length, result, submitted_at)"
        " VALUES (?, ?, ?, ?, ?, 'PD', ?)",
        (problem_id, user["id"], language, source, len(source.encode("utf-8")), now()),
    )
    request.session["last_language"] = language
    return RedirectResponse(f"/submissions?user={user['username']}", status_code=303)


# --------------------------------------------------------------------------- status


@router.get("/status")
def site_status(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    me = current_user(request, conn)
    is_admin = bool(me and me["is_admin"])
    cutoff = (datetime.now(config.get_tz()) - timedelta(seconds=JUDGEHOST_ONLINE_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")
    available_judges = conn.execute(
        "SELECT COUNT(*) FROM judgehosts WHERE active = 1 AND polltime IS NOT NULL AND polltime >= ?",
        (cutoff,),
    ).fetchone()[0]
    total_judges = conn.execute("SELECT COUNT(*) FROM judgehosts").fetchone()[0]

    if is_admin:
        problem_count = conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0]
        submission_count = conn.execute("SELECT COUNT(*) FROM submissions").fetchone()[0]
    else:
        problem_count = conn.execute("SELECT COUNT(*) FROM problems WHERE is_public = 1").fetchone()[0]
        submission_count = conn.execute(
            "SELECT COUNT(*) FROM submissions s JOIN problems p ON p.id = s.problem_id WHERE p.is_public = 1"
        ).fetchone()[0]

    user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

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
def submission_list(request: Request, page: int = 1, problem_id: str = "", user: str = "", language: str = "",
                    result: str = "", sort: str = "submitted_desc", conn: sqlite3.Connection = Depends(get_db)):
    me = current_user(request, conn)
    where, params = [], []
    if not (me and me["is_admin"]):
        where.append("p.is_public = 1")
    if problem_id.strip().isdigit():
        where.append("s.problem_id = ?")
        params.append(int(problem_id))
    if user.strip():
        where.append("u.username = ?")
        params.append(user.strip())
    if language in config.LANGUAGES:
        where.append("s.language = ?")
        params.append(language)
    if result in config.RESULTS:
        where.append("s.result = ?")
        params.append(result)
    sort_key = sort if sort in SUBMISSION_SORTS else "submitted_desc"
    order_sql = SUBMISSION_SORTS[sort_key][1]
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    base = f"FROM submissions s JOIN users u ON u.id = s.user_id JOIN problems p ON p.id = s.problem_id {where_sql}"
    total = conn.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
    pg = paginate(total, page, STATUS_PAGE_SIZE)
    rows = conn.execute(
        f"SELECT s.id, s.problem_id, s.user_id, s.language, s.result, s.time_ms, s.memory_kb, s.code_length,"
        f" s.submitted_at, u.username, p.title {base} ORDER BY {order_sql} LIMIT ? OFFSET ?",
        params + [STATUS_PAGE_SIZE, pg["offset"]],
    ).fetchall()
    progress = judging_progress(conn, [r["id"] for r in rows if r["result"] == "JG"])
    subs = [dict(r, can_view=can_view_source(me, r), progress=progress.get(r["id"])) for r in rows]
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
def submissions_poll(request: Request, ids: str = "", conn: sqlite3.Connection = Depends(get_db)):
    id_list = [int(x) for x in re.findall(r"\d+", ids)][:100]
    if not id_list:
        return JSONResponse([])
    me = current_user(request, conn)
    marks = ",".join("?" * len(id_list))
    public_filter = "" if (me and me["is_admin"]) else "AND p.is_public = 1"
    rows = conn.execute(
        f"SELECT s.id, s.result, s.time_ms, s.memory_kb"
        f" FROM submissions s JOIN problems p ON p.id = s.problem_id"
        f" WHERE s.id IN ({marks}) {public_filter}",
        id_list,
    ).fetchall()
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
def submission_detail(request: Request, submission_id: int, conn: sqlite3.Connection = Depends(get_db)):
    me = current_user(request, conn)
    sub = conn.execute(
        "SELECT s.*, u.username, p.title, p.is_public FROM submissions s JOIN users u ON u.id = s.user_id"
        " JOIN problems p ON p.id = s.problem_id WHERE s.id = ?",
        (submission_id,),
    ).fetchone()
    if sub is None or (not sub["is_public"] and not (me and me["is_admin"])):
        raise HTTPException(404, "제출을 찾을 수 없습니다.")
    can_view = can_view_source(me, sub)
    j = judging.latest_judging(conn, submission_id) if can_view else None
    runs = []
    if j is not None and me and me["is_admin"]:
        runs = conn.execute(
            "SELECT r.*, t.rank, t.is_sample FROM judging_runs r LEFT JOIN testcases t ON t.id = r.testcase_id"
            " WHERE r.judging_id = ? ORDER BY t.rank, r.id",
            (j["id"],),
        ).fetchall()
    progress = judging_progress(conn, [submission_id]).get(submission_id) if sub["result"] == "JG" else None
    return render(request, conn, "submission.html", sub=sub, can_view=can_view, judging=j, runs=runs, progress=progress)


# --------------------------------------------------------------------------- users & profile


def gravatar_url(email: str, username: str, size: int = 160) -> str:
    clean = (email or "").strip().lower()
    if clean:
        h = hashlib.sha256(clean.encode("utf-8")).hexdigest()
        return f"https://www.gravatar.com/avatar/{h}?s={size}&d=identicon"
    h = hashlib.sha256(username.strip().lower().encode("utf-8")).hexdigest()
    return f"https://www.gravatar.com/avatar/{h}?s={size}&d=identicon&f=y"


def build_streak_data(conn: sqlite3.Connection, user_id: int, *, public_only: bool = False) -> dict:
    today = db.today()
    start_365 = today - timedelta(days=364)
    # Align grid start to Sunday (weekday(): Mon=0..Sun=6 -> (weekday()+1)%7 days since Sunday)
    grid_start = start_365 - timedelta(days=(start_365.weekday() + 1) % 7)

    daily: dict[str, tuple[int, int]] = {}
    all_ac_dates: list[date] = []
    public_join = "JOIN problems p ON p.id = s.problem_id" if public_only else ""
    public_cond = "AND p.is_public = 1" if public_only else ""
    for r in conn.execute(
        f"""
        SELECT substr(s.submitted_at, 1, 10) AS d,
               COUNT(*) AS total,
               COALESCE(SUM(s.result = 'AC'), 0) AS ac
        FROM submissions s
        {public_join}
        WHERE s.user_id = ? {public_cond}
        GROUP BY d
        ORDER BY d
        """,
        (user_id,),
    ):
        daily[r["d"]] = (r["total"], r["ac"])
        if r["ac"] > 0:
            try:
                all_ac_dates.append(date.fromisoformat(r["d"]))
            except ValueError:
                pass

    # Compute current streak & longest streak based on AC days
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

    # Build weeks (columns) x 7 days (Sun..Sat rows)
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
            # Level 0..4 based on AC count (or 1 if submitted but no AC yet)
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
def user_profile(request: Request, username: str, conn: sqlite3.Connection = Depends(get_db)):
    me = current_user(request, conn)
    profile = conn.execute(
        "SELECT id, username, is_admin, email, bio, created_at FROM users WHERE username = ?",
        (username,),
    ).fetchone()
    if profile is None:
        raise HTTPException(404, "사용자를 찾을 수 없습니다.")

    public_filter = "" if (me and me["is_admin"]) else "AND p.is_public = 1"

    solved = conn.execute(
        f"""
        SELECT p.id, p.title
        FROM problems p
        WHERE EXISTS (
            SELECT 1 FROM submissions s
            WHERE s.user_id = ? AND s.problem_id = p.id AND s.result = 'AC'
        ) {public_filter}
        ORDER BY p.id
        """,
        (profile["id"],),
    ).fetchall()

    failed = conn.execute(
        f"""
        SELECT p.id, p.title
        FROM problems p
        WHERE EXISTS (
            SELECT 1 FROM submissions s
            WHERE s.user_id = ? AND s.problem_id = p.id
        ) AND NOT EXISTS (
            SELECT 1 FROM submissions s
            WHERE s.user_id = ? AND s.problem_id = p.id AND s.result = 'AC'
        ) {public_filter}
        ORDER BY p.id
        """,
        (profile["id"], profile["id"]),
    ).fetchall()

    public_only = not (me and me["is_admin"])
    lang_rows = conn.execute(
        f"""
        SELECT s.language,
               COUNT(*) AS total,
               COALESCE(SUM(s.result = 'AC'), 0) AS ac,
               COUNT(DISTINCT CASE WHEN s.result = 'AC' THEN s.problem_id END) AS solved_problems
        FROM submissions s
        JOIN problems p ON p.id = s.problem_id
        WHERE s.user_id = ? {public_filter}
        GROUP BY s.language
        ORDER BY total DESC, s.language
        """,
        (profile["id"],),
    ).fetchall()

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

    streak = build_streak_data(conn, profile["id"], public_only=public_only)
    avatar = gravatar_url(profile["email"], profile["username"], size=180)
    is_me = bool(me and me["id"] == profile["id"])

    target_author = profile["username"].lower()
    authored_candidates = conn.execute(
        f"SELECT p.id, p.title, p.author FROM problems p WHERE p.author != '' {public_filter} ORDER BY p.id"
    ).fetchall()
    authored = [
        r for r in authored_candidates
        if any(a.lower() == target_author for a in parse_author_names(r["author"]))
    ]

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
    )


@router.get("/settings/profile")
def profile_settings_form(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    me = require_user(request, conn)
    row = conn.execute("SELECT id, username, email, bio FROM users WHERE id = ?", (me["id"],)).fetchone()
    avatar = gravatar_url(row["email"], row["username"], size=160)
    return render(request, conn, "profile_settings.html", profile=row, avatar=avatar)


@router.post("/settings/profile")
def profile_settings_save(
    request: Request,
    email: str = Form(""),
    bio: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
):
    me = require_user(request, conn)
    email = email.strip()[:120]
    bio = bio.replace("\r\n", "\n").strip()[:500]
    conn.execute("UPDATE users SET email = ?, bio = ? WHERE id = ?", (email, bio, me["id"]))
    flash(request, "프로필이 저장되었습니다.", "success")
    return RedirectResponse(f"/users/{me['username']}", status_code=303)


# --------------------------------------------------------------------------- auth


def _safe_next(next_url: str) -> str:
    return safe_next_url(next_url)


@router.get("/login")
def login_form(request: Request, next: str = "/", conn: sqlite3.Connection = Depends(get_db)):
    return render(request, conn, "login.html", next=_safe_next(next))


@router.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/"),
          conn: sqlite3.Connection = Depends(get_db)):
    uname = username.strip()
    ratelimit.check_rate_limit("login", ratelimit.client_ip(request), limit=10, window_seconds=60)
    if uname:
        ratelimit.check_rate_limit("login_user", uname.lower()[:64], limit=15, window_seconds=300)
    if len(password) > MAX_PASSWORD_LEN:
        flash(request, "아이디 또는 비밀번호가 올바르지 않습니다.", "error")
        return render(request, conn, "login.html", next=_safe_next(next), username=uname)
    row = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
    if row is None or not verify_password(password, row["password_hash"]):
        flash(request, "아이디 또는 비밀번호가 올바르지 않습니다.", "error")
        return render(request, conn, "login.html", next=_safe_next(next), username=uname)
    pw_hash = row["password_hash"]
    if needs_rehash(pw_hash):
        pw_hash = hash_password(password)
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (pw_hash, row["id"]))
    login_session(request, row["id"], pw_hash)
    return RedirectResponse(_safe_next(next), status_code=303)


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@router.get("/register")
def register_form(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    first = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    if not first and not config.get_site_config()["allow_register"]:
        raise HTTPException(403, "현재 회원가입이 비활성화되어 있습니다.")
    return render(request, conn, "register.html", first=first)


@router.post("/register")
def register(request: Request, username: str = Form(...), password: str = Form(...),
             password2: str = Form(...), conn: sqlite3.Connection = Depends(get_db)):
    ratelimit.check_rate_limit("register", ratelimit.client_ip(request), limit=10, window_seconds=3600)
    username = username.strip()
    first = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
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
    elif conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
        error = "이미 사용 중인 아이디입니다."
    if error:
        flash(request, error, "error")
        return render(request, conn, "register.html", first=first, username=username)

    pw_hash = hash_password(password)
    try:
        with transaction(conn):
            first = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
            if not first and not config.get_site_config()["allow_register"]:
                raise HTTPException(403, "현재 회원가입이 비활성화되어 있습니다.")
            cur = conn.execute(
                "INSERT INTO users (username, password_hash, is_admin, created_at) VALUES (?, ?, ?, ?)",
                (username, pw_hash, 1 if first else 0, now()),
            )
            uid = cur.lastrowid
    except sqlite3.IntegrityError:
        flash(request, "이미 사용 중인 아이디입니다.", "error")
        return render(request, conn, "register.html", first=False, username=username)

    login_session(request, uid, pw_hash)
    flash(request, "가입을 환영합니다!" + (" 첫 번째 사용자이므로 관리자 권한이 부여되었습니다." if first else ""), "success")
    return RedirectResponse("/", status_code=303)
