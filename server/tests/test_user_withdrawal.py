"""Tests for immediate user withdrawal (soft delete), anonymization, and copyright contact separation."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException, Request

from oj import config, db, ratelimit, security
from oj.models import BoardComment, BoardPost, EmailToken, Problem, ProblemCopyrightContact, Submission, User
from oj.routes import admin as admin_routes
from oj.routes import board as board_routes
from oj.routes import web as web_routes


def _make_request(
    *,
    method: str = "GET",
    path: str = "/",
    query_string: str = "",
    session: dict | None = None,
) -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_string.encode("ascii"),
        "headers": [(b"host", b"oj.example.test")],
        "server": ("oj.example.test", 80),
        "client": ("127.0.0.1", 12345),
        "session": session if session is not None else {},
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


class TestUserWithdrawal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.cfg_path = self.data_dir / "config.toml"
        self._patches = [
            mock.patch.object(config, "DATA_DIR", self.data_dir),
            mock.patch.object(config, "DB_PATH", self.data_dir / "oj.sqlite3"),
            mock.patch.object(config, "TESTCASE_DIR", self.data_dir / "testcases"),
            mock.patch.object(config, "ASSETS_DIR", self.data_dir / "assets"),
            mock.patch.object(config, "CONFIG_FILE", self.cfg_path),
            mock.patch.object(config, "SECRET_KEY_FILE", self.data_dir / "secret_key"),
            mock.patch.object(config, "RESTAPI_SECRET_FILE", self.data_dir / "restapi.secret"),
            mock.patch.dict(os.environ, {"OJ_HTTPS_ONLY": "false"}, clear=False),
        ]
        for p in self._patches:
            p.start()
        db.reset_engine()
        ratelimit.reset()
        config._config_cache = ("", None, {})
        db.init_db()
        self.cfg_path.write_text("[privacy]\nrequire_consent = false\n", encoding="utf-8")

    def tearDown(self) -> None:
        db.reset_engine()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _create_user(
        self,
        username: str,
        email: str,
        password: str = "password123",
        *,
        is_admin: int = 0,
        bio: str = "hello",
    ) -> tuple[int, str]:
        conn = db.open_session()
        try:
            with db.transaction(conn):
                pw_hash = security.hash_password(password)
                u = User(
                    username=username,
                    password_hash=pw_hash,
                    email=email,
                    email_verified=1,
                    email_verified_at=db.now(),
                    bio=bio,
                    is_admin=is_admin,
                    privacy_policy_version=config.PRIVACY_POLICY_VERSION,
                    privacy_policy_agreed_at=db.now(),
                    created_at=db.now(),
                )
                conn.add(u)
                conn.flush()
                return u.id, pw_hash
        finally:
            conn.close()

    def _create_problem(self, pid: int, title: str, author: str = "") -> int:
        conn = db.open_session()
        try:
            with db.transaction(conn):
                ts = db.now()
                conn.add(
                    Problem(
                        id=pid,
                        title=title,
                        author=author,
                        is_public=1,
                        created_at=ts,
                        updated_at=ts,
                    )
                )
            return pid
        finally:
            conn.close()

    def _session_for(self, uid: int, pw_hash: str) -> dict:
        return {"uid": uid, "pw_sig": security.password_fingerprint(pw_hash)}

    def test_regular_user_withdrawal_purges_pii_and_anonymizes_views(self) -> None:
        uid, pw_hash = self._create_user("alice", "alice@example.com")
        pid = self._create_problem(2000, "Sample Problem")
        conn = db.open_session()
        try:
            with db.transaction(conn):
                ts = db.now()
                sub = Submission(
                    problem_id=pid,
                    user_id=uid,
                    language="python3",
                    source="print(1)",
                    code_length=8,
                    result="AC",
                    submitted_at=ts,
                    judged_at=ts,
                )
                conn.add(sub)
                conn.flush()
                sub_id = sub.id

                post = BoardPost(
                    board="FREE",
                    user_id=uid,
                    title="Alice post",
                    content="hello board",
                    created_at=ts,
                    updated_at=ts,
                )
                conn.add(post)
                conn.flush()
                post_id = post.id

                conn.add(
                    BoardComment(
                        post_id=post_id,
                        user_id=uid,
                        content="alice comment",
                        created_at=ts,
                        updated_at=ts,
                    )
                )
                conn.add(
                    EmailToken(
                        user_id=uid,
                        email="alice@example.com",
                        purpose="verify_email",
                        token_hash="tokhash123",
                        expires_at=ts,
                        created_at=ts,
                    )
                )

            sess = self._session_for(uid, pw_hash)

            # Settings page shows withdrawal button & modal WITHOUT copyright separation notice
            settings_html = web_routes.profile_settings_form(
                _make_request(path="/settings/profile", session=sess), conn=conn
            ).body.decode("utf-8")
            self.assertIn("회원 탈퇴", settings_html)
            self.assertIn("출제한 문제 및 제출 소스코드", settings_html)
            self.assertNotIn("저작권 관련 연락을 위해 이메일 주소는 별도 분리 보관됩니다", settings_html)

            # Withdraw immediately
            stale_session = dict(sess)
            res = web_routes.withdraw_account(
                _make_request(method="POST", path="/settings/withdraw", session=sess), conn=conn
            )
            self.assertEqual(res.status_code, 303)
            self.assertEqual(res.headers["location"], "/")
            self.assertNotIn("uid", sess)

            # User row is preserved (FK integrity), PII is wiped
            u = conn.get(User, uid)
            assert u is not None
            self.assertEqual(u.is_deleted, 1)
            self.assertIsNotNone(u.deleted_at)
            self.assertEqual(u.email, "")
            self.assertEqual(u.password_hash, "")
            self.assertEqual(u.bio, "")
            self.assertEqual(u.email_verified, 0)
            self.assertIsNone(u.email_verified_at)
            self.assertEqual(u.privacy_policy_version, "")
            self.assertEqual(u.login_banned, 1)
            self.assertNotEqual(u.username, "alice")

            # No copyright contact row created for non-author
            self.assertEqual(conn.query(ProblemCopyrightContact).count(), 0)
            # Email tokens deleted
            self.assertEqual(conn.query(EmailToken).filter(EmailToken.user_id == uid).count(), 0)

            # Submissions & board posts preserved via FK
            self.assertIsNotNone(conn.get(Submission, sub_id))
            self.assertIsNotNone(conn.get(BoardPost, post_id))

            # Old session is immediately invalidated
            self.assertIsNone(
                security.current_user(_make_request(path="/problems", session=stale_session), conn)
            )

            # Cannot log in again
            login_res = web_routes.login(
                _make_request(method="POST", path="/login"),
                username="alice",
                password="password123",
                next="/",
                conn=conn,
            )
            self.assertIn("아이디 또는 비밀번호가 올바르지 않습니다.", login_res.body.decode("utf-8"))

            # Submissions list & detail display '탈퇴된 사용자' without link
            subs_html = web_routes.submission_list(
                _make_request(path="/submissions"), conn=conn
            ).body.decode("utf-8")
            self.assertIn("탈퇴된 사용자", subs_html)
            self.assertNotIn(u.username, subs_html)

            sub_html = web_routes.submission_detail(
                _make_request(path=f"/submissions/{sub_id}"), submission_id=sub_id, conn=conn
            ).body.decode("utf-8")
            self.assertIn("탈퇴된 사용자", sub_html)
            self.assertNotIn(u.username, sub_html)

            # Board list & post & comment display '탈퇴된 사용자'
            bl_html = board_routes.board_list(_make_request(path="/board"), db=conn).body.decode("utf-8")
            self.assertIn("탈퇴된 사용자", bl_html)
            self.assertNotIn(u.username, bl_html)

            bp_html = board_routes.board_detail(
                _make_request(path=f"/board/{post_id}"), post_id=post_id, db=conn
            ).body.decode("utf-8")
            self.assertIn("탈퇴된 사용자", bp_html)
            self.assertNotIn(u.username, bp_html)

            # Withdrawn user profile page is blocked
            with self.assertRaises(HTTPException) as ctx:
                web_routes.user_profile(_make_request(path=f"/users/{u.username}"), username=u.username, conn=conn)
            self.assertEqual(ctx.exception.status_code, 404)
            self.assertIn("탈퇴한 사용자입니다", str(ctx.exception.detail))
        finally:
            conn.close()

    def test_author_withdrawal_separates_email_and_purges_on_problem_delete(self) -> None:
        admin_id, admin_hash = self._create_user("admin", "admin@example.com", is_admin=1)
        author_id, author_hash = self._create_user("writer", "writer@example.com")
        pid = self._create_problem(2001, "Writer Problem", author="writer")
        conn = db.open_session()
        try:
            author_sess = self._session_for(author_id, author_hash)
            # Settings modal DOES show copyright email separation notice for authors
            settings_html = web_routes.profile_settings_form(
                _make_request(path="/settings/profile", session=author_sess), conn=conn
            ).body.decode("utf-8")
            self.assertIn("저작권 관련 연락을 위해 이메일 주소는 별도 분리 보관됩니다", settings_html)

            # Withdraw author
            res = web_routes.withdraw_account(
                _make_request(method="POST", path="/settings/withdraw", session=author_sess), conn=conn
            )
            self.assertEqual(res.status_code, 303)

            # Original email wiped from users, copied to problem_copyright_contacts
            u = conn.get(User, author_id)
            assert u is not None
            self.assertEqual(u.email, "")
            self.assertEqual(u.is_deleted, 1)

            contact = conn.query(ProblemCopyrightContact).filter(ProblemCopyrightContact.user_id == author_id).one()
            self.assertEqual(contact.email, "writer@example.com")
            self.assertIsNone(contact.deleted_at)

            # Problem page shows '탈퇴된 사용자' with no profile link
            prob_html = web_routes.problem_detail(
                _make_request(path=f"/problems/{pid}"), problem_id=pid, conn=conn
            ).body.decode("utf-8")
            self.assertIn("탈퇴된 사용자", prob_html)
            self.assertNotIn(f"/users/{u.username}", prob_html)

            # Regular user cannot access admin copyright contacts view
            viewer_id, viewer_hash = self._create_user("viewer", "viewer@example.com")
            viewer_sess = self._session_for(viewer_id, viewer_hash)
            with self.assertRaises(security.AdminRequired):
                admin_routes.copyright_contacts(
                    _make_request(path="/admin/copyright-contacts", session=viewer_sess), conn=conn
                )

            # Admin can view separated email
            admin_sess = self._session_for(admin_id, admin_hash)
            admin_html = admin_routes.copyright_contacts(
                _make_request(path="/admin/copyright-contacts", session=admin_sess), conn=conn
            ).body.decode("utf-8")
            self.assertIn("writer@example.com", admin_html)

            # Deleting the author's last problem immediately purges the copyright email
            del_res = admin_routes.delete_problem(
                _make_request(method="POST", path=f"/admin/problems/{pid}/delete", session=admin_sess),
                problem_id=pid,
                confirm=str(pid),
                conn=conn,
            )
            self.assertEqual(del_res.status_code, 303)
            conn.refresh(contact)
            self.assertEqual(contact.email, "")
            self.assertIsNotNone(contact.deleted_at)
        finally:
            conn.close()

    def test_privacy_and_terms_updated(self) -> None:
        conn = db.open_session()
        try:
            priv_html = web_routes.privacy_policy(_make_request(path="/privacy"), conn=conn).body.decode("utf-8")
            self.assertIn("problem_copyright_contacts", priv_html)
            self.assertIn("is_deleted", priv_html)
            self.assertIn("탈퇴된 사용자", priv_html)
            self.assertIn(config.PRIVACY_POLICY_VERSION, priv_html)

            terms_html = web_routes.terms_of_service(_make_request(path="/terms"), conn=conn).body.decode("utf-8")
            self.assertIn("회원 탈퇴 및 데이터 처리", terms_html)
            self.assertIn("탈퇴된 사용자", terms_html)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
