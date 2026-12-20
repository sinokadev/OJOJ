"""Judging queue and verdict calculation (shared by the judgehost API and admin pages)."""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta

from . import config, executables
from .db import now, transaction

log = logging.getLogger("oj.judging")


def _reclaim_stale_judgings_in_tx(conn: sqlite3.Connection) -> int:
    """Requeue or fail unfinished judgings that received no progress past the timeout.

    Must be called inside an active transaction.
    """
    now_dt = datetime.now(config.get_tz())
    initial_cutoff = (now_dt - timedelta(seconds=config.STALE_JUDGING_INITIAL_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")
    active_cutoff = (now_dt - timedelta(seconds=config.STALE_JUDGING_TIMEOUT_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")

    stale_rows = conn.execute(
        """
        SELECT j.id, j.submission_id, j.judgehost, j.started_at, j.compile_success,
               (SELECT COUNT(*) FROM judging_runs r WHERE r.judging_id = j.id) AS run_cnt,
               COALESCE((SELECT MAX(r.created_at) FROM judging_runs r WHERE r.judging_id = j.id), j.started_at) AS last_activity
        FROM judgings j
        JOIN submissions s ON s.id = j.submission_id
        WHERE j.valid = 1 AND j.ended_at IS NULL AND s.result = 'JG'
        """
    ).fetchall()

    ts = now()
    reclaimed = 0
    for r in stale_rows:
        is_initial_stall = (r["compile_success"] is None and r["run_cnt"] == 0)
        cutoff = initial_cutoff if is_initial_stall else active_cutoff
        if r["last_activity"] > cutoff:
            continue

        prior_timeouts = conn.execute(
            "SELECT COUNT(*) FROM judgings WHERE submission_id = ? AND error LIKE 'judging timed out%'",
            (r["submission_id"],),
        ).fetchone()[0]

        if prior_timeouts + 1 >= config.MAX_STALE_RETRIES:
            err = (
                f"judging timed out {prior_timeouts + 1} times on judgehost '{r['judgehost']}' "
                f"(last activity: {r['last_activity']})"
            )
            conn.execute(
                "UPDATE judgings SET result = 'IE', ended_at = ?, error = ? WHERE id = ?",
                (ts, err, r["id"]),
            )
            conn.execute(
                "UPDATE submissions SET result = 'IE', judged_at = ? WHERE id = ? AND result = 'JG'",
                (ts, r["submission_id"]),
            )
            log.warning("marked submission #%s as IE after %d judging timeouts", r["submission_id"], prior_timeouts + 1)
        else:
            err = f"judging timed out on judgehost '{r['judgehost']}' (auto-requeued, last activity: {r['last_activity']})"
            conn.execute(
                "UPDATE judgings SET valid = 0, ended_at = ?, error = ? WHERE id = ?",
                (ts, err, r["id"]),
            )
            conn.execute(
                "UPDATE submissions SET result = 'PD' WHERE id = ? AND result = 'JG'",
                (r["submission_id"],),
            )
            log.warning("auto-requeued stale submission #%s (judging #%s)", r["submission_id"], r["id"])
        reclaimed += 1
    return reclaimed


def reclaim_stale_judgings(conn: sqlite3.Connection) -> int:
    with transaction(conn):
        return _reclaim_stale_judgings_in_tx(conn)


def abort_judging(conn: sqlite3.Connection, judging_id: int, error: str) -> None:
    """Invalidate a freshly assigned judging and return its submission to PD."""
    with transaction(conn):
        j = conn.execute("SELECT id, submission_id FROM judgings WHERE id = ?", (judging_id,)).fetchone()
        if j is None:
            return
        conn.execute(
            "UPDATE judgings SET valid = 0, ended_at = ?, error = ? WHERE id = ? AND ended_at IS NULL",
            (now(), error[:2000], j["id"]),
        )
        conn.execute(
            "UPDATE submissions SET result = 'PD' WHERE id = ? AND result = 'JG'",
            (j["submission_id"],),
        )


def assign_next(conn: sqlite3.Connection, hostname: str) -> dict | None:
    """Atomically take the oldest pending submission and create a judging for it."""
    with transaction(conn):
        conn.execute(
            "INSERT INTO judgehosts (hostname, active, polltime) VALUES (?, 1, ?)"
            " ON CONFLICT(hostname) DO UPDATE SET polltime = excluded.polltime",
            (hostname, now()),
        )
        _reclaim_stale_judgings_in_tx(conn)
        active = conn.execute("SELECT active FROM judgehosts WHERE hostname = ?", (hostname,)).fetchone()
        if not active["active"]:
            return None
        sub = conn.execute(
            "SELECT s.*, p.time_limit_ms, p.memory_limit_mb, p.is_special_judge,"
            " p.is_interactive, p.pass_limit, p.validator_code, p.validator_files_json"
            " FROM submissions s"
            " JOIN problems p ON p.id = s.problem_id"
            " WHERE s.result = 'PD' ORDER BY s.id LIMIT 1"
        ).fetchone()
        if sub is None:
            return None
        tcs = conn.execute(
            "SELECT id, rank, md5_input, md5_output FROM testcases WHERE problem_id = ? ORDER BY rank, id",
            (sub["problem_id"],),
        ).fetchall()
        if not tcs:
            ts = now()
            conn.execute(
                "INSERT INTO judgings (submission_id, judgehost, started_at, ended_at, result, valid, error)"
                " VALUES (?, ?, ?, ?, 'IE', 1, 'problem has no testcases')",
                (sub["id"], hostname, ts, ts),
            )
            conn.execute(
                "UPDATE submissions SET result = 'IE', judged_at = ? WHERE id = ?",
                (ts, sub["id"]),
            )
            log.warning("submission #%s (problem #%s) marked IE: problem has no testcases", sub["id"], sub["problem_id"])
            return None
        cur = conn.execute(
            "INSERT INTO judgings (submission_id, judgehost, started_at, valid) VALUES (?, ?, ?, 1)",
            (sub["id"], hostname, now()),
        )
        judging_id = cur.lastrowid
        conn.execute("UPDATE submissions SET result = 'JG' WHERE id = ?", (sub["id"],))

    lang = config.LANGUAGES[sub["language"]]
    maxruntime = sub["time_limit_ms"] / 1000 * lang["time_factor"] + lang["time_extra"]
    use_spj = bool(
        sub["is_special_judge"]
        and ((sub["validator_code"] or "").strip() or (sub["validator_files_json"] or "").strip())
    )
    is_interactive = bool(use_spj and sub["is_interactive"])
    run_id = executables.problem_run_id(sub["problem_id"]) if is_interactive else "run"
    compare_id = "compare" if is_interactive else (executables.problem_compare_id(sub["problem_id"]) if use_spj else "compare")
    pass_limit = max(1, int(sub["pass_limit"] or 1)) if use_spj else 1
    return {
        "submitid": sub["id"],
        "cid": config.ARCHIVE_CID,
        "teamid": sub["user_id"],
        "probid": sub["problem_id"],
        "langid": sub["language"],
        "language_extensions": lang["extensions"],
        "filter_compiler_files": True,
        "rejudgingid": None,
        "entry_point": None,
        "origsubmitid": None,
        "maxruntime": round(maxruntime, 3),
        "memlimit": sub["memory_limit_mb"] * 1024,
        "outputlimit": config.DEFAULT_OUTPUT_LIMIT_KB,
        "pass_limit": pass_limit,
        "run": run_id,
        "compare": compare_id,
        "compare_args": "",
        "compile_script": sub["language"],
        "combined_run_compare": is_interactive,
        "compare_md5sum": executables.get_md5(compare_id, conn=conn),
        "run_md5sum": executables.get_md5(run_id, conn=conn),
        "compile_script_md5sum": executables.get_md5(sub["language"]),
        "judgingid": judging_id,
        "testcases": {
            str(i): {
                "testcaseid": t["id"],
                "rank": t["rank"],
                "md5sum_input": t["md5_input"],
                "md5sum_output": t["md5_output"],
            }
            for i, t in enumerate(tcs, 1)
        },
    }


def finish(conn: sqlite3.Connection, judging: sqlite3.Row, result: str,
           time_ms: int | None = None, memory_kb: int | None = None, error: str | None = None) -> None:
    ts = now()
    conn.execute(
        "UPDATE judgings SET result = ?, ended_at = ?, error = COALESCE(?, error) WHERE id = ?",
        (result, ts, error, judging["id"]),
    )
    conn.execute(
        "UPDATE submissions SET result = ?, time_ms = ?, memory_kb = ?, judged_at = ? WHERE id = ?",
        (result, time_ms, memory_kb, ts, judging["submission_id"]),
    )


def try_finalize(conn: sqlite3.Connection, judging: sqlite3.Row) -> str | None:
    """Determine the verdict from the runs so far. Returns the final result or None if still running."""
    sub = conn.execute("SELECT problem_id FROM submissions WHERE id = ?", (judging["submission_id"],)).fetchone()
    tcs = conn.execute(
        "SELECT id FROM testcases WHERE problem_id = ? ORDER BY rank, id", (sub["problem_id"],)
    ).fetchall()
    runs = {
        r["testcase_id"]: r
        for r in conn.execute("SELECT * FROM judging_runs WHERE judging_id = ?", (judging["id"],)).fetchall()
    }
    if not tcs:
        finish(conn, judging, "IE", error="problem has no testcases")
        return "IE"

    verdict = "AC"
    for tc in tcs:
        run = runs.get(tc["id"])
        if run is None:
            return None  # still waiting for results
        code = config.RUNRESULT_MAP.get(run["runresult"], "RE")
        if code != "AC":
            verdict = code
            break

    times = [r["runtime"] for r in runs.values() if r["runtime"] is not None]
    mems = [r["memory_kb"] for r in runs.values() if r["memory_kb"] is not None]
    time_ms = int(round(max(times) * 1000)) if times else None
    memory_kb = max(mems) if mems else None
    if verdict == "TLE":
        time_ms = None  # BOJ style: no time shown for TLE
    if verdict in ("MLE",):
        memory_kb = None
    finish(conn, judging, verdict, time_ms, memory_kb)
    return verdict


def rejudge_submissions(conn: sqlite3.Connection, where: str, params: tuple) -> int:
    with transaction(conn):
        ids = [r["id"] for r in conn.execute(f"SELECT id FROM submissions WHERE {where}", params).fetchall()]
        for sid in ids:
            conn.execute("UPDATE judgings SET valid = 0 WHERE submission_id = ? AND valid = 1", (sid,))
            conn.execute(
                "UPDATE submissions SET result = 'PD', time_ms = NULL, memory_kb = NULL, judged_at = NULL WHERE id = ?",
                (sid,),
            )
    return len(ids)


def latest_judging(conn: sqlite3.Connection, submission_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM judgings WHERE submission_id = ? ORDER BY valid DESC, id DESC LIMIT 1", (submission_id,)
    ).fetchone()
