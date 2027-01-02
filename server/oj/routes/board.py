"""Community board routes: free board, pinned posts, likes, and optional problem links (SQLAlchemy 2.0)."""

from __future__ import annotations

import math
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .. import config, ratelimit
from ..db import get_db, now, transaction
from ..models import BoardComment, BoardPost, BoardPostLike, Problem, User
from ..security import current_user, flash, require_admin, require_user, verify_csrf
from ..templating import get_user_problem_states, render

router = APIRouter(dependencies=[Depends(verify_csrf)])
BOARD_PAGE_SIZE = 20


def _paginate(total: int, page: int, size: int) -> dict:
    pages = max(1, math.ceil(total / size))
    page = min(max(1, page), pages)
    return {
        "page": page,
        "pages": pages,
        "total": total,
        "offset": (page - 1) * size,
        "range": list(range(max(1, page - 5), min(pages, page + 5) + 1)),
    }


def _normalize_board(board: str | None) -> str:
    code = (board or "FREE").strip().upper()
    return code if code in config.BOARD_CATEGORIES else "FREE"


def _parse_optional_problem_id(
    db: Session, raw_problem_id: str, user: dict
) -> tuple[int | None, str | None]:
    raw = (raw_problem_id or "").strip()
    if not raw:
        return None, None
    if not raw.isdigit():
        return None, "문제 번호는 숫자로 입력해 주세요."
    pid = int(raw)
    if pid < 1:
        return None, "올바른 문제 번호를 입력해 주세요."
    prob = db.get(Problem, pid)
    if prob is None or (not prob.is_public and not user["is_admin"]):
        return None, f"{pid}번 문제를 찾을 수 없습니다."
    return pid, None


def _get_post_bundle(db: Session, post_id: int) -> tuple[BoardPost, str, bool, Problem | None, int]:
    like_cnt_sq = (
        select(func.count(BoardPostLike.user_id))
        .where(BoardPostLike.post_id == BoardPost.id)
        .correlate(BoardPost)
        .scalar_subquery()
    )
    row = db.execute(
        select(BoardPost, User.username, User.is_deleted, Problem, like_cnt_sq.label("like_count"))
        .join(User, User.id == BoardPost.user_id)
        .outerjoin(Problem, Problem.id == BoardPost.problem_id)
        .where(BoardPost.id == post_id)
    ).first()
    if row is None:
        raise HTTPException(404, "게시글을 찾을 수 없습니다.")
    post_obj, username, user_is_deleted, prob_obj, like_count = row
    return post_obj, username, bool(user_is_deleted), prob_obj, int(like_count or 0)


def _visible_problem_fields(prob: Problem | None, user: dict | None) -> tuple[int | None, str | None]:
    if prob is None:
        return None, None
    if prob.is_public or (user and user["is_admin"]):
        return prob.id, prob.title
    return None, None


@router.get("/board")
def board_list(
    request: Request,
    board: str = "FREE",
    page: int = 1,
    q: str = "",
    problem_id: str = "",
    db: Session = Depends(get_db),
):
    user = current_user(request, db)
    board_code = _normalize_board(board)
    board_info = config.BOARD_CATEGORIES[board_code]

    conditions = [BoardPost.board == board_code]

    q_clean = q.strip()
    if q_clean:
        like_pat = f"%{q_clean}%"
        conditions.append(
            or_(
                BoardPost.title.like(like_pat),
                BoardPost.content.like(like_pat),
                (User.is_deleted == 0) & User.username.like(like_pat),
            )
        )

    pid_filter: int | None = None
    pid_raw = problem_id.strip()
    if pid_raw.isdigit():
        pid_filter = int(pid_raw)
        conditions.append(BoardPost.problem_id == pid_filter)
        if not (user and user["is_admin"]):
            conditions.append(Problem.is_public == 1)

    total = (
        db.scalar(
            select(func.count(BoardPost.id))
            .select_from(BoardPost)
            .join(User, User.id == BoardPost.user_id)
            .outerjoin(Problem, Problem.id == BoardPost.problem_id)
            .where(*conditions)
        )
        or 0
    )
    pg = _paginate(total, page, BOARD_PAGE_SIZE)

    like_cnt_sq = (
        select(func.count(BoardPostLike.user_id))
        .where(BoardPostLike.post_id == BoardPost.id)
        .correlate(BoardPost)
        .scalar_subquery()
    )
    comment_cnt_sq = (
        select(func.count(BoardComment.id))
        .where(BoardComment.post_id == BoardPost.id)
        .correlate(BoardPost)
        .scalar_subquery()
    )
    rows = db.execute(
        select(
            BoardPost,
            User.username,
            User.is_deleted,
            Problem,
            like_cnt_sq.label("like_count"),
            comment_cnt_sq.label("comment_count"),
        )
        .join(User, User.id == BoardPost.user_id)
        .outerjoin(Problem, Problem.id == BoardPost.problem_id)
        .where(*conditions)
        .order_by(BoardPost.is_pinned.desc(), BoardPost.id.desc())
        .limit(BOARD_PAGE_SIZE)
        .offset(pg["offset"])
    ).all()

    posts = []
    for post_obj, username, user_is_deleted, prob_obj, like_count, comment_count in rows:
        vis_pid, vis_ptitle = _visible_problem_fields(prob_obj, user)
        posts.append(
            {
                "id": post_obj.id,
                "title": post_obj.title,
                "username": username,
                "user_is_deleted": bool(user_is_deleted),
                "is_pinned": bool(post_obj.is_pinned),
                "like_count": int(like_count or 0),
                "comment_count": int(comment_count or 0),
                "created_at": post_obj.created_at,
                "problem_id": vis_pid,
                "problem_title": vis_ptitle,
            }
        )

    filter_problem = None
    if pid_filter is not None:
        prow = db.get(Problem, pid_filter)
        if prow is not None and (prow.is_public or (user and user["is_admin"])):
            filter_problem = {"id": prow.id, "title": prow.title, "is_public": prow.is_public}

    my_problems = get_user_problem_states(db, user["id"]) if user else {}
    q_params: dict[str, str] = {}
    if board_code != "FREE":
        q_params["board"] = board_code
    if q_clean:
        q_params["q"] = q_clean
    if pid_filter is not None:
        q_params["problem_id"] = str(pid_filter)
    query = urlencode(q_params)

    return render(
        request,
        db,
        "board_list.html",
        board_code=board_code,
        board_info=board_info,
        boards=config.BOARD_CATEGORIES,
        posts=posts,
        pg=pg,
        q=q_clean,
        problem_id=str(pid_filter) if pid_filter is not None else "",
        filter_problem=filter_problem,
        query=query,
        my_problems=my_problems,
    )


