"""Tests for Resend-compatible email verification, restrictions, password reset, setup redirect, and admin delete."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from fastapi import Request
from sqlalchemy import select

from oj import config, db, mailer, ratelimit, security
from oj.models import EmailToken, User
from oj.routes import admin as admin_routes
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
        "headers": [(b"host", b"oj.example.test")],
        "server": ("oj.example.test", 80),
        "client": ("127.0.0.1", 12345),
        "session": session if session is not None else {},
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


class _DummyResponse:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestEmailAndAccountFeatures(unittest.TestCase):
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
        ]
        for p in self._patches:
            p.start()
        db.reset_engine()
        ratelimit.reset()
        config._config_cache = ("", None, {})
        db.init_db()

    def tearDown(self) -> None:
        db.reset_engine()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _write_config(self, body: str) -> None:
        self.cfg_path.write_text(body, encoding="utf-8")
        config._config_cache = ("", None, {})

    def _create_user(
        self,
        username: str,
        password: str | None = "password123",
        *,
        email: str = "",
        email_verified: int = 0,
        is_admin: int = 0,
    ) -> tuple[int, str]:
        conn = db.open_session()
        try:
            with db.transaction(conn):
                pw_hash = security.hash_password(password) if password else ""
                u = User(
                    username=username,
                    password_hash=pw_hash,
                    email=email,
                    email_verified=email_verified,
                    is_admin=is_admin,
                    created_at=db.now(),
                )
                conn.add(u)
                conn.flush()
                return u.id, pw_hash
        finally:
            conn.close()

    def test_resend_email_payload_and_headers(self) -> None:
        self._write_config(
            """
[email]
enabled = true
api_base_url = "https://mail.example.com"
api_key = "re_test_key"
from_address = "OJOJ <noreply@example.com>"
"""
        )
        captured: dict = {}

        def fake_urlopen(req, timeout=10):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["auth"] = req.get_header("Authorization")
            captured["body"] = json.loads(req.data.decode("utf-8"))
            captured["timeout"] = timeout
            return _DummyResponse(200)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            mailer.send_resend_email(
                to="user@example.com",
                subject="Hello",
                text_body="plain text",
                html_body="<p>html</p>",
            )

        self.assertEqual(captured["url"], "https://mail.example.com/emails")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["auth"], "Bearer re_test_key")
        self.assertEqual(captured["body"]["from"], "OJOJ <noreply@example.com>")
        self.assertEqual(captured["body"]["to"], ["user@example.com"])
        self.assertEqual(captured["body"]["subject"], "Hello")

    def test_email_restrictions_allow_and_block_lists(self) -> None:
        self._write_config(
            """
[email]
allowed_domains = ["school.ac.kr", "*.sub.edu"]
allowed_addresses = ["vip@other.org"]
blocked_domains = ["spam.school.ac.kr"]
blocked_addresses = ["banned@school.ac.kr"]
"""
        )
        self.assertTrue(config.is_email_allowed("alice@school.ac.kr")[0])
        self.assertTrue(config.is_email_allowed("bob@cs.sub.edu")[0])
        self.assertTrue(config.is_email_allowed("vip@other.org")[0])
        self.assertFalse(config.is_email_allowed("alice@gmail.com")[0])
        self.assertFalse(config.is_email_allowed("x@spam.school.ac.kr")[0])
        self.assertFalse(config.is_email_allowed("banned@school.ac.kr")[0])
        self.assertFalse(config.is_email_allowed("not-an-email")[0])

    def test_signup_requires_verification_and_verify_token_flow(self) -> None:
        self._create_user("admin", "adminpw123", email="admin@school.ac.kr", email_verified=1, is_admin=1)
        self._write_config(
            """
