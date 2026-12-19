"""Public pages: problems, submit, status, auth."""

from __future__ import annotations

import math
import re
import sqlite3

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .. import config, judging, testcases
from ..db import get_db, now
from ..markdown_render import render_markdown
from ..security import (
    current_user,
    flash,
    hash_password,
    require_user,
    verify_password,
)
from ..templating import render

router = APIRouter()
PAGE_SIZE = 50
STATUS_PAGE_SIZE = 20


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


# --------------------------------------------------------------------------- problems


@router.get("/")
def index():
    return RedirectResponse("/problems", status_code=302)


@router.get("/problems")
def problem_list(request: Request, page: int = 1, q: str = "", conn: sqlite3.Connection = Depends(get_db)):
    user = current_user(request, conn)
    where, params = [], []
    if not (user and user["is_admin"]):
        where.append("p.is_public = 1")
    q = q.strip()
    if q:
        where.append("(p.title LIKE ? OR p.source LIKE ? OR CAST(p.id AS TEXT) = ?)")
        params += [f"%{q}%", f"%{q}%", q]
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    total = conn.execute(f"SELECT COUNT(*) FROM problems p {where_sql}", params).fetchone()[0]
    pg = paginate(total, page, PAGE_SIZE)
    rows = conn.execute(
        f"""
        SELECT p.id, p.title, p.source, p.is_public,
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
    my = {}
    if user:
        for r in conn.execute(
            "SELECT problem_id, MAX(result = 'AC') AS solved FROM submissions WHERE user_id = ? GROUP BY problem_id",
            (user["id"],),
        ):
            my[r["problem_id"]] = "solved" if r["solved"] else "tried"
    problems = [dict(r, ratio=ratio(r["ac_count"], r["judged_count"]), my=my.get(r["id"])) for r in rows]
    return render(request, conn, "problems.html", problems=problems, pg=pg, q=q)


@router.get("/problems/{problem_id}")
def problem_detail(request: Request, problem_id: int, conn: sqlite3.Connection = Depends(get_db)):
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
    html = {k: render_markdown(p[k]) for k in ("description", "input_spec", "output_spec", "hint")}
    return render(request, conn, "problem.html", p=p, html=html, samples=samples,
                  stats=dict(stats, ratio=ratio(stats["ac_count"], stats["judged_count"])))


# --------------------------------------------------------------------------- submit


@router.get("/problems/{problem_id}/submit")
def submit_form(request: Request, problem_id: int, conn: sqlite3.Connection = Depends(get_db)):
    user = require_user(request, conn)
    p = get_visible_problem(conn, problem_id, user)
    language = request.session.get("last_language", "cpp17")
    return render(request, conn, "submit.html", p=p, language=language, source="")


@router.post("/problems/{problem_id}/submit")
def submit(request: Request, problem_id: int, language: str = Form(...), source: str = Form(""),
           conn: sqlite3.Connection = Depends(get_db)):
    user = require_user(request, conn)
    p = get_visible_problem(conn, problem_id, user)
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
    return RedirectResponse(f"/status?user={user['username']}", status_code=303)


# --------------------------------------------------------------------------- status


@router.get("/status")
def status(request: Request, page: int = 1, problem_id: str = "", user: str = "", language: str = "",
           result: str = "", conn: sqlite3.Connection = Depends(get_db)):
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
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    base = f"FROM submissions s JOIN users u ON u.id = s.user_id JOIN problems p ON p.id = s.problem_id {where_sql}"
    total = conn.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
    pg = paginate(total, page, STATUS_PAGE_SIZE)
    rows = conn.execute(
        f"SELECT s.id, s.problem_id, s.user_id, s.language, s.result, s.time_ms, s.memory_kb, s.code_length,"
        f" s.submitted_at, u.username, p.title {base} ORDER BY s.id DESC LIMIT ? OFFSET ?",
        params + [STATUS_PAGE_SIZE, pg["offset"]],
    ).fetchall()
    progress = judging_progress(conn, [r["id"] for r in rows if r["result"] == "JG"])
    subs = [dict(r, can_view=can_view_source(me, r), progress=progress.get(r["id"])) for r in rows]
    filters = {"problem_id": problem_id, "user": user, "language": language, "result": result}
    query = "&".join(f"{k}={v}" for k, v in filters.items() if v)
    return render(request, conn, "status.html", subs=subs, pg=pg, filters=filters, query=query)


@router.get("/status/poll")
def status_poll(ids: str = "", conn: sqlite3.Connection = Depends(get_db)):
    id_list = [int(x) for x in re.findall(r"\d+", ids)][:100]
    if not id_list:
        return JSONResponse([])
    marks = ",".join("?" * len(id_list))
    rows = conn.execute(
        f"SELECT id, result, time_ms, memory_kb FROM submissions WHERE id IN ({marks})", id_list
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


# --------------------------------------------------------------------------- auth

USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,20}$")


def _safe_next(next_url: str) -> str:
    return next_url if next_url.startswith("/") and not next_url.startswith("//") else "/"


@router.get("/login")
def login_form(request: Request, next: str = "/", conn: sqlite3.Connection = Depends(get_db)):
    return render(request, conn, "login.html", next=_safe_next(next))


@router.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/"),
          conn: sqlite3.Connection = Depends(get_db)):
    row = conn.execute("SELECT * FROM users WHERE username = ?", (username.strip(),)).fetchone()
    if row is None or not verify_password(password, row["password_hash"]):
        flash(request, "아이디 또는 비밀번호가 올바르지 않습니다.", "error")
        return render(request, conn, "login.html", next=_safe_next(next), username=username)
    request.session["uid"] = row["id"]
    return RedirectResponse(_safe_next(next), status_code=303)


@router.post("/logout")
def logout(request: Request):
    request.session.pop("uid", None)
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
    username = username.strip()
    first = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    if not first and not config.get_site_config()["allow_register"]:
        raise HTTPException(403, "현재 회원가입이 비활성화되어 있습니다.")
    error = None
    if not USERNAME_RE.match(username):
        error = "아이디는 영문/숫자/밑줄 3~20자여야 합니다."
    elif len(password) < 6:
        error = "비밀번호는 6자 이상이어야 합니다."
    elif password != password2:
        error = "비밀번호가 일치하지 않습니다."
    elif conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
        error = "이미 사용 중인 아이디입니다."
    if error:
        flash(request, error, "error")
        return render(request, conn, "register.html", first=first, username=username)
    cur = conn.execute(
        "INSERT INTO users (username, password_hash, is_admin, created_at) VALUES (?, ?, ?, ?)",
        (username, hash_password(password), 1 if first else 0, now()),
    )
    request.session["uid"] = cur.lastrowid
    flash(request, "가입을 환영합니다!" + (" 첫 번째 사용자이므로 관리자 권한이 부여되었습니다." if first else ""), "success")
    return RedirectResponse("/", status_code=303)