@router.get("/board/new")
def board_new_form(
    request: Request,
    board: str = "FREE",
    problem_id: str = "",
    db: Session = Depends(get_db),
):
    user = require_user(request, db)
    board_code = _normalize_board(board)
    pid_prefill = problem_id.strip() if problem_id.strip().isdigit() else ""
    return render(
        request,
        db,
        "board_form.html",
        mode="create",
        board_code=board_code,
        board_info=config.BOARD_CATEGORIES[board_code],
        post=None,
        form_data={
            "title": "",
            "content": "",
            "problem_id": pid_prefill,
            "is_pinned": False,
        },
        error="",
        can_pin=bool(user["is_admin"]),
    )


@router.post("/board/new")
def board_create(
    request: Request,
    board: str = Form("FREE"),
    title: str = Form(""),
    content: str = Form(""),
    problem_id: str = Form(""),
    is_pinned: str | None = Form(None),
    db: Session = Depends(get_db),
):
    user = require_user(request, db)
    board_code = _normalize_board(board)
    title_clean = title.strip()
    content_clean = content.strip()
    pin_flag = 1 if (user["is_admin"] and is_pinned == "1") else 0

    def _err(msg: str, status_code: int = 400):
        return render(
            request,
            db,
            "board_form.html",
            status_code=status_code,
            mode="create",
            board_code=board_code,
            board_info=config.BOARD_CATEGORIES[board_code],
            post=None,
            form_data={
                "title": title,
                "content": content,
                "problem_id": problem_id.strip(),
                "is_pinned": bool(pin_flag),
            },
            error=msg,
            can_pin=bool(user["is_admin"]),
        )

    ratelimit.check_rate_limit("board_post", f"uid:{user['id']}", limit=20, window_seconds=300)

    if not title_clean:
        return _err("제목을 입력해 주세요.")
    if len(title_clean) > config.MAX_POST_TITLE_LEN:
        return _err(f"제목은 {config.MAX_POST_TITLE_LEN}자 이하로 입력해 주세요.")
    if not content_clean:
        return _err("본문을 입력해 주세요.")
    if len(content_clean) > config.MAX_POST_CONTENT_LEN:
        return _err(f"본문은 {config.MAX_POST_CONTENT_LEN}자 이하로 입력해 주세요.")

    parsed_pid, pid_err = _parse_optional_problem_id(db, problem_id, user)
    if pid_err:
        return _err(pid_err)

    ts = now()
    with transaction(db):
        post_obj = BoardPost(
            board=board_code,
            user_id=user["id"],
            title=title_clean,
            content=content_clean,
            problem_id=parsed_pid,
            is_pinned=pin_flag,
            created_at=ts,
            updated_at=ts,
        )
        db.add(post_obj)
        db.flush()
        post_id = post_obj.id

    flash(request, "게시글을 작성했습니다.", "success")
    return RedirectResponse(f"/board/{post_id}", status_code=303)


