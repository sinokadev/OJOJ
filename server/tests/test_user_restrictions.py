"""Tests for admin user restrictions: submit cooldown, indefinite submit ban, and block_all_post."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException, Request
from sqlalchemy import func, select

from oj import config, db, ratelimit, security
from oj.models import Submission, User
from oj.routes import admin as admin_routes
from oj.routes import web as web_routes


def _make_request(
    *,
    method: str = "GET",
    path: str = "/",
    session: dict | None = None,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers or [],
        "client": ("127.0.0.1", 12345),
        "session": session if session is not None else {},
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


class TestUserRestrictions(unittest.TestCase):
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
                admin_user = User(
                    username="admin",
                    password_hash=security.hash_password("adminpw123"),
                    is_admin=1,
                    created_at=ts,
                )
                admin2 = User(
                    username="admin2",
                    password_hash=security.hash_password("admin2pw123"),
                    is_admin=1,
                    created_at=ts,
                )
                alice = User(
                    username="alice",
                    password_hash=security.hash_password("alicepw123"),
                    is_admin=0,
                    created_at=ts,
                )
                conn.add_all([admin_user, admin2, alice])
                conn.flush()
                self.admin_id = admin_user.id
                self.admin_pw_hash = admin_user.password_hash
                self.admin2_id = admin2.id
                self.alice_id = alice.id
                self.alice_pw_hash = alice.password_hash
        finally:
            conn.close()

    def tearDown(self) -> None:
        db.reset_engine()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _session_for(self, uid: int, *, csrf: str = "") -> dict:
        pw_hash = self.admin_pw_hash if uid == self.admin_id else self.alice_pw_hash
        sess = {"uid": uid, "pw_sig": security.password_fingerprint(pw_hash)}
        if csrf:
            sess["csrf_token"] = csrf
        return sess

    def _submit(self, uid: int, source: str = "print(1)"):
        req = _make_request(method="POST", path="/problems/1000/submit", session=self._session_for(uid))
        conn = db.open_session()
        try:
            return web_routes.submit(req, 1000, language="python3", source=source, conn=conn)
        finally:
            conn.close()

    def _finish_all_submissions(self, uid: int) -> None:
        conn = db.open_session()
        try:
            with db.transaction(conn):
                for sub in conn.scalars(select(Submission).where(Submission.user_id == uid)):
                    sub.result = "AC"
        finally:
            conn.close()

    def test_temp_submit_ban_punishment_enforce_expire_and_clear(self) -> None:
        # Admin applies 60s temporary submit ban punishment on alice
        req = _make_request(method="POST", path=f"/admin/users/{self.alice_id}/submit-ban-duration",
                            session=self._session_for(self.admin_id))
        conn = db.open_session()
        try:
            res = admin_routes.set_user_submit_ban_duration(req, self.alice_id, seconds=60, conn=conn)
            self.assertEqual(res.status_code, 303)
        finally:
            conn.close()

        # Alice is immediately blocked (403) even with zero prior submissions, preserving code
        blocked = self._submit(self.alice_id, "print(1)")
        self.assertEqual(blocked.status_code, 403)
        self.assertIn("print(1)", blocked.body.decode("utf-8"))

        # Submit form shows remaining time and disabled button
        form_req = _make_request(method="GET", path="/problems/1000/submit",
                                 session=self._session_for(self.alice_id))
        conn = db.open_session()
        try:
            form_res = web_routes.submit_form(form_req, 1000, conn=conn)
            body = form_res.body.decode("utf-8")
            self.assertIn("제출 제한 중", body)
            self.assertIn("disabled", body)
        finally:
            conn.close()

        # Admin clears the temporary ban early (seconds=0)
        req_clear = _make_request(method="POST", path=f"/admin/users/{self.alice_id}/submit-ban-duration",
                                  session=self._session_for(self.admin_id))
        conn = db.open_session()
        try:
            admin_routes.set_user_submit_ban_duration(req_clear, self.alice_id, seconds=0, conn=conn)
        finally:
            conn.close()

        # Now alice can submit immediately
        res1 = self._submit(self.alice_id, "print(2)")
        self.assertEqual(res1.status_code, 303)
        self._finish_all_submissions(self.alice_id)

        # Past expiry timestamp is automatically treated as expired (no recurring cooldown)
        conn = db.open_session()
        try:
            with db.transaction(conn):
                u = conn.get(User, self.alice_id)
                assert u is not None
                u.submit_ban_until = "2000-01-01 00:00:00"
        finally:
            conn.close()

        res2 = self._submit(self.alice_id, "print(3)")
        self.assertEqual(res2.status_code, 303)
        self._finish_all_submissions(self.alice_id)

        res3 = self._submit(self.alice_id, "print(4)")
        self.assertEqual(res3.status_code, 303)

    def test_indefinite_submit_ban(self) -> None:
        req = _make_request(method="POST", path=f"/admin/users/{self.alice_id}/toggle-submit-ban",
                            session=self._session_for(self.admin_id))
        conn = db.open_session()
        try:
            admin_routes.toggle_user_submit_ban(req, self.alice_id, conn=conn)
        finally:
            conn.close()

        blocked = self._submit(self.alice_id, "print(123)")
        self.assertEqual(blocked.status_code, 403)
        self.assertIn("print(123)", blocked.body.decode("utf-8"))

        conn = db.open_session()
        try:
            self.assertEqual(conn.scalar(select(func.count(Submission.id))), 0)
        finally:
            conn.close()

        # Toggle off -> allowed again
        req_off = _make_request(method="POST", path=f"/admin/users/{self.alice_id}/toggle-submit-ban",
                                session=self._session_for(self.admin_id))
        conn = db.open_session()
        try:
            admin_routes.toggle_user_submit_ban(req_off, self.alice_id, conn=conn)
        finally:
            conn.close()

        ok = self._submit(self.alice_id, "print(456)")
        self.assertEqual(ok.status_code, 303)

    def test_login_ban_blocks_login_and_clears_active_session(self) -> None:
        # Admin cannot login-ban self
        req_self = _make_request(method="POST", path=f"/admin/users/{self.admin_id}/toggle-login-ban",
                                 session=self._session_for(self.admin_id))
        conn = db.open_session()
        try:
            admin_routes.toggle_user_login_ban(req_self, self.admin_id, conn=conn)
            me = conn.get(User, self.admin_id)
            assert me is not None
            self.assertEqual(me.login_banned, 0)
        finally:
            conn.close()

        # Admin bans login for alice
        req_ban = _make_request(method="POST", path=f"/admin/users/{self.alice_id}/toggle-login-ban",
                                session=self._session_for(self.admin_id))
        conn = db.open_session()
        try:
            admin_routes.toggle_user_login_ban(req_ban, self.alice_id, conn=conn)
        finally:
            conn.close()

        # Active session for alice is immediately invalidated by current_user()
        active_req = _make_request(method="GET", path="/problems", session=self._session_for(self.alice_id))
        conn = db.open_session()
        try:
            self.assertIsNone(security.current_user(active_req, conn))
            self.assertNotIn("uid", active_req.session)
        finally:
            conn.close()

        # Login attempt with valid credentials -> 403 login page with "로그인이 제한된 계정입니다."
        login_req = _make_request(method="POST", path="/login", session={})
        conn = db.open_session()
        try:
            res = web_routes.login(login_req, username="alice", password="alicepw123", next="/", conn=conn)
            self.assertEqual(res.status_code, 403)
            self.assertIn("로그인이 제한된 계정입니다.", res.body.decode("utf-8"))
            self.assertNotIn("uid", login_req.session)
        finally:
            conn.close()

        # Toggle off -> alice can log in again
        req_unban = _make_request(method="POST", path=f"/admin/users/{self.alice_id}/toggle-login-ban",
                                  session=self._session_for(self.admin_id))
        conn = db.open_session()
        try:
            admin_routes.toggle_user_login_ban(req_unban, self.alice_id, conn=conn)
        finally:
            conn.close()

        login_ok_req = _make_request(method="POST", path="/login", session={})
        conn = db.open_session()
        try:
            res_ok = web_routes.login(login_ok_req, username="alice", password="alicepw123", next="/", conn=conn)
            self.assertEqual(res_ok.status_code, 303)
            self.assertEqual(login_ok_req.session.get("uid"), self.alice_id)
        finally:
            conn.close()

    def test_admin_and_self_guards_and_profile_display(self) -> None:
        conn = db.open_session()
        try:
            # Self guards for all 3 restriction endpoints
            req = _make_request(method="POST", path="/admin/users/self", session=self._session_for(self.admin_id))
            admin_routes.set_user_submit_ban_duration(req, self.admin_id, seconds=60, conn=conn)
            admin_routes.toggle_user_submit_ban(req, self.admin_id, conn=conn)
            admin_routes.toggle_user_login_ban(req, self.admin_id, conn=conn)
            me = conn.get(User, self.admin_id)
            assert me is not None
            self.assertIsNone(me.submit_ban_until)
            self.assertEqual(me.submit_banned, 0)
            self.assertEqual(me.login_banned, 0)

            # Cannot restrict another admin while is_admin == 1
            admin_routes.set_user_submit_ban_duration(req, self.admin2_id, seconds=60, conn=conn)
            admin_routes.toggle_user_submit_ban(req, self.admin2_id, conn=conn)
            admin_routes.toggle_user_login_ban(req, self.admin2_id, conn=conn)
            a2 = conn.get(User, self.admin2_id)
            assert a2 is not None
            self.assertIsNone(a2.submit_ban_until)
            self.assertEqual(a2.submit_banned, 0)
            self.assertEqual(a2.login_banned, 0)

            # After removing admin privilege, restrictions can be applied
            admin_routes.toggle_admin(req, self.admin2_id, conn=conn)
            admin_routes.set_user_submit_ban_duration(req, self.admin2_id, seconds=120, conn=conn)
            admin_routes.toggle_user_submit_ban(req, self.admin2_id, conn=conn)
            admin_routes.toggle_user_login_ban(req, self.admin2_id, conn=conn)
            a2 = conn.get(User, self.admin2_id)
            assert a2 is not None
            self.assertIsNotNone(a2.submit_ban_until)
            self.assertEqual(a2.submit_banned, 1)
            self.assertEqual(a2.login_banned, 1)

            # User profile shows unified red notice box and strikethrough nickname
            prof_req = _make_request(method="GET", path="/users/admin2")
            prof_res = web_routes.user_profile(prof_req, "admin2", conn=conn)
            body = prof_res.body.decode("utf-8")
            self.assertEqual(prof_res.status_code, 200)
            self.assertIn("flash-error", body)
            self.assertIn("이 사용자는 무기한 제한되었습니다.", body)
            self.assertIn("user-restricted", body)

            # Temporary ban only -> shows exact expiry timestamp in red notice box and strikethrough
            admin_routes.toggle_user_submit_ban(req, self.admin2_id, conn=conn)
            admin_routes.toggle_user_login_ban(req, self.admin2_id, conn=conn)
            a2 = conn.get(User, self.admin2_id)
            assert a2 is not None and a2.submit_ban_until is not None
            prof_res2 = web_routes.user_profile(prof_req, "admin2", conn=conn)
            body2 = prof_res2.body.decode("utf-8")
            self.assertIn(f"이 사용자는 {a2.submit_ban_until}까지 제한되었습니다.", body2)
            self.assertIn("user-restricted", body2)
        finally:
            conn.close()

    def test_bulk_restrictions_page_and_actions(self) -> None:
        conn = db.open_session()
        try:
            with db.transaction(conn):
                bob = User(
                    username="bob",
                    password_hash=security.hash_password("bobpw123"),
                    is_admin=0,
                    created_at=db.now(),
                )
                conn.add(bob)
                conn.flush()
                bob_id = bob.id

            # Render /admin/restrictions page
            get_req = _make_request(method="GET", path="/admin/restrictions", session=self._session_for(self.admin_id))
            page_res = admin_routes.restrictions(get_req, conn=conn)
            self.assertEqual(page_res.status_code, 200)
            self.assertIn("bulk-restrict-form", page_res.body.decode("utf-8"))

            # Bulk apply temp_ban to alice, bob, self, and admin2 -> only alice and bob get restricted
            post_req = _make_request(method="POST", path="/admin/restrictions/bulk", session=self._session_for(self.admin_id))
            res = admin_routes.bulk_restrict_users(
                post_req,
                user_ids=[self.alice_id, bob_id, self.admin_id, self.admin2_id],
                action="temp_ban",
                seconds=90,
                conn=conn,
            )
            self.assertEqual(res.status_code, 303)
            self.assertEqual(res.headers["location"], "/admin/restrictions")

            alice = conn.get(User, self.alice_id)
            bob_row = conn.get(User, bob_id)
            me = conn.get(User, self.admin_id)
            a2 = conn.get(User, self.admin2_id)
            assert alice and bob_row and me and a2
            self.assertIsNotNone(alice.submit_ban_until)
            self.assertIsNotNone(bob_row.submit_ban_until)
            self.assertIsNone(me.submit_ban_until)
            self.assertIsNone(a2.submit_ban_until)

            # Bulk apply submit_ban and then clear_all
            admin_routes.bulk_restrict_users(
                post_req,
                user_ids=[self.alice_id, bob_id],
                action="submit_ban",
                seconds=0,
                conn=conn,
            )
            self.assertEqual(conn.get(User, self.alice_id).submit_banned, 1)
            self.assertEqual(conn.get(User, bob_id).submit_banned, 1)

            admin_routes.bulk_restrict_users(
                post_req,
                user_ids=[self.alice_id, bob_id],
                action="clear_all",
                seconds=0,
                conn=conn,
            )
            alice = conn.get(User, self.alice_id)
            bob_row = conn.get(User, bob_id)
            assert alice and bob_row
            self.assertIsNone(alice.submit_ban_until)
            self.assertEqual(alice.submit_banned, 0)
            self.assertEqual(alice.login_banned, 0)
            self.assertIsNone(bob_row.submit_ban_until)
            self.assertEqual(bob_row.submit_banned, 0)
            self.assertEqual(bob_row.login_banned, 0)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
