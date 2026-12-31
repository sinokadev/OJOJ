"""Tests for privacy policy, terms, versioned consent modal blocking, toggle, and signup consent."""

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
            # Logged-out users do not see the blocking modal
            self.assertNotIn("privacy-modal-backdrop", body)

            priv = web_routes.privacy_policy(_make_request(path="/privacy"), conn=conn)
            priv_body = priv.body.decode("utf-8")
            self.assertEqual(priv.status_code, 200)
            self.assertIn(config.PRIVACY_POLICY_VERSION, priv_body)
            self.assertIn("privacy_policy_version", priv_body)
            self.assertIn("만 14세 이상", priv_body)
            self.assertIn("운영자가 아직 연락처를 설정하지 않았습니다", priv_body)
            self.assertIn("운영자가 아직 운영자 정보를 설정하지 않았습니다", priv_body)

            terms = web_routes.terms_of_service(_make_request(path="/terms"), conn=conn)
            terms_body = terms.body.decode("utf-8")
            self.assertEqual(terms.status_code, 200)
            self.assertIn("submit_ban_until", terms_body)
            self.assertIn("만 14세 이상", terms_body)
            self.assertIn("만 14세 미만인 경우 원칙적으로 가입 및 이용이 제한", terms_body)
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

            self._write_config('[policy]\nprivacy_url = "javascript:alert(1)"\n')
            self.assertEqual(config.get_policy_config()["privacy_url"], "")
        finally:
            conn.close()

    def test_unconsented_user_sees_blocking_modal_and_post_is_blocked(self) -> None:
        uid, pw_hash = self._create_user("alice")
        session = self._session_for(uid, pw_hash)

        # GET passes through middleware so the page renders with the full-screen blocking modal
        get_mw_res = self._run_mw(_make_request(path="/problems", query_string="page=2", session=session))
        self.assertEqual(get_mw_res.status_code, 200)

        # State-changing POST on non-exempt path is blocked with 403
        post_mw_res = self._run_mw(_make_request(method="POST", path="/problems/1000/submit", session=session))
        self.assertEqual(post_mw_res.status_code, 403)

        # Exempt POST routes (/privacy/consent, /logout) remain allowed
        for exempt_path in ("/privacy/consent", "/logout"):
            exempt_res = self._run_mw(_make_request(method="POST", path=exempt_path, session=session))
            self.assertEqual(exempt_res.status_code, 200)

        conn = db.open_session()
        try:
            # Rendered page contains full-screen blocking modal and body lock class
            page_body = web_routes.problem_list(
                _make_request(path="/problems", query_string="page=2", session=session),
                page=2,
                conn=conn,
            ).body.decode("utf-8")
            self.assertIn('class="privacy-locked"', page_body)
            self.assertIn("privacy-modal-backdrop", page_body)
            self.assertIn('aria-modal="true"', page_body)
            self.assertIn('name="next" value="/problems?page=2"', page_body)

            # Standalone /privacy and /terms pages do NOT show the modal overlay
            priv_body = web_routes.privacy_policy(
                _make_request(path="/privacy", session=session), conn=conn
            ).body.decode("utf-8")
            self.assertIn("미동의", priv_body)
            self.assertNotIn("privacy-modal-backdrop", priv_body)

            terms_body = web_routes.terms_of_service(
                _make_request(path="/terms", session=session), conn=conn
            ).body.decode("utf-8")
            self.assertNotIn("privacy-modal-backdrop", terms_body)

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
                next="/problems?page=2",
                conn=conn,
            )
            self.assertEqual(ok.status_code, 303)
            self.assertEqual(ok.headers["location"], "/problems?page=2")

            u = conn.get(User, uid)
            assert u is not None
            self.assertEqual(u.privacy_policy_version, config.PRIVACY_POLICY_VERSION)
            self.assertIsNotNone(u.privacy_policy_agreed_at)

            # After consent, modal disappears and POST is allowed
            after_body = web_routes.problem_list(
                _make_request(path="/problems", session=session), conn=conn
            ).body.decode("utf-8")
            self.assertNotIn("privacy-modal-backdrop", after_body)
            self.assertNotIn('class="privacy-locked"', after_body)
        finally:
            conn.close()

        after_post = self._run_mw(_make_request(method="POST", path="/problems/1000/submit", session=session))
        self.assertEqual(after_post.status_code, 200)

    def test_toggle_off_disables_modal_and_blocking(self) -> None:
        uid, pw_hash = self._create_user("bob")
        session = self._session_for(uid, pw_hash)
        self._write_config("[privacy]\nrequire_consent = false\n")

        post_res = self._run_mw(_make_request(method="POST", path="/problems/1000/submit", session=session))
        self.assertEqual(post_res.status_code, 200)

        conn = db.open_session()
        try:
            body = web_routes.problem_list(
                _make_request(path="/problems", session=session), conn=conn
            ).body.decode("utf-8")
            self.assertNotIn("privacy-modal-backdrop", body)
        finally:
            conn.close()

    def test_env_override_toggles_consent(self) -> None:
        uid, pw_hash = self._create_user("carol")
        session = self._session_for(uid, pw_hash)
        self._write_config("[privacy]\nrequire_consent = true\n")
        with mock.patch.dict(os.environ, {"OJ_REQUIRE_PRIVACY_CONSENT": "false"}, clear=False):
            config._config_cache = ("", None, {})
            self.assertFalse(config.is_privacy_consent_required())
            res = self._run_mw(_make_request(method="POST", path="/problems/1000/submit", session=session))
            self.assertEqual(res.status_code, 200)

    def test_outdated_version_shows_modal_again(self) -> None:
        uid, pw_hash = self._create_user("dave", policy_version="2020-01-01")
        session = self._session_for(uid, pw_hash)

        post_res = self._run_mw(_make_request(method="POST", path="/problems/1000/submit", session=session))
        self.assertEqual(post_res.status_code, 403)

        conn = db.open_session()
        try:
            body = web_routes.problem_list(
                _make_request(path="/problems", session=session), conn=conn
            ).body.decode("utf-8")
            self.assertIn("privacy-modal-backdrop", body)
        finally:
            conn.close()

    def test_login_and_register_consent_flow(self) -> None:
        conn = db.open_session()
        try:
            reg_form = web_routes.register_form(_make_request(path="/register"), conn=conn)
            reg_html = reg_form.body.decode("utf-8")
            self.assertIn("만 14세 이상이며,", reg_html)
            self.assertIn('href="/terms"', reg_html)
            self.assertIn('href="/privacy"', reg_html)
            self.assertIn('name="agree_privacy" value="1" required', reg_html)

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
            self.assertIn("만 14세 이상 확인 및 이용약관·개인정보 처리방침에 동의해 주세요.", bad.body.decode("utf-8"))
            self.assertIsNone(conn.query(User).filter(User.username == "newuser").first())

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

            # Login with outdated version lands on target page (where modal overlay blocks access)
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
            self.assertEqual(login_res.headers["location"], "/problems")
        finally:
            conn.close()

    def test_umami_analytics_config_script_csp_and_privacy_notice(self) -> None:
        # Disabled by default
        conn = db.open_session()
        try:
            default_html = web_routes.problem_list(_make_request(path="/problems"), conn=conn).body.decode("utf-8")
            self.assertNotIn("data-website-id", default_html)

            # Enabled with valid URL and website_id
            self._write_config(
                """
[umami]
enabled = true
script_url = "https://umami.example.org/script.js"
website_id = "12345678-1234-1234-1234-1234567890ab"
"""
            )
            cfg = config.get_umami_config()
            self.assertTrue(cfg["enabled"])
            self.assertEqual(cfg["origin"], "https://umami.example.org")

            html = web_routes.problem_list(_make_request(path="/problems"), conn=conn).body.decode("utf-8")
            self.assertIn('src="https://umami.example.org/script.js"', html)
            self.assertIn('data-website-id="12345678-1234-1234-1234-1234567890ab"', html)

            mw_res = self._run_mw(_make_request(path="/problems"))
            csp = mw_res.headers["content-security-policy"]
            self.assertIn("https://umami.example.org", csp)

            priv_html = web_routes.privacy_policy(_make_request(path="/privacy"), conn=conn).body.decode("utf-8")
            self.assertIn("Umami", priv_html)
        finally:
            conn.close()