[email]
enabled = true
api_base_url = "https://api.resend.com"
api_key = "re_test_key"
from_address = "OJOJ <noreply@school.ac.kr>"
public_base_url = "https://oj.school.ac.kr"
require_verification_on_signup = true
allowed_domains = ["school.ac.kr"]
"""
        )
        sent_bodies: list[dict] = []

        def fake_urlopen(req, timeout=10):
            sent_bodies.append(json.loads(req.data.decode("utf-8")))
            return _DummyResponse(200)

        conn = db.open_session()
        try:
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                # Missing email should be rejected
                req1 = _make_request(method="POST", path="/register")
                resp1 = web_routes.register(req1, username="bob1", email="", password="password123", password2="password123", conn=conn)
                self.assertEqual(resp1.status_code, 200)
                self.assertIsNone(conn.scalar(select(User).where(User.username == "bob1")))

                # Disallowed domain should be rejected
                req2 = _make_request(method="POST", path="/register")
                web_routes.register(req2, username="bob2", email="bob@gmail.com", password="password123", password2="password123", conn=conn)
                self.assertIsNone(conn.scalar(select(User).where(User.username == "bob2")))

                # Allowed domain creates user, sends token, redirects to /settings/setup
                req3 = _make_request(method="POST", path="/register")
                resp3 = web_routes.register(
                    req3,
                    username="bob",
                    email="bob@school.ac.kr",
                    password="password123",
                    password2="password123",
                    agree_privacy="1",
                    conn=conn,
                )
                self.assertEqual(resp3.status_code, 303)
                self.assertEqual(resp3.headers["location"], "/settings/setup")
                self.assertEqual(len(sent_bodies), 1)
                text_body = sent_bodies[0]["text"]
                # Extract token from URL inside email text
                token_url = [line.strip() for line in text_body.splitlines() if "verify-email?token=" in line][0]
                token = parse_qs(urlsplit(token_url).query)["token"][0]

                bob = conn.scalar(select(User).where(User.username == "bob"))
                assert bob is not None
                self.assertEqual(bob.email_verified, 0)

                # Verify email via token
                req_v = _make_request(method="GET", path="/verify-email", session=req3.session)
                resp_v = web_routes.verify_email(req_v, token=token, conn=conn)
                self.assertEqual(resp_v.status_code, 303)
                self.assertEqual(resp_v.headers["location"], "/")
                conn.refresh(bob)
                self.assertEqual(bob.email_verified, 1)

                # Reusing token fails
                req_v2 = _make_request(method="GET", path="/verify-email", session=req3.session)
                web_routes.verify_email(req_v2, token=token, conn=conn)
                flashes = req_v2.session.get("flash", [])
                self.assertTrue(any(cat == "error" for cat, _ in flashes))
        finally:
            conn.close()

    def test_password_reset_by_email_and_by_current_password(self) -> None:
        uid, old_hash = self._create_user("alice", "oldpassword123", email="alice@example.com", email_verified=1)
        self._write_config(
            """
[email]
enabled = true
api_base_url = "https://api.resend.com"
api_key = "re_test_key"
from_address = "OJOJ <noreply@example.com>"
"""
        )
        sent_bodies: list[dict] = []

        def fake_urlopen(req, timeout=10):
            sent_bodies.append(json.loads(req.data.decode("utf-8")))
            return _DummyResponse(200)

        conn = db.open_session()
        try:
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                req_fp = _make_request(method="POST", path="/forgot-password")
                resp_fp = web_routes.forgot_password_submit(req_fp, identifier="alice@example.com", conn=conn)
                self.assertEqual(resp_fp.status_code, 303)
                self.assertEqual(len(sent_bodies), 1)
                reset_url = [line.strip() for line in sent_bodies[0]["text"].splitlines() if "reset-password?token=" in line][0]
                token = parse_qs(urlsplit(reset_url).query)["token"][0]

                # Token exists in DB hashed (not plaintext)
                tok_row = conn.scalar(select(EmailToken).where(EmailToken.user_id == uid))
                assert tok_row is not None
                self.assertNotEqual(tok_row.token_hash, token)

                req_rp = _make_request(method="POST", path="/reset-password")
                resp_rp = web_routes.reset_password_submit(
                    req_rp, token=token, new_password="newpassword123", new_password2="newpassword123", conn=conn
                )
                self.assertEqual(resp_rp.status_code, 303)
                self.assertEqual(resp_rp.headers["location"], "/login")

                alice = conn.get(User, uid)
                assert alice is not None
                self.assertNotEqual(alice.password_hash, old_hash)
                self.assertTrue(security.verify_password("newpassword123", alice.password_hash))

                # Change password by entering current password
                sess: dict = {}
                req_login = _make_request(method="POST", path="/settings/password", session=sess)
                security.login_session(req_login, uid, alice.password_hash)

                # Wrong current password rejected
                web_routes.password_change_save(
                    req_login,
                    current_password="wrongpassword",
                    new_password="thirdpassword123",
                    new_password2="thirdpassword123",
                    next="/settings/profile",
                    conn=conn,
                )
                conn.refresh(alice)
                self.assertTrue(security.verify_password("newpassword123", alice.password_hash))

                # Correct current password succeeds
                web_routes.password_change_save(
                    req_login,
                    current_password="newpassword123",
                    new_password="thirdpassword123",
                    new_password2="thirdpassword123",
                    next="/settings/profile",
                    conn=conn,
                )
                conn.refresh(alice)
                self.assertTrue(security.verify_password("thirdpassword123", alice.password_hash))
        finally:
            conn.close()

    def test_account_setup_redirect_and_save(self) -> None:
        self._write_config(
            """
