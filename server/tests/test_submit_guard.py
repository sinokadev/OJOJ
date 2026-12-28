"""Tests preventing users from submitting while any of their submissions is PD/JG."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import Request
from sqlalchemy import func, select

from oj import config, db, ratelimit, security
from oj.models import Problem, Submission, User
from oj.routes import web as web_routes


def _make_request(*, method: str = "GET", path: str = "/", session: dict | None = None) -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "session": session if session is not None else {},
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


class TestSubmitWhileJudgingGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        data_dir = Path(self._tmp.name)
        self._patches = [
            mock.patch.object(config, "DATA_DIR", data_dir),
            mock.patch.object(config, "DB_PATH", data_dir / "oj.sqlite3"),
            mock.patch.object(config, "TESTCASE_DIR", data_dir / "testcases"),
            mock.patch.object(config, "ASSETS_DIR", data_dir / "assets"),
            mock.patch.object(config, "CONFIG_FILE", data_dir / "config.toml"),
        ]
        for p in self._patches:
            p.start()
        db.reset_engine()
        ratelimit.reset()
        db.init_db()

        conn = db.open_session()
        try:
            with db.transaction(conn):
                ts = db.now()
                alice = User(username="alice", password_hash=security.hash_password("pw123456"), created_at=ts)
                bob = User(username="bob", password_hash=security.hash_password("pw123456"), created_at=ts)
                conn.add_all([alice, bob])
                conn.add(
                    Problem(
                        id=1099,
                        title="Second",
                        is_public=1,
                        created_at=ts,
                        updated_at=ts,
                    )
                )
                conn.flush()
                self.alice_id = alice.id
                self.alice_pw_hash = alice.password_hash
                self.bob_id = bob.id
                self.bob_pw_hash = bob.password_hash
        finally:
            conn.close()

    def tearDown(self) -> None:
        db.reset_engine()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _session_for(self, uid: int) -> dict:
        pw_hash = self.alice_pw_hash if uid == self.alice_id else self.bob_pw_hash
        return {"uid": uid, "pw_sig": security.password_fingerprint(pw_hash)}

    def _submit(self, uid: int, problem_id: int, source: str = "print(1)", language: str = "python3"):
        req = _make_request(method="POST", path=f"/problems/{problem_id}/submit", session=self._session_for(uid))
        conn = db.open_session()
        try:
            return web_routes.submit(req, problem_id, language=language, source=source, conn=conn)
        finally:
            conn.close()

    def _submit_form(self, uid: int, problem_id: int):
        req = _make_request(method="GET", path=f"/problems/{problem_id}/submit", session=self._session_for(uid))
        conn = db.open_session()
        try:
            return web_routes.submit_form(req, problem_id, conn=conn)
        finally:
            conn.close()

    def test_blocks_while_pd_or_jg_and_allows_other_user_or_after_done(self) -> None:
        # 1. Alice submits problem 1000 -> 303, creates PD submission
        res = self._submit(self.alice_id, 1000, source="print(42)")
        self.assertEqual(res.status_code, 303)

        # 2. Submit form on a DIFFERENT problem (1099) shows active notice and disables button
        form_res = self._submit_form(self.alice_id, 1099)
        body = form_res.body.decode("utf-8")
        self.assertEqual(form_res.status_code, 200)
        self.assertIn("채점 중인 제출", body)
        self.assertIn("disabled", body)

        # 3. Direct POST while PD -> 409, preserves code, no new submission added
        blocked_pd = self._submit(self.alice_id, 1099, source="print(99)")
        self.assertEqual(blocked_pd.status_code, 409)
        self.assertIn("print(99)", blocked_pd.body.decode("utf-8"))

        # 4. Transition submission to JG -> still blocked with 409
        conn = db.open_session()
        try:
            sub = conn.scalars(select(Submission).where(Submission.user_id == self.alice_id)).one()
            sub_id = sub.id
            with db.transaction(conn):
                sub.result = "JG"
        finally:
            conn.close()

        blocked_jg = self._submit(self.alice_id, 1099, source="print(100)")
        self.assertEqual(blocked_jg.status_code, 409)

        # 5. Bob is unaffected and can submit while Alice is JG
        bob_res = self._submit(self.bob_id, 1000, source="print(7)")
        self.assertEqual(bob_res.status_code, 303)

        # 6. Once Alice's submission finishes (AC), Alice can submit again
        conn = db.open_session()
        try:
            with db.transaction(conn):
                sub = conn.get(Submission, sub_id)
                assert sub is not None
                sub.result = "AC"
        finally:
            conn.close()

        alice_res2 = self._submit(self.alice_id, 1099, source="print(123)")
        self.assertEqual(alice_res2.status_code, 303)

        conn = db.open_session()
        try:
            alice_count = conn.scalar(
                select(func.count(Submission.id)).where(Submission.user_id == self.alice_id)
            )
            self.assertEqual(alice_count, 2)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
