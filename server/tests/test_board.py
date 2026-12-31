"""Tests for the community board feature (free board, pinning, likes, optional problem links)."""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
import unittest
from http.cookies import SimpleCookie
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode, urlsplit

from oj import config, db, main, ratelimit, security
from oj.models import Problem, User


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m is not None, "CSRF token not found in HTML"
    return m.group(1)


class _SimpleAsgiClient:
    """Minimal zero-dependency ASGI HTTP client supporting session cookies."""

    def __init__(self, app) -> None:
        self.app = app
        self.cookies: dict[str, str] = {}

    def request(self, method: str, url: str, data: dict[str, str] | None = None) -> tuple[int, dict[str, str], str]:
        parts = urlsplit(url)
        body = urlencode(data).encode("utf-8") if data is not None else b""
        headers: list[tuple[bytes, bytes]] = [(b"host", b"testserver")]
        if data is not None:
            headers.append((b"content-type", b"application/x-www-form-urlencoded"))
            headers.append((b"content-length", str(len(body)).encode("ascii")))
        if self.cookies:
            cookie_hdr = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
            headers.append((b"cookie", cookie_hdr.encode("latin-1")))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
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
                                self.cookies.pop(cname, None)
                            else:
                                self.cookies[cname] = morsel.value
                    else:
                        resp_headers[key] = val
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        return status_code, resp_headers, b"".join(chunks).decode("utf-8", "replace")

    def get(self, url: str) -> tuple[int, dict[str, str], str]:
        return self.request("GET", url)

    def post(self, url: str, data: dict[str, str]) -> tuple[int, dict[str, str], str]:
        return self.request("POST", url, data=data)