[email]
enabled = false
require_account_setup = true
"""
        )
        uid, pw_hash = self._create_user("legacy", "legacypw123", email="")
        conn = db.open_session()
        try:
            sess: dict = {}
            req = _make_request(method="POST", path="/login", session=sess)
            resp = web_routes.login(req, username="legacy", password="legacypw123", next="/", conn=conn)
            self.assertEqual(resp.status_code, 303)
            self.assertEqual(resp.headers["location"], "/settings/setup")

            u_info = security.current_user(req, conn)
            self.assertTrue(security.user_needs_account_setup(u_info))

            # User missing password also needs setup
            no_pw_info = {"email": "ok@example.com", "email_verified": 1, "has_password": False}
            self.assertTrue(security.user_needs_account_setup(no_pw_info))

            # Save email in setup page
            req_s = _make_request(method="POST", path="/settings/setup", session=sess)
            resp_s = web_routes.account_setup_save(req_s, email="legacy@example.com", conn=conn)
            self.assertEqual(resp_s.status_code, 303)
            self.assertEqual(resp_s.headers["location"], "/")
            u_info2 = security.current_user(req_s, conn)
            self.assertFalse(security.user_needs_account_setup(u_info2))

            # When option is off, missing email does not redirect
            self._write_config("[email]\nenabled = false\nrequire_account_setup = false\n")
            self.assertFalse(security.user_needs_account_setup({"email": "", "email_verified": 0, "has_password": False}))
        finally:
            conn.close()

    def test_admin_delete_user(self) -> None:
        admin_id, admin_hash = self._create_user("admin", "adminpw123", is_admin=1)
        bob_id, _ = self._create_user("bob", "bobpw123", is_admin=0)
        conn = db.open_session()
        try:
            sess: dict = {}
            req = _make_request(method="POST", path="/admin/users", session=sess)
            security.login_session(req, admin_id, admin_hash)

            # Cannot delete self
            admin_routes.delete_user(req, admin_id, conn=conn)
            self.assertIsNotNone(conn.get(User, admin_id))

            # Can delete regular user
            admin_routes.delete_user(req, bob_id, conn=conn)
            self.assertIsNone(conn.get(User, bob_id))
        finally:
            conn.close()

    def test_admin_actions_require_email_verification_when_enabled(self) -> None:
        self._write_config(
            """
[email]
enabled = true
api_base_url = "https://api.resend.com"
api_key = "re_test_key"
from_address = "OJOJ <noreply@example.com>"
"""
        )
        admin_id, admin_hash = self._create_user("admin", "adminpw123", email="admin@example.com", email_verified=1, is_admin=1)
        bob_id, _ = self._create_user("bob", "bobpw123", is_admin=0)
        sent_bodies: list[dict] = []

        def fake_urlopen(req, timeout=10):
            sent_bodies.append(json.loads(req.data.decode("utf-8")))
            return _DummyResponse(200)

        conn = db.open_session()
        try:
            sess: dict = {}
            req = _make_request(method="POST", path="/admin/users", session=sess)
            security.login_session(req, admin_id, admin_hash)

            # Without verification, delete and ban are blocked
            admin_routes.delete_user(req, bob_id, conn=conn)
            self.assertIsNotNone(conn.get(User, bob_id))
            admin_routes.toggle_user_submit_ban(req, bob_id, conn=conn)
            bob = conn.get(User, bob_id)
            assert bob is not None
            self.assertEqual(bob.submit_banned, 0)

            # Send 6-digit code and verify
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                admin_routes.send_admin_verify_code(req, next="/admin/users", conn=conn)
            self.assertEqual(len(sent_bodies), 1)
            subject = sent_bodies[0]["subject"]
            code = "".join(ch for ch in subject.split(":")[-1] if ch.isdigit())
            self.assertEqual(len(code), 6)

            # Wrong code rejected
            admin_routes.verify_admin_verify_code(req, code="000000" if code != "000000" else "111111", next="/admin/users", conn=conn)
            self.assertIsNone(req.session.get("admin_verified_until"))

            # Correct code unlocks admin actions
            admin_routes.verify_admin_verify_code(req, code=code, next="/admin/users", conn=conn)
            self.assertIsNotNone(req.session.get("admin_verified_until"))

            # Now ban & delete succeed
            admin_routes.toggle_user_submit_ban(req, bob_id, conn=conn)
            conn.refresh(bob)
            self.assertEqual(bob.submit_banned, 1)
            admin_routes.delete_user(req, bob_id, conn=conn)
            self.assertIsNone(conn.get(User, bob_id))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