@router.get("/board/{post_id}")
def board_detail(
    request: Request,
    post_id: int,
    db: Session = Depends(get_db),
):
    user = current_user(request, db)
    post_obj, username, user_is_deleted, prob_obj, like_count = _get_post_bundle(db, post_id)
    vis_pid, vis_ptitle = _visible_problem_fields(prob_obj, user)

    liked = False
    if user:
        liked = db.get(BoardPostLike, (post_id, user["id"])) is not None

    can_edit = bool(user and (user["is_admin"] or user["id"] == post_obj.user_id))
    can_pin = bool(user and user["is_admin"])
    board_code = _normalize_board(post_obj.board)
    my_problems = get_user_problem_states(db, user["id"]) if user else {}

    post = {
        "id": post_obj.id,
        "board": board_code,
        "user_id": post_obj.user_id,
        "username": username,
        "user_is_deleted": user_is_deleted,
        "title": post_obj.title,
        "content": post_obj.content,
        "problem_id": vis_pid,
        "problem_title": vis_ptitle,
        "is_pinned": bool(post_obj.is_pinned),
        "like_count": like_count,
        "liked": liked,
        "created_at": post_obj.created_at,
        "updated_at": post_obj.updated_at,
    }

    comment_rows = db.execute(
        select(BoardComment, User.username, User.is_deleted)
        .join(User, User.id == BoardComment.user_id)
        .where(BoardComment.post_id == post_id)
        .order_by(BoardComment.id.asc())
    ).all()
    comments = [
        {
            "id": c.id,
            "user_id": c.user_id,
            "username": c_username,
            "user_is_deleted": bool(c_is_deleted),
            "content": c.content,
            "created_at": c.created_at,
            "updated_at": c.updated_at,
            "can_delete": bool(user and (user["is_admin"] or user["id"] == c.user_id)),
        }
        for c, c_username, c_is_deleted in comment_rows
    ]

    return render(
        request,
        db,
        "board_post.html",
        post=post,
        board_info=config.BOARD_CATEGORIES[board_code],
        can_edit=can_edit,
        can_pin=can_pin,
        comments=comments,
        my_problems=my_problems,
    )


@router.get("/board/{post_id}/edit")
def board_edit_form(
    request: Request,
    post_id: int,
    db: Session = Depends(get_db),
):
    user = require_user(request, db)
    post_obj, _, _, prob_obj, _ = _get_post_bundle(db, post_id)
    if not (user["is_admin"] or user["id"] == post_obj.user_id):
        raise HTTPException(403, "게시글을 수정할 권한이 없습니다.")

    board_code = _normalize_board(post_obj.board)
    vis_pid, _ = _visible_problem_fields(prob_obj, user)
    return render(
        request,
        db,
        "board_form.html",
        mode="edit",
        board_code=board_code,
        board_info=config.BOARD_CATEGORIES[board_code],
        post=post_obj,
        form_data={
            "title": post_obj.title,
            "content": post_obj.content,
            "problem_id": str(vis_pid) if vis_pid is not None else "",
            "is_pinned": bool(post_obj.is_pinned),
        },
        error="",
        can_pin=bool(user["is_admin"]),
    )


@router.post("/board/{post_id}/edit")
def board_edit_submit(
    request: Request,
    post_id: int,
    title: str = Form(""),
    content: str = Form(""),
    problem_id: str = Form(""),
    is_pinned: str | None = Form(None),
    db: Session = Depends(get_db),
):
    user = require_user(request, db)
    post_obj, _, _, _, _ = _get_post_bundle(db, post_id)
    if not (user["is_admin"] or user["id"] == post_obj.user_id):
        raise HTTPException(403, "게시글을 수정할 권한이 없습니다.")

    board_code = _normalize_board(post_obj.board)
    title_clean = title.strip()
    content_clean = content.strip()
    pin_flag = (1 if is_pinned == "1" else 0) if user["is_admin"] else int(post_obj.is_pinned)

    def _err(msg: str, status_code: int = 400):
        return render(
            request,
            db,
            "board_form.html",
            status_code=status_code,
            mode="edit",
            board_code=board_code,
            board_info=config.BOARD_CATEGORIES[board_code],
            post=post_obj,
            form_data={
                "title": title,
                "content": content,
                "problem_id": problem_id.strip(),
                "is_pinned": bool(pin_flag),
            },
            error=msg,
            can_pin=bool(user["is_admin"]),
        )

    if not title_clean:
        return _err("제목을 입력해 주세요.")
    if len(title_clean) > config.MAX_POST_TITLE_LEN:
        return _err(f"제목은 {config.MAX_POST_TITLE_LEN}자 이하로 입력해 주세요.")
    if not content_clean:
        return _err("본문을 입력해 주세요.")
    if len(content_clean) > config.MAX_POST_CONTENT_LEN:
        return _err(f"본문은 {config.MAX_POST_CONTENT_LEN}자 이하로 입력해 주세요.")

    parsed_pid, pid_err = _parse_optional_problem_id(db, problem_id, user)
    if pid_err:
        return _err(pid_err)

    with transaction(db):
        post_obj.title = title_clean
        post_obj.content = content_clean
        post_obj.problem_id = parsed_pid
        post_obj.is_pinned = pin_flag
        post_obj.updated_at = now()

    flash(request, "게시글을 수정했습니다.", "success")
    return RedirectResponse(f"/board/{post_id}", status_code=303)


