"""Source group hierarchy pages and admin management (SQLAlchemy 2.0 ORM)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import case, distinct, func, select
from sqlalchemy.orm import Session

from .. import config, sources as src_svc
from ..db import get_db, now, transaction
from ..markdown_render import render_markdown
from ..models import Problem, SourceGroup, Submission
from ..security import current_user, flash, require_admin, verify_csrf
from ..templating import get_user_problem_states, render

router = APIRouter(dependencies=[Depends(verify_csrf)])


def _ratio(ac: int, judged: int) -> str:
    return f"{ac / judged * 100:.3f}%" if judged else "-"


def _get_group_or_404(conn: Session, group_id: int) -> SourceGroup:
    g = conn.get(SourceGroup, group_id)
    if g is None:
        raise HTTPException(404, "출처 그룹을 찾을 수 없습니다.")
    return g


def _problem_stats_rows(conn: Session, conds: list, my_problems: dict[int, str]) -> list[dict]:
    rows = conn.execute(
        select(
            Problem.id,
            Problem.title,
            Problem.source,
            Problem.source_code,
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
        .order_by(case((Problem.source_code == "", 1), else_=0), Problem.source_code, Problem.id)
    ).mappings().all()
    return [
        {
            **dict(r),
            "ratio": _ratio(r["ac_count"], r["judged_count"]),
            "my": "solved"
            if my_problems.get(r["id"]) == "solved"
            else ("tried" if my_problems.get(r["id"]) == "failed" else None),
        }
        for r in rows
    ]


def _render_source_page(
    request: Request,
    conn: Session,
    group: SourceGroup | None,
    *,
    edit_mode: bool = False,
):
    user = current_user(request, conn)
    is_admin = bool(user and user["is_admin"])
    groups_by_id = src_svc.load_groups_map(conn)

    # Direct problem counts per group (respecting visibility)
    cnt_stmt = select(Problem.source_group_id, func.count(Problem.id)).where(Problem.source_group_id.is_not(None))
    if not is_admin:
        cnt_stmt = cnt_stmt.where(Problem.is_public == 1)
    cnt_stmt = cnt_stmt.group_by(Problem.source_group_id)
    direct_counts = {int(gid): int(cnt) for gid, cnt in conn.execute(cnt_stmt).all() if gid is not None}

    total_counts, child_counts = src_svc.compute_recursive_counts(groups_by_id, direct_counts)

    parent_id = group.id if group is not None else None
    children = [
        g
        for g in groups_by_id.values()
        if g.parent_id == parent_id
    ]
    subgroups = [
        {
            "id": g.id,
            "name": g.name,
            "has_note": bool((g.note or "").strip()),
            "child_count": child_counts.get(g.id, 0),
            "problem_count": total_counts.get(g.id, 0),
            "direct_count": direct_counts.get(g.id, 0),
        }
        for g in children
    ]

    # Problems directly in this group (on root page: ungrouped problems)
    p_conds = []
    if not is_admin:
        p_conds.append(Problem.is_public == 1)
    if group is None:
        p_conds.append(Problem.source_group_id.is_(None))
    else:
        p_conds.append(Problem.source_group_id == group.id)

    my_problems = get_user_problem_states(conn, user["id"]) if user else {}
    problems = _problem_stats_rows(conn, p_conds, my_problems)

    breadcrumb = src_svc.get_breadcrumb(groups_by_id, group.id) if group is not None else []
    note_html = render_markdown(group.note) if (group is not None and group.note) else ""
    flat_groups = (
        src_svc.list_flat_groups(conn, exclude_subtree_id=group.id if group is not None else None)
        if is_admin
        else []
    )
    ungrouped_with_source = 0
    if is_admin and group is None:
        ungrouped_with_source = (
            conn.scalar(
                select(func.count(Problem.id)).where(
                    Problem.source_group_id.is_(None),
                    Problem.source != "",
                )
            )
            or 0
        )

    return render(
        request,
        conn,
        "source_group.html",
        group=group,
        breadcrumb=breadcrumb,
        subgroups=subgroups,
        problems=problems,
        note_html=note_html,
        total_problem_count=total_counts.get(group.id, 0) if group is not None else sum(direct_counts.values()),
        flat_groups=flat_groups,
        edit_mode=edit_mode,
        ungrouped_with_source=ungrouped_with_source,
        my_problems=my_problems,
    )


@router.get("/sources")
def sources_index(request: Request, conn: Session = Depends(get_db)):
    return _render_source_page(request, conn, None)


@router.get("/sources/{group_id}")
def source_group_detail(
    request: Request,
    group_id: int,
    edit: int = 0,
    conn: Session = Depends(get_db),
):
    group = _get_group_or_404(conn, group_id)
    user = current_user(request, conn)
    edit_mode = bool(edit and user and user["is_admin"])
    return _render_source_page(request, conn, group, edit_mode=edit_mode)


@router.post("/sources/new")
def create_source_group(
    request: Request,
    name: str = Form(""),
    parent_id: str = Form(""),
    sort_order: str = Form("0"),
    note: str = Form(""),
    conn: Session = Depends(get_db),
):
    require_admin(request, conn)
    clean_name = name.strip()
    pid: int | None = int(parent_id) if parent_id.strip().isdigit() else None
    redirect_to = f"/sources/{pid}" if pid is not None else "/sources"
    if not clean_name:
        flash(request, "그룹 이름을 입력해 주세요.", "error")
        return RedirectResponse(redirect_to, status_code=303)
    if pid is not None and conn.get(SourceGroup, pid) is None:
        flash(request, "상위 그룹을 찾을 수 없습니다.", "error")
        return RedirectResponse("/sources", status_code=303)
    try:
        order_val = int(sort_order.strip()) if sort_order.strip() else 0
    except ValueError:
        order_val = 0

    ts = now()
    with transaction(conn):
        g = SourceGroup(
            name=clean_name,
            slug=src_svc.unique_slug(conn, pid, clean_name),
            parent_id=pid,
            note=note.replace("\r\n", "\n"),
            sort_order=order_val,
            created_at=ts,
            updated_at=ts,
        )
        conn.add(g)
        conn.flush()
        new_id = g.id

    flash(request, f"출처 그룹 '{clean_name}'을(를) 생성했습니다.", "success")
    return RedirectResponse(f"/sources/{new_id}", status_code=303)


@router.post("/sources/{group_id}/note")
def update_source_group_note(
    request: Request,
    group_id: int,
    note: str = Form(""),
    conn: Session = Depends(get_db),
):
    require_admin(request, conn)
    g = _get_group_or_404(conn, group_id)
    with transaction(conn):
        g.note = note.replace("\r\n", "\n")
        g.updated_at = now()
    flash(request, "노트를 저장했습니다.", "success")
    return RedirectResponse(f"/sources/{group_id}", status_code=303)


@router.post("/sources/{group_id}/edit")
def edit_source_group(
    request: Request,
    group_id: int,
    name: str = Form(""),
    parent_id: str = Form(""),
    sort_order: str = Form("0"),
    note: str = Form(""),
    conn: Session = Depends(get_db),
):
    require_admin(request, conn)
    g = _get_group_or_404(conn, group_id)
    clean_name = name.strip()
    if not clean_name:
        flash(request, "그룹 이름을 입력해 주세요.", "error")
        return RedirectResponse(f"/sources/{group_id}?edit=1", status_code=303)

    new_parent_id: int | None = int(parent_id) if parent_id.strip().isdigit() else None
    groups_by_id = src_svc.load_groups_map(conn)
    if new_parent_id is not None:
        if new_parent_id not in groups_by_id:
            flash(request, "선택한 상위 그룹을 찾을 수 없습니다.", "error")
            return RedirectResponse(f"/sources/{group_id}?edit=1", status_code=303)
        if src_svc.is_descendant(groups_by_id, new_parent_id, group_id):
            flash(request, "자기 자신이나 하위 그룹을 상위 그룹으로 지정할 수 없습니다.", "error")
            return RedirectResponse(f"/sources/{group_id}?edit=1", status_code=303)

    try:
        order_val = int(sort_order.strip()) if sort_order.strip() else 0
    except ValueError:
        order_val = 0

    with transaction(conn):
        g.name = clean_name
        g.slug = src_svc.unique_slug(conn, new_parent_id, clean_name, exclude_id=group_id)
        g.parent_id = new_parent_id
        g.sort_order = order_val
        g.note = note.replace("\r\n", "\n")
        g.updated_at = now()

    flash(request, "출처 그룹 정보를 수정했습니다.", "success")
    return RedirectResponse(f"/sources/{group_id}", status_code=303)


@router.post("/sources/{group_id}/delete")
def delete_source_group(
    request: Request,
    group_id: int,
    conn: Session = Depends(get_db),
):
    require_admin(request, conn)
    g = _get_group_or_404(conn, group_id)
    parent_id = g.parent_id
    gname = g.name
    with transaction(conn):
        conn.delete(g)
    flash(request, f"출처 그룹 '{gname}'을(를) 삭제했습니다.", "info")
    return RedirectResponse(f"/sources/{parent_id}" if parent_id is not None else "/sources", status_code=303)


@router.post("/sources/{group_id}/problems")
def assign_problem_to_group(
    request: Request,
    group_id: int,
    problem_id: str = Form(""),
    source_code: str = Form(""),
    conn: Session = Depends(get_db),
):
    require_admin(request, conn)
    g = _get_group_or_404(conn, group_id)
    raw = problem_id.strip()
    if not raw.isdigit():
        flash(request, "추가할 문제 번호를 숫자로 입력해 주세요.", "error")
        return RedirectResponse(f"/sources/{group_id}", status_code=303)
    p = conn.get(Problem, int(raw))
    if p is None:
        flash(request, f"{raw}번 문제를 찾을 수 없습니다.", "error")
        return RedirectResponse(f"/sources/{group_id}", status_code=303)
    with transaction(conn):
        p.source_group_id = g.id
        if source_code.strip():
            p.source_code = source_code.strip()
    flash(request, f"{p.id}번 문제를 '{g.name}' 그룹에 연결했습니다.", "success")
    return RedirectResponse(f"/sources/{group_id}", status_code=303)


@router.post("/sources/{group_id}/problems/{problem_id}/code")
def update_problem_source_code(
    request: Request,
    group_id: int,
    problem_id: int,
    source_code: str = Form(""),
    conn: Session = Depends(get_db),
):
    require_admin(request, conn)
    _get_group_or_404(conn, group_id)
    p = conn.get(Problem, problem_id)
    if p is None or p.source_group_id != group_id:
        raise HTTPException(404, "이 그룹에 속한 문제를 찾을 수 없습니다.")
    with transaction(conn):
        p.source_code = source_code.strip()
    flash(request, f"{problem_id}번 문제의 출처 번호를 저장했습니다.", "success")
    return RedirectResponse(f"/sources/{group_id}", status_code=303)


@router.post("/sources/{group_id}/problems/{problem_id}/remove")
def remove_problem_from_group(
    request: Request,
    group_id: int,
    problem_id: int,
    conn: Session = Depends(get_db),
):
    require_admin(request, conn)
    _get_group_or_404(conn, group_id)
    p = conn.get(Problem, problem_id)
    if p is not None and p.source_group_id == group_id:
        with transaction(conn):
            p.source_group_id = None
        flash(request, f"{problem_id}번 문제를 이 그룹에서 해제했습니다.", "info")
    return RedirectResponse(f"/sources/{group_id}", status_code=303)


@router.get("/admin/sources/migrate")
def migrate_sources_preview(
    request: Request,
    overwrite: int = 0,
    conn: Session = Depends(get_db),
):
    require_admin(request, conn)
    plan = src_svc.preview_source_migration(conn, overwrite=bool(overwrite))
    return render(
        request,
        conn,
        "admin/source_migrate.html",
        plan=plan,
        overwrite=bool(overwrite),
    )


@router.post("/admin/sources/migrate")
def migrate_sources_run(
    request: Request,
    overwrite: str = Form(""),
    conn: Session = Depends(get_db),
):
    require_admin(request, conn)
    do_overwrite = overwrite in ("1", "true", "on")
    with transaction(conn):
        res = src_svc.auto_migrate_sources(conn, overwrite=do_overwrite)
    flash(
        request,
        f"자동 마이그레이션 완료: 문제 {res['migrated']}개 연결, 새 그룹 {res['created_groups']}개 생성",
        "success",
    )
    return RedirectResponse("/sources", status_code=303)
