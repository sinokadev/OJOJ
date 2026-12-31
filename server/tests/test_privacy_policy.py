"""Tests for privacy policy page, versioned consent enforcement, toggle, and signup consent."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import Request
from fastapi.responses import JSONResponse

from oj import config, db, ratelimit, security
from oj.main import create_app
from oj.models import User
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


class TestPrivacyPolicy(unittest.TestCase):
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
        self._write_config("[privacy]\nrequire_consent = true\n")
        self.app = create_app()
        # Extract the HTTP security middleware function directly for testing
        self._middleware = None
        for mw in self.app.user_middleware:
            if mw.kwargs.get("dispatch") is not None:
                self._middleware = mw.kwargs["dispatch"]
                break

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
        password: str = "password123",
        *,
        policy_version: str = "",
    ) -> tuple[int, str]:
        conn = db.open_session()
        try:
            with db.transaction(conn):
                pw_hash = security.hash_password(password)
                u = User(
                    username=username,
                    password_hash=pw_hash,
                    email=f"{username}@example.com",
                    privacy_policy_version=policy_version,
                    privacy_policy_agreed_at=db.now() if policy_version else None,
                    created_at=db.now(),
                )
                conn.add(u)
                conn.flush()
                return u.id, pw_hash
        finally:
            conn.close()

    def _session_for(self, uid: int, pw_hash: str) -> dict:
        return {"uid": uid, "pw_sig": security.password_fingerprint(pw_hash)}

    def _run_mw(self, req: Request):
        assert self._middleware is not None

        async def call_next(_request: Request):
            return JSONResponse({"ok": True}, status_code=200)

        return asyncio.run(self._middleware(req, call_next))

    def test_privacy_page_and_footer_link(self) -> None:
        conn = db.open_session()
        try:
            req = _make_request(path="/problems")
            res = web_routes.problem_list(req, conn=conn)
            body = res.body.decode("utf-8")
            self.assertEqual(res.status_code, 200)
            self.assertIn('href="/privacy"', body)
            self.assertIn("개인정보 처리방침", body)
            self.assertIn('href="/terms"', body)
            self.assertIn("이용약관", body)

            priv = web_routes.privacy_policy(_make_request(path="/privacy"), conn=conn)
            priv_body = priv.body.decode("utf-8")
            self.assertEqual(priv.status_code, 200)
            self.assertIn(config.PRIVACY_POLICY_VERSION, priv_body)
            self.assertIn("privacy_policy_version", priv_body)
            self.assertIn("운영자가 아직 연락처를 설정하지 않았습니다", priv_body)
            self.assertIn("운영자가 아직 운영자 정보를 설정하지 않았습니다", priv_body)

            terms = web_routes.terms_of_service(_make_request(path="/terms"), conn=conn)
            terms_body = terms.body.decode("utf-8")
            self.assertEqual(terms.status_code, 200)
            self.assertIn("submit_ban_until", terms_body)
            self.assertIn("운영자가 아직 연락처를 설정하지 않았습니다", terms_body)
        finally:
            conn.close()

    def test_policy_config_values_and_custom_urls(self) -> None:
        self._write_config(
            """
[policy]
operator_name = "Test Club"
contact_email = "privacy@test.example"
data_retention_period = "회원 탈퇴 시까지 (접속 로그 3개월)"
jurisdiction = "대한민국"
updated_at = "2027-02-01"
use_cloudflare = true
use_oauth = true
use_analytics = true
third_party_notice = "테스트 외부 로깅 서비스"
"""
        )
        conn = db.open_session()
        try:
            priv_body = web_routes.privacy_policy(_make_request(path="/privacy"), conn=conn).body.decode("utf-8")
            self.assertIn("Test Club", priv_body)
            self.assertIn("mailto:privacy@test.example", priv_body)
            self.assertIn("회원 탈퇴 시까지 (접속 로그 3개월)", priv_body)
            self.assertIn("대한민국", priv_body)
            self.assertIn("2027-02-01", priv_body)
            self.assertIn("Cloudflare", priv_body)
            self.assertIn("OAuth 로그인 연동", priv_body)
            self.assertIn("웹 분석 도구", priv_body)
            self.assertIn("테스트 외부 로깅 서비스", priv_body)

            terms_body = web_routes.terms_of_service(_make_request(path="/terms"), conn=conn).body.decode("utf-8")
            self.assertIn("Test Club", terms_body)
            self.assertIn("mailto:privacy@test.example", terms_body)
            self.assertIn("대한민국", terms_body)
            self.assertIn("2027-02-01", terms_body)

            # Custom URLs redirect and replace footer links
            self._write_config(
                """