@router.post("/board/{post_id}/delete")
def board_delete(
    request: Request,
    post_id: int,
    db: Session = Depends(get_db),
):
    user = require_user(request, db)
    post_obj = db.get(BoardPost, post_id)
    if post_obj is None:
        raise HTTPException(404, "게시글을 찾을 수 없습니다.")
    if not (user["is_admin"] or user["id"] == post_obj.user_id):
        raise HTTPException(403, "게시글을 삭제할 권한이 없습니다.")

    with transaction(db):
        db.delete(post_obj)

    flash(request, "게시글을 삭제했습니다.", "info")
    return RedirectResponse("/board", status_code=303)


@router.post("/board/{post_id}/like")
def board_toggle_like(
    request: Request,
    post_id: int,
    db: Session = Depends(get_db),
):
    user = require_user(request, db)
    ratelimit.check_rate_limit("board_like", f"uid:{user['id']}", limit=60, window_seconds=60)

    if db.get(BoardPost, post_id) is None:
        raise HTTPException(404, "게시글을 찾을 수 없습니다.")

    with transaction(db):
        existing = db.get(BoardPostLike, (post_id, user["id"]))
        if existing is not None:
            db.delete(existing)
        else:
            db.add(BoardPostLike(post_id=post_id, user_id=user["id"], created_at=now()))

    return RedirectResponse(f"/board/{post_id}", status_code=303)


@router.post("/board/{post_id}/pin")
def board_toggle_pin(
    request: Request,
    post_id: int,
    db: Session = Depends(get_db),
):
    require_admin(request, db)
    post_obj = db.get(BoardPost, post_id)
    if post_obj is None:
        raise HTTPException(404, "게시글을 찾을 수 없습니다.")

    new_pin = 0 if post_obj.is_pinned else 1
    with transaction(db):
        post_obj.is_pinned = new_pin

    flash(request, "게시글을 상단에 고정했습니다." if new_pin else "게시글 고정을 해제했습니다.", "success")
    return RedirectResponse(f"/board/{post_id}", status_code=303)


@router.post("/board/{post_id}/comments")
def board_comment_create(
    request: Request,
    post_id: int,
    content: str = Form(""),
    db: Session = Depends(get_db),
):
    user = require_user(request, db)
    ratelimit.check_rate_limit("board_comment", f"uid:{user['id']}", limit=30, window_seconds=300)

    if db.get(BoardPost, post_id) is None:
        raise HTTPException(404, "게시글을 찾을 수 없습니다.")

    content_clean = content.replace("\r\n", "\n").strip()
    if not content_clean:
        flash(request, "댓글 내용을 입력해 주세요.", "error")
        return RedirectResponse(f"/board/{post_id}#comments", status_code=303)
    if len(content_clean) > config.MAX_COMMENT_CONTENT_LEN:
        flash(request, f"댓글은 {config.MAX_COMMENT_CONTENT_LEN}자 이하로 입력해 주세요.", "error")
        return RedirectResponse(f"/board/{post_id}#comments", status_code=303)

    ts = now()
    with transaction(db):
        db.add(
            BoardComment(
                post_id=post_id,
                user_id=user["id"],
                content=content_clean,
                created_at=ts,
                updated_at=ts,
            )
        )

    flash(request, "댓글을 작성했습니다.", "success")
    return RedirectResponse(f"/board/{post_id}#comments", status_code=303)


@router.post("/board/{post_id}/comments/{comment_id}/delete")
def board_comment_delete(
    request: Request,
    post_id: int,
    comment_id: int,
    db: Session = Depends(get_db),
):
    user = require_user(request, db)
    comment = db.get(BoardComment, comment_id)
    if comment is None or comment.post_id != post_id:
        raise HTTPException(404, "댓글을 찾을 수 없습니다.")
    if not (user["is_admin"] or user["id"] == comment.user_id):
        raise HTTPException(403, "댓글을 삭제할 권한이 없습니다.")

    with transaction(db):
        db.delete(comment)

    flash(request, "댓글을 삭제했습니다.", "info")
    return RedirectResponse(f"/board/{post_id}#comments", status_code=303)