class BoardFeatureTests(unittest.TestCase):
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
                pv = config.PRIVACY_POLICY_VERSION
                session.add_all([
                    User(username="admin", password_hash=pw, is_admin=1, privacy_policy_version=pv, privacy_policy_agreed_at=ts, created_at=ts),
                    User(username="alice", password_hash=pw, is_admin=0, privacy_policy_version=pv, privacy_policy_agreed_at=ts, created_at=ts),
                    User(username="bob", password_hash=pw, is_admin=0, privacy_policy_version=pv, privacy_policy_agreed_at=ts, created_at=ts),
                    Problem(id=1099, title="비밀문제", is_public=0, created_at=ts, updated_at=ts),
                ])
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

    def _login(self, client: _SimpleAsgiClient, username: str) -> str:
        st, _, html = client.get("/login")
        self.assertEqual(st, 200)
        csrf = _extract_csrf(html)
        st, _, _ = client.post(
            "/login",
            {"csrf_token": csrf, "username": username, "password": "password123"},
        )
        self.assertEqual(st, 303)
        st, _, html2 = client.get("/board")
        self.assertEqual(st, 200)
        return _extract_csrf(html2)

    def test_create_post_without_and_with_problem_link(self) -> None:
        client = _SimpleAsgiClient(self.app)
        csrf = self._login(client, "alice")

        # 1. Create post without problem_id (verify plain text only: no HTML, no Markdown, no math)
        st, hdrs, _ = client.post(
            "/board/new",
            {
                "csrf_token": csrf,
                "board": "FREE",
                "title": "첫 자유글",
                "content": "안녕하세요 **마크다운** <b>HTML</b> <script>alert(1)</script> $x^2$",
                "problem_id": "",
            },
        )
        self.assertEqual(st, 303)
        post1_url = hdrs["location"]

        st, _, detail1 = client.get(post1_url)
        self.assertEqual(st, 200)
        self.assertIn("첫 자유글", detail1)
        self.assertIn("**마크다운**", detail1)
        self.assertNotIn("<strong>마크다운</strong>", detail1)
        self.assertIn("&lt;b&gt;HTML&lt;/b&gt;", detail1)
        self.assertNotIn("<b>HTML</b>", detail1)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", detail1)
        self.assertNotIn("<script>alert(1)</script>", detail1)
        self.assertNotIn('class="post-card statement math"', detail1)
        self.assertNotIn("관련 문제", detail1)

        # 2. Create post WITH optional problem_id (1000 = A+B)
        st, hdrs, _ = client.post(
            "/board/new",
            {
                "csrf_token": csrf,
                "board": "FREE",
                "title": "1000번 질문",
                "content": "A+B 풀이 공유합니다.",
                "problem_id": "1000",
            },
        )
        self.assertEqual(st, 303)
        st, _, detail2 = client.get(hdrs["location"])
        self.assertEqual(st, 200)
        self.assertIn("관련 문제", detail2)
        self.assertIn('href="/problems/1000"', detail2)
        self.assertIn("1000번 · A+B", detail2)

        # 3. Board list displays problem link
        st, _, lst = client.get("/board")
        self.assertEqual(st, 200)
        self.assertIn("자유 게시판", lst)
        self.assertIn('href="/problems/1000"', lst)
        self.assertIn("#1000", lst)

        # 4. Filter by problem_id=1000 only shows post 2
        st, _, flt = client.get("/board?problem_id=1000")
        self.assertEqual(st, 200)
        self.assertIn("1000번 질문", flt)
        self.assertNotIn("첫 자유글", flt)

    def test_invalid_or_private_problem_id_rejected_for_non_admin(self) -> None:
        client = _SimpleAsgiClient(self.app)
        csrf = self._login(client, "alice")

        st, _, body = client.post(
            "/board/new",
            {"csrf_token": csrf, "title": "없는 문제", "content": "내용", "problem_id": "99999"},
        )
        self.assertEqual(st, 400)
        self.assertIn("99999번 문제를 찾을 수 없습니다.", body)

        st, _, body2 = client.post(
            "/board/new",
            {"csrf_token": csrf, "title": "비공개 문제", "content": "내용", "problem_id": "1099"},
        )
        self.assertEqual(st, 400)
        self.assertIn("1099번 문제를 찾을 수 없습니다.", body2)

    def test_pinning_admin_only_and_ordered_first(self) -> None:
        alice = _SimpleAsgiClient(self.app)
        admin = _SimpleAsgiClient(self.app)
        alice_csrf = self._login(alice, "alice")
        admin_csrf = self._login(admin, "admin")

        # Alice tries to set is_pinned=1 -> silently ignored
        st, hdrs, _ = alice.post(
            "/board/new",
            {"csrf_token": alice_csrf, "title": "일반글 1", "content": "본문", "is_pinned": "1"},
        )
        self.assertEqual(st, 303)
        p1_id = int(hdrs["location"].rsplit("/", 1)[-1])

        # Alice tries to hit /pin -> 403
        st, _, _ = alice.post(f"/board/{p1_id}/pin", {"csrf_token": alice_csrf})
        self.assertEqual(st, 403)

        # Alice creates a newer post
        st, _, _ = alice.post(
            "/board/new",
            {"csrf_token": alice_csrf, "title": "최신 일반글 2", "content": "본문"},
        )
        self.assertEqual(st, 303)

        # Admin pins post 1
        st, _, _ = admin.post(f"/board/{p1_id}/pin", {"csrf_token": admin_csrf})
        self.assertEqual(st, 303)

        # Pinned post 1 must appear before newer post 2
        _, _, lst = alice.get("/board")
        self.assertLess(lst.index("일반글 1"), lst.index("최신 일반글 2"))
        self.assertIn("고정", lst)

        # Admin unpins post 1 -> newer post 2 appears first again
        st, _, _ = admin.post(f"/board/{p1_id}/pin", {"csrf_token": admin_csrf})
        self.assertEqual(st, 303)
        _, _, lst2 = alice.get("/board")
        self.assertLess(lst2.index("최신 일반글 2"), lst2.index("일반글 1"))

    def test_like_toggle_and_edit_delete_permissions(self) -> None:
        alice = _SimpleAsgiClient(self.app)
        bob = _SimpleAsgiClient(self.app)
        alice_csrf = self._login(alice, "alice")
        bob_csrf = self._login(bob, "bob")

        st, hdrs, _ = alice.post(
            "/board/new",
            {"csrf_token": alice_csrf, "title": "좋아요 테스트", "content": "내용"},
        )
        self.assertEqual(st, 303)
        post_id = int(hdrs["location"].rsplit("/", 1)[-1])

        # Alice likes -> 1, Bob likes -> 2
        self.assertEqual(alice.post(f"/board/{post_id}/like", {"csrf_token": alice_csrf})[0], 303)
        self.assertEqual(bob.post(f"/board/{post_id}/like", {"csrf_token": bob_csrf})[0], 303)
        _, _, d1 = bob.get(f"/board/{post_id}")
        self.assertIn("♥ 2", d1)
        self.assertIn("like-btn liked", d1)

        # Bob unlikes -> 1
        self.assertEqual(bob.post(f"/board/{post_id}/like", {"csrf_token": bob_csrf})[0], 303)
        _, _, d2 = bob.get(f"/board/{post_id}")
        self.assertIn("♥ 1", d2)
        self.assertNotIn("like-btn liked", d2)

        # Bob cannot edit or delete Alice's post
        self.assertEqual(bob.get(f"/board/{post_id}/edit")[0], 403)
        self.assertEqual(bob.post(f"/board/{post_id}/delete", {"csrf_token": bob_csrf})[0], 403)

        # Alice edits post and attaches problem 1000
        st, _, _ = alice.post(
            f"/board/{post_id}/edit",
            {
                "csrf_token": alice_csrf,
                "title": "수정된 제목",
                "content": "수정된 본문",
                "problem_id": "1000",
            },
        )
        self.assertEqual(st, 303)
        _, _, d3 = alice.get(f"/board/{post_id}")
        self.assertIn("수정된 제목", d3)
        self.assertIn('href="/problems/1000"', d3)

        # Alice deletes post -> 404
        self.assertEqual(alice.post(f"/board/{post_id}/delete", {"csrf_token": alice_csrf})[0], 303)
        self.assertEqual(alice.get(f"/board/{post_id}")[0], 404)

    def test_comments_create_list_count_and_delete_permissions(self) -> None:
        alice = _SimpleAsgiClient(self.app)
        bob = _SimpleAsgiClient(self.app)
        admin = _SimpleAsgiClient(self.app)
        alice_csrf = self._login(alice, "alice")
        bob_csrf = self._login(bob, "bob")
        admin_csrf = self._login(admin, "admin")

        st, hdrs, _ = alice.post(
            "/board/new",
            {"csrf_token": alice_csrf, "title": "댓글 테스트", "content": "본문"},
        )
        self.assertEqual(st, 303)
        post_id = int(hdrs["location"].rsplit("/", 1)[-1])

        # Empty comment is rejected (redirect with flash, no comment created)
        st, hdrs, _ = bob.post(
            f"/board/{post_id}/comments",
            {"csrf_token": bob_csrf, "content": "   "},
        )
        self.assertEqual(st, 303)

        # Bob posts a comment containing HTML/script -> escaped when rendered
        st, hdrs, _ = bob.post(
            f"/board/{post_id}/comments",
            {"csrf_token": bob_csrf, "content": "좋은 글이네요! <script>alert(1)</script>"},
        )
        self.assertEqual(st, 303)
        self.assertTrue(hdrs["location"].endswith(f"/board/{post_id}#comments"))

        _, _, detail = alice.get(f"/board/{post_id}")
        self.assertIn("좋은 글이네요!", detail)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", detail)
        self.assertNotIn("<script>alert(1)</script>", detail)
        self.assertIn("댓글 1", detail)

        # Board list shows [1]
        _, _, lst = alice.get("/board")
        self.assertIn("[1]", lst)

        # Alice cannot delete Bob's comment -> 403
        import re

        m = re.search(rf'/board/{post_id}/comments/(\d+)/delete', bob.get(f"/board/{post_id}")[2])
        self.assertIsNotNone(m)
        cid = int(m.group(1))
        self.assertEqual(alice.post(f"/board/{post_id}/comments/{cid}/delete", {"csrf_token": alice_csrf})[0], 403)

        # Bob deletes own comment -> 303, count back to 0
        self.assertEqual(bob.post(f"/board/{post_id}/comments/{cid}/delete", {"csrf_token": bob_csrf})[0], 303)
        _, _, detail_after = alice.get(f"/board/{post_id}")
        self.assertNotIn("좋은 글이네요!", detail_after)
        self.assertIn("댓글 0", detail_after)

        # Admin can delete someone else's comment
        bob.post(f"/board/{post_id}/comments", {"csrf_token": bob_csrf, "content": "관리자 삭제 테스트"})
        m2 = re.search(rf'/board/{post_id}/comments/(\d+)/delete', admin.get(f"/board/{post_id}")[2])
        self.assertIsNotNone(m2)
        cid2 = int(m2.group(1))
        self.assertEqual(admin.post(f"/board/{post_id}/comments/{cid2}/delete", {"csrf_token": admin_csrf})[0], 303)
        self.assertNotIn("관리자 삭제 테스트", alice.get(f"/board/{post_id}")[2])


if __name__ == "__main__":
    unittest.main()