[policy]
privacy_url = "https://example.org/privacy"
terms_url = "https://example.org/terms"
"""
            )
            p_redir = web_routes.privacy_policy(_make_request(path="/privacy"), conn=conn)
            self.assertEqual(p_redir.status_code, 302)
            self.assertEqual(p_redir.headers["location"], "https://example.org/privacy")

            t_redir = web_routes.terms_of_service(_make_request(path="/terms"), conn=conn)
            self.assertEqual(t_redir.status_code, 302)
            self.assertEqual(t_redir.headers["location"], "https://example.org/terms")

            list_body = web_routes.problem_list(_make_request(path="/problems"), conn=conn).body.decode("utf-8")
            self.assertIn('href="https://example.org/privacy"', list_body)
            self.assertIn('href="https://example.org/terms"', list_body)

            # Unsafe URL scheme is ignored
            self._write_config('[policy]\nprivacy_url = "javascript:alert(1)"\n')
            self.assertEqual(config.get_policy_config()["privacy_url"], "")
        finally:
            conn.close()

    def test_unconsented_user_redirected_and_can_consent(self) -> None:
        uid, pw_hash = self._create_user("alice")
        session = self._session_for(uid, pw_hash)

        # Middleware redirects authenticated user without consent
        res = self._run_mw(_make_request(path="/problems", query_string="page=2", session=session))
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["location"], "/privacy/consent?next=%2Fproblems%3Fpage%3D2")

        # Exempt routes are not redirected
        for exempt_path in ("/privacy", "/privacy/consent", "/terms", "/logout"):
            exempt_res = self._run_mw(_make_request(path=exempt_path, session=session))
            self.assertEqual(exempt_res.status_code, 200)

        conn = db.open_session()
        try:
            # Privacy policy shows 미동의 badge
            priv = web_routes.privacy_policy(_make_request(path="/privacy", session=session), conn=conn)
            self.assertIn("미동의", priv.body.decode("utf-8"))

            # Consent page renders
            consent_page = web_routes.privacy_consent_form(
                _make_request(path="/privacy/consent", session=session), next="/problems", conn=conn
            )
            self.assertEqual(consent_page.status_code, 200)

            # Submitting without checking agree fails with 400
            bad = web_routes.privacy_consent_submit(
                _make_request(method="POST", path="/privacy/consent", session=session),
                agree="",
                next="/problems",
                conn=conn,
            )
            self.assertEqual(bad.status_code, 400)

            # Submitting with agree=1 saves version and timestamp
            ok = web_routes.privacy_consent_submit(
                _make_request(method="POST", path="/privacy/consent", session=session),
                agree="1",
                next="/problems",
                conn=conn,
            )
            self.assertEqual(ok.status_code, 303)
            self.assertEqual(ok.headers["location"], "/problems")

            u = conn.get(User, uid)
            assert u is not None
            self.assertEqual(u.privacy_policy_version, config.PRIVACY_POLICY_VERSION)
            self.assertIsNotNone(u.privacy_policy_agreed_at)
        finally:
            conn.close()

        # After consent, middleware allows access
        after = self._run_mw(_make_request(path="/problems", session=session))
        self.assertEqual(after.status_code, 200)

    def test_toggle_off_disables_consent_redirect(self) -> None:
        uid, pw_hash = self._create_user("bob")
        session = self._session_for(uid, pw_hash)
        self._write_config("[privacy]\nrequire_consent = false\n")

        res = self._run_mw(_make_request(path="/problems", session=session))
        self.assertEqual(res.status_code, 200)

    def test_env_override_toggles_consent(self) -> None:
        uid, pw_hash = self._create_user("carol")
        session = self._session_for(uid, pw_hash)
        self._write_config("[privacy]\nrequire_consent = true\n")
        with mock.patch.dict(os.environ, {"OJ_REQUIRE_PRIVACY_CONSENT": "false"}, clear=False):
            config._config_cache = ("", None, {})
            self.assertFalse(config.is_privacy_consent_required())
            res = self._run_mw(_make_request(path="/problems", session=session))
            self.assertEqual(res.status_code, 200)

    def test_outdated_version_triggers_reconsent(self) -> None:
        uid, pw_hash = self._create_user("dave", policy_version="2020-01-01")
        session = self._session_for(uid, pw_hash)

        res = self._run_mw(_make_request(path="/submissions", session=session))
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["location"], "/privacy/consent?next=%2Fsubmissions")

    def test_login_and_register_consent_flow(self) -> None:
        conn = db.open_session()
        try:
            # Register without agreeing fails when enabled
            bad_req = _make_request(method="POST", path="/register")
            bad = web_routes.register(
                bad_req,
                username="newuser",
                email="",
                password="password123",
                password2="password123",
                agree_privacy="",
                conn=conn,
            )
            self.assertEqual(bad.status_code, 200)
            self.assertIsNone(conn.query(User).filter(User.username == "newuser").first())

            # Register with agreeing succeeds and stores consent version/timestamp
            ok_req = _make_request(method="POST", path="/register")
            ok = web_routes.register(
                ok_req,
                username="newuser",
                email="",
                password="password123",
                password2="password123",
                agree_privacy="1",
                conn=conn,
            )
            self.assertEqual(ok.status_code, 303)
            u = conn.query(User).filter(User.username == "newuser").one()
            self.assertEqual(u.privacy_policy_version, config.PRIVACY_POLICY_VERSION)
            self.assertIsNotNone(u.privacy_policy_agreed_at)

            # Login with outdated version redirects to /privacy/consent
            self._create_user("olduser", policy_version="2020-01-01")
            login_req = _make_request(method="POST", path="/login")
            login_res = web_routes.login(
                login_req,
                username="olduser",
                password="password123",
                next="/problems",
                conn=conn,
            )
            self.assertEqual(login_res.status_code, 303)
            self.assertEqual(login_res.headers["location"], "/privacy/consent?next=%2Fproblems")
        finally:
            conn.close()
