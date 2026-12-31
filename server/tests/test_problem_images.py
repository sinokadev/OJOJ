"""Tests for staged statement image uploads and placeholder binding on admin problem forms."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from http.cookies import SimpleCookie
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from oj import assets, config, db, main, ratelimit, security
from oj.models import Problem, User
from tests.test_board import _SimpleAsgiClient, _extract_csrf

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _encode_multipart(
    fields: list[tuple[str, str]],
    files: list[tuple[str, str, bytes, str]],
    boundary: str = "----OJOJTestBoundary7MA4YWxkTrZu0gW",
) -> tuple[bytes, str]:
    parts: list[bytes] = []
    for name, value in fields:
        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        parts.append(value.encode("utf-8"))
        parts.append(b"\r\n")
    for name, filename, content, content_type in files:
        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(
            f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode("utf-8")
        )
        parts.append(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
        parts.append(content)
        parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _post_multipart(
    client: _SimpleAsgiClient,
    url: str,
    fields: list[tuple[str, str]],
    files: list[tuple[str, str, bytes, str]],
) -> tuple[int, dict[str, str], bytes]:
    parts = urlsplit(url)
    body, ctype = _encode_multipart(fields, files)
    headers: list[tuple[bytes, bytes]] = [
        (b"host", b"testserver"),
        (b"content-type", ctype.encode("ascii")),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if client.cookies:
        cookie_hdr = "; ".join(f"{k}={v}" for k, v in client.cookies.items())
        headers.append((b"cookie", cookie_hdr.encode("latin-1")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": parts.path,
        "raw_path": parts.path.encode("ascii"),
        "query_string": parts.query.encode("ascii"),
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
            for k, v in message.get("headers", []):
                key = k.decode("latin-1").lower()
                val = v.decode("latin-1")
                if key == "set-cookie":
                    jar = SimpleCookie()
                    jar.load(val)
                    for cname, morsel in jar.items():
                        if morsel["max-age"] == "0":
                            client.cookies.pop(cname, None)
                        else:
                            client.cookies[cname] = morsel.value
                else:
                    resp_headers[key] = val
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    asyncio.run(client.app(scope, receive, send))
    return status_code, resp_headers, b"".join(chunks)


class ProblemStagedImageTests(unittest.TestCase):
    def setUp(self) -> None:
        ratelimit.reset()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self._orig = (
            config.DATA_DIR,
            config.DB_PATH,
            config.TESTCASE_DIR,
            config.ASSETS_DIR,
            config.SECRET_KEY_FILE,
            config.RESTAPI_SECRET_FILE,
            config.CONFIG_FILE,
        )
        config.DATA_DIR = self.tmp
        config.DB_PATH = self.tmp / "oj.sqlite3"
        config.TESTCASE_DIR = self.tmp / "testcases"
        config.ASSETS_DIR = self.tmp / "assets"
        config.SECRET_KEY_FILE = self.tmp / "secret_key"
        config.RESTAPI_SECRET_FILE = self.tmp / "restapi.secret"
        config.CONFIG_FILE = self.tmp / "config.toml"

        self._env_patch = mock.patch.dict(os.environ, {"OJ_HTTPS_ONLY": "false"}, clear=False)
        self._env_patch.start()

        db.init_db()
        session = db.open_session()
        try:
            ts = db.now()
            pw = security.hash_password("password123")
            with db.transaction(session):
                session.add(User(username="admin", password_hash=pw, is_admin=1, privacy_policy_version=config.PRIVACY_POLICY_VERSION, privacy_policy_agreed_at=ts, created_at=ts))
        finally:
            session.close()

        self.app = main.create_app()

    def tearDown(self) -> None:
        self._env_patch.stop()
        db.reset_engine()
        (
            config.DATA_DIR,
            config.DB_PATH,
            config.TESTCASE_DIR,
            config.ASSETS_DIR,
            config.SECRET_KEY_FILE,
            config.RESTAPI_SECRET_FILE,
            config.CONFIG_FILE,
        ) = self._orig
        self._tmpdir.cleanup()
        ratelimit.reset()

    def _login_admin(self) -> tuple[_SimpleAsgiClient, str]:
        client = _SimpleAsgiClient(self.app)
        st, _, html = client.get("/login")
        self.assertEqual(st, 200)
        csrf = _extract_csrf(html)
        st, _, _ = client.post("/login", {"csrf_token": csrf, "username": "admin", "password": "password123"})
        self.assertEqual(st, 303)
        st, _, form_html = client.get("/admin/problems/new")
        self.assertEqual(st, 200)
        return client, _extract_csrf(form_html)

    def test_new_problem_form_renders_staged_image_uploader(self) -> None:
        client, _ = self._login_admin()
        st, _, html = client.get("/admin/problems/new")
        self.assertEqual(st, 200)
        self.assertIn("data-img-uploader", html)
        self.assertIn('name="statement_images"', html)
        self.assertIn('name="statement_image_keys"', html)
        self.assertIn("{{image:번호}}", html)

    def test_create_problem_uploads_staged_images_and_replaces_placeholders(self) -> None:
        client, csrf = self._login_admin()
        fields = [
            ("csrf_token", csrf),
            ("id", "2001"),
            ("title", "이미지 포함 문제"),
            ("time_limit", "1"),
            ("memory_limit", "256"),
            ("is_public", "1"),
            ("description", "그림 1:\n![첫 그림]({{image:1}})\n\n한글 그림:\n![한글]({{image:2}})"),
            ("input_spec", "입력 그림: ![중복]({{image:3}})"),
            ("output_spec", "출력 설명"),
            ("hint", "힌트 그림: ![힌트]({{image:1}})"),
            ("note", "노트 그림: ![노트]({{image:2}})"),
            ("statement_image_keys", json.dumps(["1", "2", "3"])),
        ]
        files = [
            ("statement_images", "fig1.png", TINY_PNG, "image/png"),
            ("statement_images", "한글그림.png", TINY_PNG + b"a", "image/png"),
            ("statement_images", "fig1.png", TINY_PNG + b"b", "image/png"),
        ]
        st, hdrs, _ = _post_multipart(client, "/admin/problems/new", fields, files)
        self.assertEqual(st, 303)
        self.assertEqual(hdrs.get("location"), "/admin/problems/2001/testcases")

        session = db.open_session()
        try:
            p = session.get(Problem, 2001)
            assert p is not None
            self.assertIn("![첫 그림](/problems/2001/assets/fig1.png)", p.description)
            self.assertIn("![한글](/problems/2001/assets/image_2.png)", p.description)
            self.assertIn("![중복](/problems/2001/assets/fig1_1.png)", p.input_spec)
            self.assertIn("![힌트](/problems/2001/assets/fig1.png)", p.hint)
            self.assertIn("![노트](/problems/2001/assets/image_2.png)", p.note)
            self.assertNotIn("{{image:", p.description)
            self.assertNotIn("{{image:", p.input_spec)
            self.assertNotIn("{{image:", p.hint)
            self.assertNotIn("{{image:", p.note)
        finally:
            session.close()

        stored = assets.list_problem_images(2001)
        self.assertEqual([item["name"] for item in stored], ["fig1.png", "fig1_1.png", "image_2.png"])

        # Asset endpoint serves uploaded image
        st, resp_hdrs, _ = client.get("/problems/2001/assets/fig1.png")
        self.assertEqual(st, 200)
        self.assertEqual(resp_hdrs.get("content-type"), "image/png")

        # Problem page renders img tags with the bound URLs
        st, _, problem_html = client.get("/problems/2001")
        self.assertEqual(st, 200)
        self.assertIn('src="/problems/2001/assets/fig1.png"', problem_html)
        self.assertIn('src="/problems/2001/assets/image_2.png"', problem_html)
        self.assertIn('src="/problems/2001/assets/fig1_1.png"', problem_html)

    def test_validation_error_does_not_write_staged_images_to_disk(self) -> None:
        client, csrf = self._login_admin()
        # Missing title -> validation fails
        fields = [
            ("csrf_token", csrf),
            ("id", "2002"),
            ("title", ""),
            ("time_limit", "1"),
            ("memory_limit", "256"),
            ("description", "![x]({{image:1}})"),
            ("statement_image_keys", json.dumps(["1"])),
        ]
        files = [("statement_images", "diagram.png", TINY_PNG, "image/png")]
        st, _, body = _post_multipart(client, "/admin/problems/new", fields, files)
        self.assertEqual(st, 200)
        self.assertIn("제목을 입력해 주세요.", body.decode("utf-8"))
        self.assertEqual(assets.list_problem_images(2002), [])

        # Disallowed file extension -> validation fails
        fields2 = [
            ("csrf_token", csrf),
            ("id", "2003"),
            ("title", "잘못된 파일"),
            ("time_limit", "1"),
            ("memory_limit", "256"),
            ("statement_image_keys", json.dumps(["1"])),
        ]
        files2 = [("statement_images", "malware.exe", b"MZ...", "application/octet-stream")]
        st, _, body2 = _post_multipart(client, "/admin/problems/new", fields2, files2)
        self.assertEqual(st, 200)
        self.assertIn("지원하지 않는 이미지 형식입니다", body2.decode("utf-8"))
        self.assertEqual(assets.list_problem_images(2003), [])

    def test_edit_problem_lists_adds_and_deletes_images_without_touching_pdf(self) -> None:
        client, csrf = self._login_admin()
        # Create problem with 1 image and 1 PDF
        fields = [
            ("csrf_token", csrf),
            ("id", "2004"),
            ("title", "수정 테스트"),
            ("time_limit", "1"),
            ("memory_limit", "256"),
            ("is_public", "1"),
            ("description", "![old]({{image:1}})"),
            ("statement_image_keys", json.dumps(["1"])),
        ]
        files = [
            ("statement_images", "old.png", TINY_PNG, "image/png"),
            ("statement_pdf_file", "stmt.pdf", b"%PDF-1.4\n%%EOF\n", "application/pdf"),
        ]
        st, _, _ = _post_multipart(client, "/admin/problems/new", fields, files)
        self.assertEqual(st, 303)

        # Edit form should list old.png in existing images, and NOT stmt.pdf
        st, _, edit_html = client.get("/admin/problems/2004/edit")
        self.assertEqual(st, 200)
        self.assertIn("/problems/2004/assets/old.png", edit_html)
        self.assertNotIn('name="remove_assets" value="stmt.pdf"', edit_html)

        # Edit: delete old.png, attempt to delete stmt.pdf via remove_assets (must be ignored), add new.png
        edit_csrf = _extract_csrf(edit_html)
        edit_fields = [
            ("csrf_token", edit_csrf),
            ("title", "수정 테스트"),
            ("time_limit", "1"),
            ("memory_limit", "256"),
            ("is_public", "1"),
            ("description", "새 그림: ![new]({{image:1}})"),
            ("remove_assets", "old.png"),
            ("remove_assets", "stmt.pdf"),
            ("statement_image_keys", json.dumps(["1"])),
        ]
        edit_files = [("statement_images", "new.png", TINY_PNG, "image/png")]
        st, hdrs, _ = _post_multipart(client, "/admin/problems/2004/edit", edit_fields, edit_files)
        self.assertEqual(st, 303)
        self.assertEqual(hdrs.get("location"), "/admin/problems/2004/edit")

        stored = assets.list_problem_images(2004)
        self.assertEqual([item["name"] for item in stored], ["new.png"])
        pdf_path = assets.asset_path(2004, "stmt.pdf")
        assert pdf_path is not None
        self.assertTrue(pdf_path.is_file())

        session = db.open_session()
        try:
            p = session.get(Problem, 2004)
            assert p is not None
            self.assertEqual(p.description, "새 그림: ![new](/problems/2004/assets/new.png)")
        finally:
            session.close()

    def test_markdown_preview_endpoint_and_form_tabs(self) -> None:
        client, csrf = self._login_admin()
        st, _, html = client.get("/admin/problems/new")
        self.assertEqual(st, 200)
        self.assertEqual(html.count("data-md-field"), 5)
        self.assertEqual(html.count('data-md-tab="preview"'), 5)
        self.assertIn("data-server-clock", html)
        self.assertIn("data-server-epoch-ms=", html)
        self.assertIn("data-server-tz=", html)

        # Call JSON markdown preview endpoint with X-CSRF-Token
        payload = json.dumps(
            {
                "text": "수식 $a < b$\n\n![그림]({{image:1}})\n\n<script>alert(1)</script>\n\n**굵게**"
            }
        ).encode("utf-8")
        headers = [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode("ascii")),
            (b"x-csrf-token", csrf.encode("ascii")),
            (b"cookie", "; ".join(f"{k}={v}" for k, v in client.cookies.items()).encode("latin-1")),
        ]
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/admin/markdown-preview",
            "raw_path": b"/admin/markdown-preview",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": payload, "more_body": False}
            return {"type": "http.disconnect"}

        status_code = 500
        chunks: list[bytes] = []

        async def send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        asyncio.run(client.app(scope, receive, send))
        self.assertEqual(status_code, 200)
        data = json.loads(b"".join(chunks).decode("utf-8"))
        rendered = data["html"]
        self.assertIn("<strong>굵게</strong>", rendered)
        self.assertIn("$a &lt; b$", rendered)
        self.assertIn('src="{{image:1}}"', rendered)
        self.assertNotIn("<script>", rendered)
        self.assertNotIn("alert(1)", rendered)

        # Unauthenticated request must be rejected
        anon = _SimpleAsgiClient(self.app)
        st_anon, _, _ = anon.post("/admin/markdown-preview", {"text": "hi"})
        self.assertIn(st_anon, (401, 403))


if __name__ == "__main__":
    unittest.main()
