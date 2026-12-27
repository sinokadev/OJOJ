"""Judging queue and verdict calculation (SQLAlchemy 2.0 ORM)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from . import config, executables
from .db import now, transaction
from .models import Judgehost, Judging, JudgingRun, Problem, Submission, Testcase

log = logging.getLogger("oj.judging")


def _reclaim_stale_judgings_in_tx(db: Session) -> int:
    """Requeue or fail unfinished judgings that received no progress past the timeout.

    Must be called inside an active transaction.
    """
    now_dt = datetime.now(config.get_tz())
    initial_cutoff = (now_dt - timedelta(seconds=config.STALE_JUDGING_INITIAL_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")
    active_cutoff = (now_dt - timedelta(seconds=config.STALE_JUDGING_TIMEOUT_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")

    run_cnt_sq = (
        select(func.count(JudgingRun.id))
        .where(JudgingRun.judging_id == Judging.id)
        .correlate(Judging)
        .scalar_subquery()
    )
    last_run_sq = (
        select(func.max(JudgingRun.created_at))
        .where(JudgingRun.judging_id == Judging.id)
        .correlate(Judging)
        .scalar_subquery()
    )

    stmt = (
        select(
            Judging,
            run_cnt_sq.label("run_cnt"),
            func.coalesce(last_run_sq, Judging.started_at).label("last_activity"),
        )
        .join(Submission, Submission.id == Judging.submission_id)
        .where(Judging.valid == 1, Judging.ended_at.is_(None), Submission.result == "JG")
    )
    stale_rows = db.execute(stmt).all()

    ts = now()
    reclaimed = 0
    for j, run_cnt, last_activity in stale_rows:
        is_initial_stall = j.compile_success is None and (run_cnt or 0) == 0
        cutoff = initial_cutoff if is_initial_stall else active_cutoff
        if last_activity > cutoff:
            continue

        prior_timeouts = (
            db.scalar(
                select(func.count(Judging.id)).where(
                    Judging.submission_id == j.submission_id,
                    Judging.error.like("judging timed out%"),
                )
            )
            or 0
        )

        if prior_timeouts + 1 >= config.MAX_STALE_RETRIES:
            err = (
                f"judging timed out {prior_timeouts + 1} times on judgehost '{j.judgehost}' "
                f"(last activity: {last_activity})"
            )
            j.result = "IE"
            j.ended_at = ts
            j.error = err
            db.execute(
                update(Submission)
                .where(Submission.id == j.submission_id, Submission.result == "JG")
                .values(result="IE", judged_at=ts)
            )
            log.warning("marked submission #%s as IE after %d judging timeouts", j.submission_id, prior_timeouts + 1)
        else:
            err = f"judging timed out on judgehost '{j.judgehost}' (auto-requeued, last activity: {last_activity})"
            j.valid = 0
            j.ended_at = ts
            j.error = err
            db.execute(
                update(Submission)
                .where(Submission.id == j.submission_id, Submission.result == "JG")
                .values(result="PD")
            )
            log.warning("auto-requeued stale submission #%s (judging #%s)", j.submission_id, j.id)
        reclaimed += 1
    return reclaimed


def reclaim_stale_judgings(db: Session) -> int:
    with transaction(db):
        return _reclaim_stale_judgings_in_tx(db)


def abort_judging(db: Session, judging_id: int, error: str) -> None:
    """Invalidate a freshly assigned judging and return its submission to PD."""
    with transaction(db):
        j = db.get(Judging, judging_id)
        if j is None:
            return
        if j.ended_at is None:
            j.valid = 0
            j.ended_at = now()
            j.error = error[:2000]
        db.execute(
            update(Submission)
            .where(Submission.id == j.submission_id, Submission.result == "JG")
            .values(result="PD")
        )


def assign_next(db: Session, hostname: str) -> dict | None:
    """Atomically take the oldest pending submission and create a judging for it."""
    with transaction(db):
        ts = now()
        db.execute(
            sqlite_insert(Judgehost)
            .values(hostname=hostname, active=1, polltime=ts)
            .on_conflict_do_update(
                index_elements=[Judgehost.hostname],
                set_={"polltime": ts},
            )
        )
        _reclaim_stale_judgings_in_tx(db)
        jh = db.get(Judgehost, hostname)
        if jh is None or not jh.active:
            return None

        row = db.execute(
            select(Submission, Problem)
            .join(Problem, Problem.id == Submission.problem_id)
            .where(Submission.result == "PD")
            .order_by(Submission.id)
            .limit(1)
        ).first()
        if row is None:
            return None
        sub, prob = row

        tcs = list(
            db.scalars(
                select(Testcase)
                .where(Testcase.problem_id == sub.problem_id)
                .order_by(Testcase.rank, Testcase.id)
            )
        )
        if not tcs:
            ts2 = now()
            db.add(
                Judging(
                    submission_id=sub.id,
                    judgehost=hostname,
                    started_at=ts2,
                    ended_at=ts2,
                    result="IE",
                    valid=1,
                    error="problem has no testcases",
                )
            )
            sub.result = "IE"
            sub.judged_at = ts2
            log.warning("submission #%s (problem #%s) marked IE: problem has no testcases", sub.id, sub.problem_id)
            return None

        j = Judging(submission_id=sub.id, judgehost=hostname, started_at=now(), valid=1)
        db.add(j)
        db.flush()
        judging_id = j.id
        sub.result = "JG"

    lang = config.get_language(sub.language)
    if prob.no_extra_time:
        maxruntime = prob.time_limit_ms / 1000
    else:
        maxruntime = prob.time_limit_ms / 1000 * lang["time_factor"] + lang["time_extra"]
    use_spj = bool(
        prob.is_special_judge
        and ((prob.validator_code or "").strip() or (prob.validator_files_json or "").strip())
    )
    is_interactive = bool(use_spj and prob.is_interactive)
    run_id = executables.problem_run_id(sub.problem_id, sub.language) if is_interactive else "run"
    compare_id = (
        "compare"
        if is_interactive
        else (executables.problem_compare_id(sub.problem_id, sub.language) if use_spj else "compare")
    )
    pass_limit = max(1, int(prob.pass_limit or 1)) if use_spj else 1
    return {
        "submitid": sub.id,
        "cid": config.ARCHIVE_CID,
        "teamid": sub.user_id,
        "probid": sub.problem_id,
        "langid": sub.language,
        "language_extensions": lang["extensions"],
        "filter_compiler_files": True,
        "rejudgingid": None,
        "entry_point": None,
        "origsubmitid": None,
        "maxruntime": round(maxruntime, 3),
        "memlimit": int(round((prob.memory_limit_mb * lang["memory_factor"] + lang["memory_extra"]) * 1024)),
        "outputlimit": config.DEFAULT_OUTPUT_LIMIT_KB,
        "pass_limit": pass_limit,
        "run": run_id,
        "compare": compare_id,
        "compare_args": "",
        "compile_script": sub.language,
        "combined_run_compare": is_interactive,
        "compare_md5sum": executables.get_md5(compare_id, conn=db),
        "run_md5sum": executables.get_md5(run_id, conn=db),
        "compile_script_md5sum": executables.get_md5(sub.language),
        "judgingid": judging_id,
        "testcases": {
            str(i): {
                "testcaseid": t.id,
                "rank": t.rank,
                "md5sum_input": t.md5_input,
                "md5sum_output": t.md5_output,
            }
            for i, t in enumerate(tcs, 1)
        },
    }


def finish(
    db: Session,
    judging_obj: Judging,
    result: str,
    time_ms: int | None = None,
    memory_kb: int | None = None,
    error: str | None = None,
) -> None:
    ts = now()
    judging_obj.result = result
    judging_obj.ended_at = ts
    if error is not None:
        judging_obj.error = error
    sub = db.get(Submission, judging_obj.submission_id)
    if sub is not None:
        sub.result = result
        sub.time_ms = time_ms
        sub.memory_kb = memory_kb
        sub.judged_at = ts


def try_finalize(db: Session, judging_obj: Judging) -> str | None:
    """Determine the verdict from the runs so far. Returns the final result or None if still running."""
    sub = db.get(Submission, judging_obj.submission_id)
    assert sub is not None
    tc_ids = list(
        db.scalars(
            select(Testcase.id)
            .where(Testcase.problem_id == sub.problem_id)
            .order_by(Testcase.rank, Testcase.id)
        )
    )
    runs = {
        r.testcase_id: r
        for r in db.scalars(select(JudgingRun).where(JudgingRun.judging_id == judging_obj.id))
    }
    if not tc_ids:
        finish(db, judging_obj, "IE", error="problem has no testcases")
        return "IE"

    verdict = "AC"
    for tid in tc_ids:
        run = runs.get(tid)
        if run is None:
            return None  # still waiting for results
        code = config.RUNRESULT_MAP.get(run.runresult, "RE")
        if code != "AC":
            verdict = code
            break

    times = [r.runtime for r in runs.values() if r.runtime is not None]
    mems = [r.memory_kb for r in runs.values() if r.memory_kb is not None]
    time_ms = int(round(max(times) * 1000)) if times else None
    memory_kb = max(mems) if mems else None
    if verdict == "TLE":
        time_ms = None  # BOJ style: no time shown for TLE
    if verdict in ("MLE",):
        memory_kb = None
    finish(db, judging_obj, verdict, time_ms, memory_kb)
    return verdict


def rejudge_submissions(db: Session, *criteria) -> int:
    with transaction(db):
        ids = list(db.scalars(select(Submission.id).where(*criteria)))
        if ids:
            db.execute(
                update(Judging)
                .where(Judging.submission_id.in_(ids), Judging.valid == 1)
                .values(valid=0)
            )
            db.execute(
                update(Submission)
                .where(Submission.id.in_(ids))
                .values(result="PD", time_ms=None, memory_kb=None, judged_at=None)
            )
    return len(ids)


def latest_judging(db: Session, submission_id: int) -> Judging | None:
    return db.scalar(
        select(Judging)
        .where(Judging.submission_id == submission_id)
        .order_by(Judging.valid.desc(), Judging.id.desc())
        .limit(1)
    )
