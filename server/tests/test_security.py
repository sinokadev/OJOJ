"""Security regression tests covering XSS/CSP, rate limiting, CSRF, auth, ZIP bombs, and API hardening."""

from __future__ import annotations

import asyncio
import io
import os
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from fastapi import HTTPException, Request

from oj import config, db, main as oj_main, markdown_render, problem_package, ratelimit, security
from oj.routes import judgehost_api as jh_routes
from oj.routes import web as web_routes


def _make_request(
    *,
    method: str = "GET",
    path: str = "/",
    headers: list[tuple[bytes, bytes]] | None = None,
    client: tuple[str, int] = ("127.0.0.1", 12345),
    session: dict | None = None,
    query_string: bytes = b"",
    receive=None,
) -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_string,
        "headers": headers or [],
        "client": client,
        "session": session if session is not None else {},
    }
    return Request(scope, receive) if receive is not None else Request(scope)


class RateLimitSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        ratelimit.reset()

    def tearDown(self) -> None:
        ratelimit.reset()

    def test_cf_header_ignored_by_default(self) -> None:
        req = _make_request(
            client=("127.0.0.1", 1000),
            headers=[
                (b"cf-connecting-ip", b"1.2.3.4"),
                (b"x-forwarded-for", b"9.9.9.9, 203.0.113.5"),
            ],
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OJ_TRUST_CF_HEADER", None)
            # Must ignore spoofed CF header and leftmost XFF, returning rightmost non-trusted IP
            self.assertEqual(ratelimit.client_ip(req), "203.0.113.5")

    def test_cf_header_used_only_when_explicitly_enabled(self) -> None:
        req = _make_request(
            client=("127.0.0.1", 1000),
            headers=[(b"cf-connecting-ip", b"198.51.100.42")],
        )
        with mock.patch.dict(os.environ, {"OJ_TRUST_CF_HEADER": "true"}):
            self.assertEqual(ratelimit.client_ip(req), "198.51.100.42")

    def test_untrusted_peer_headers_ignored(self) -> None:
        req = _make_request(
            client=("198.51.100.7", 1000),
            headers=[
                (b"x-forwarded-for", b"203.0.113.1"),
                (b"cf-connecting-ip", b"203.0.113.2"),
            ],
        )
        self.assertEqual(ratelimit.client_ip(req), "198.51.100.7")

    def test_bucket_count_strictly_bounded_by_lru(self) -> None:
        with mock.patch.object(ratelimit, "_MAX_BUCKETS", 50):
            for i in range(200):
                ratelimit.check_rate_limit("test", f"ip-{i}", limit=10, window_seconds=3600)
            self.assertLessEqual(len(ratelimit._hits), 50)


class CsrfAndSessionSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self._orig_data = (config.DATA_DIR, config.DB_PATH, config.SECRET_KEY_FILE)
        config.DATA_DIR = self.tmp
        config.DB_PATH = self.tmp / "sec.sqlite3"
        config.SECRET_KEY_FILE = self.tmp / "secret_key"
        self.conn = sqlite3.connect(config.DB_PATH, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(db.SCHEMA)

    def tearDown(self) -> None:
        self.conn.close()
        config.DATA_DIR, config.DB_PATH, config.SECRET_KEY_FILE = self._orig_data
        self._tmpdir.cleanup()

    def test_verify_csrf_rejects_missing_session_token_before_reading_body(self) -> None:
        body_read = False

        async def fail_if_read():
            nonlocal body_read
            body_read = True
            return {"type": "http.request", "body": b"csrf_token=abc", "more_body": False}

        req = _make_request(
            method="POST",
            path="/login",
            headers=[(b"content-type", b"application/x-www-form-urlencoded")],
            session={},
            receive=fail_if_read,
        )
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(security.verify_csrf(req))
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertFalse(body_read)

    def test_verify_csrf_rejects_null_origin(self) -> None:
        req = _make_request(
            method="POST",
            path="/login",
            headers=[(b"origin", b"null"), (b"x-csrf-token", b"valid-token-value")],
            session={"csrf_token": "valid-token-value"},
        )
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(security.verify_csrf(req))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_session_invalidated_on_password_change(self) -> None:
        h1 = security.hash_password("OldPassword123!")
        cur = self.conn.execute(
            "INSERT INTO users (username, password_hash, is_admin, created_at) VALUES (?, ?, 0, ?)",
            ("alice", h1, db.now()),
        )
        uid = cur.lastrowid
        session: dict = {}
        req = _make_request(session=session)
        security.login_session(req, uid, h1)

        user = security.current_user(req, self.conn)
        self.assertIsNotNone(user)
        self.assertEqual(user["username"], "alice")
        self.assertNotIn("password_hash", user)

        # Rotate password in DB -> old session cookie must become invalid immediately
        h2 = security.hash_password("NewPassword456!")
        self.conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (h2, uid))
        self.assertIsNone(security.current_user(req, self.conn))
        self.assertNotIn("uid", session)


class MarkdownAndPackageSecurityTests(unittest.TestCase):
    def test_void_drop_tags_do_not_truncate_document(self) -> None:
        html = markdown_render.render_markdown('before <input type="text"> <meta name="x"> <link href="a"> after')
        self.assertIn("before", html)
        self.assertIn("after", html)
        self.assertNotIn("<input", html)
        self.assertNotIn("<meta", html)
        self.assertNotIn("<link", html)

    def test_protocol_relative_urls_blocked(self) -> None:
        html = markdown_render.render_markdown('<a href="//evil.example/phish">link</a><img src="//evil.example/t.png">')
        self.assertNotIn("evil.example", html)

    def test_literal_math_placeholder_does_not_crash(self) -> None:
        html = markdown_render.render_markdown("Literal OJMATHPH999X and $a+b$")
        self.assertIn("OJMATHPH999X", html)
        self.assertIn("$a+b$", html)

    def test_validator_shell_metachar_filename_rejected(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("problem.yaml", "name: Test\nvalidation: custom\n")
            zf.writestr("data/sample/1.in", "1\n")
            zf.writestr("data/sample/1.ans", "1\n")
            zf.writestr("output_validators/check$(id).cpp", "int main(){return 42;}\n")
            zf.writestr("output_validators/helper.h", "// h\n")
        with self.assertRaises(problem_package.PackageImportError) as ctx:
            problem_package.parse_package_zip(buf.getvalue())
        self.assertEqual(ctx.exception.stage, "스페셜 저지 파싱")

    def test_zip_bomb_caught_even_when_header_file_size_is_forged(self) -> None:
        # 1) Streaming bound catches actual decompressed bytes even if ZipInfo.file_size lies
        fake_info = zipfile.ZipInfo("bomb.in")
        fake_info.file_size = 10

        class _FakeZip:
            def open(self, info, mode="r"):
                return io.BytesIO(b"A" * 200_000)

        with self.assertRaises(ValueError) as ctx:
            problem_package.read_zip_member_bounded(_FakeZip(), fake_info, max_file_bytes=1024)
        self.assertEqual(str(ctx.exception), "file_limit")

        # 2) Corrupted/forged CRC or oversized member raises clean PackageImportError (not 500)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("problem.yaml", "name: Bomb\n")
            zf.writestr("data/sample/1.in", b"A" * 50_000)
            zf.writestr("data/sample/1.ans", b"1\n")
        with mock.patch.object(config, "MAX_TESTCASE_FILE_BYTES", 1024):
            with self.assertRaises(problem_package.PackageImportError) as ctx2:
                problem_package.parse_package_zip(buf.getvalue())
            self.assertEqual(ctx2.exception.stage, "패키지 검증")

    def test_fake_pdf_in_package_rejected(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("problem.yaml", "name: Fake PDF\n")
            zf.writestr("statement/problem.en.pdf", b"<html>not a pdf</html>")
            zf.writestr("data/sample/1.in", "1\n")
            zf.writestr("data/sample/1.ans", "1\n")
        pkg = problem_package.parse_package_zip(buf.getvalue())
        self.assertEqual(pkg.statement_pdf, "")
        self.assertFalse(pkg.prefer_pdf)


class InternalApiAndPrivacyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self._orig_data = (config.DATA_DIR, config.DB_PATH, config.SECRET_KEY_FILE)
        config.DATA_DIR = self.tmp
        config.DB_PATH = self.tmp / "priv.sqlite3"
        config.SECRET_KEY_FILE = self.tmp / "secret_key"
        self.conn = sqlite3.connect(config.DB_PATH, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(db.SCHEMA)

    def tearDown(self) -> None:
        self.conn.close()
        config.DATA_DIR, config.DB_PATH, config.SECRET_KEY_FILE = self._orig_data
        self._tmpdir.cleanup()

    def test_internal_client_blocks_forwarded_and_x_real_ip(self) -> None:
        for hdr in (b"x-real-ip", b"forwarded", b"true-client-ip", b"x-forwarded-for", b"cf-connecting-ip"):
            req = _make_request(client=("127.0.0.1", 9999), headers=[(hdr, b"203.0.113.10")])
            self.assertFalse(oj_main._is_internal_client(req))
        direct = _make_request(client=("127.0.0.1", 9999))
        self.assertTrue(oj_main._is_internal_client(direct))

    def test_api_problem_import_disabled_without_admin_token(self) -> None:
        req = _make_request(method="POST", path="/api/v4/contests/1/problems")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OJ_ADMIN_API_TOKEN", None)
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(jh_routes.import_contest_problem("1", req, self.conn))
            self.assertEqual(ctx.exception.status_code, 403)

    def test_private_problem_stats_hidden_from_non_admin_profile(self) -> None:
        ts = db.now()
        self.conn.execute(
            "INSERT INTO users (id, username, password_hash, is_admin, email, created_at) VALUES (1, 'admin', 'h', 1, 'a@example.com', ?)",
            (ts,),
        )
        self.conn.execute(
            "INSERT INTO problems (id, title, is_public, created_at, updated_at) VALUES (1000, 'Public', 1, ?, ?)",
            (ts, ts),
        )
        self.conn.execute(
            "INSERT INTO problems (id, title, is_public, created_at, updated_at) VALUES (1001, 'Secret', 0, ?, ?)",
            (ts, ts),
        )
        self.conn.execute(
            "INSERT INTO submissions (problem_id, user_id, language, source, code_length, result, submitted_at)"
            " VALUES (1001, 1, 'python3', 'print(1)', 8, 'AC', ?)",
            (ts,),
        )
        anon_req = _make_request(path="/users/admin", session={})
        resp = web_routes.user_profile(anon_req, "admin", conn=self.conn)
        body = resp.body.decode("utf-8")
        # Non-admin must NOT see the secret problem's submission count or Python 3 usage
        self.assertNotIn("Python 3", body)
        self.assertIn("아직 제출 기록이 없습니다", body)
        # Gravatar must use SHA-256 (64 hex chars), not MD5 (32 hex chars)
        self.assertIn("https://www.gravatar.com/avatar/", body)
        import hashlib
        sha256_email = hashlib.sha256(b"a@example.com").hexdigest()
        self.assertIn(sha256_email, body)

    def test_csp_and_pdfjs_eval_disabled(self) -> None:
        self.assertNotIn("unsafe-eval", oj_main._DEFAULT_CSP)
        self.assertIn("script-src 'self' https://cdn.jsdelivr.net blob:", oj_main._DEFAULT_CSP)
        app_js = (Path(__file__).resolve().parent.parent / "oj" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("isEvalSupported: false", app_js)
        self.assertIn("pdfjs-dist@6.5.438", app_js)
        self.assertNotIn("3.11.174", app_js)
        problem_tpl = (Path(__file__).resolve().parent.parent / "oj" / "templates" / "problem.html").read_text(encoding="utf-8")
        self.assertIn("pdfjs-dist@6.5.438/build/pdf.min.mjs", problem_tpl)
        self.assertIn("pdfjs-dist@6.5.438/build/pdf.worker.min.mjs", problem_tpl)

    def test_problem_preparing_blocks_submit_and_updates_ui(self) -> None:
        ts = db.now()
        pw_hash = security.hash_password("TestPass123!")
        cur = self.conn.execute(
            "INSERT INTO users (username, password_hash, is_admin, created_at) VALUES ('tester', ?, 1, ?)",
            (pw_hash, ts),
        )
        uid = cur.lastrowid
        self.conn.execute(
            "INSERT INTO problems (id, title, is_public, is_preparing, created_at, updated_at)"
            " VALUES (1050, 'Prep Problem', 1, 1, ?, ?)",
            (ts, ts),
        )
        session: dict = {}
        req = _make_request(path="/problems/1050", session=session)
        security.login_session(req, uid, pw_hash)

        # Problem page shows '채점 준비중' and hides submit link
        detail_html = web_routes.problem_detail(req, 1050, conn=self.conn).body.decode("utf-8")
        self.assertIn("채점 준비중", detail_html)
        self.assertNotIn('href="/problems/1050/submit"', detail_html)

        # Problem list also shows '채점 준비중' badge
        list_html = web_routes.problem_list(req, conn=self.conn).body.decode("utf-8")
        self.assertIn("채점 준비중", list_html)

        # Direct GET and POST to /submit are both blocked with 403
        with self.assertRaises(HTTPException) as ctx_get:
            web_routes.submit_form(req, 1050, conn=self.conn)
        self.assertEqual(ctx_get.exception.status_code, 403)

        with self.assertRaises(HTTPException) as ctx_post:
            web_routes.submit(req, 1050, language="python3", source="print(1)", conn=self.conn)
        self.assertEqual(ctx_post.exception.status_code, 403)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM submissions WHERE problem_id = 1050").fetchone()[0], 0)

        # Once is_preparing is turned off, submission works normally
        self.conn.execute("UPDATE problems SET is_preparing = 0 WHERE id = 1050")
        resp = web_routes.submit(req, 1050, language="python3", source="print(1)", conn=self.conn)
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM submissions WHERE problem_id = 1050").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
