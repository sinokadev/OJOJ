"""Tests for the standalone serve-only /ojpkg studio and oj.yaml compatibility."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from fastapi import Request
from sqlalchemy import select

from oj import config, db, problem_package, ratelimit
from oj.main import create_app
from oj.models import Problem
from oj.routes import ojpkg as ojpkg_routes
from oj.routes import web as web_routes


def _make_request(path: str = "/") -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [(b"host", b"oj.example.test")],
        "server": ("oj.example.test", 80),
        "client": ("127.0.0.1", 12345),
        "session": {},
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


class TestOjpkg(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self._patches = [
            mock.patch.object(config, "DATA_DIR", self.data_dir),
            mock.patch.object(config, "DB_PATH", self.data_dir / "oj.sqlite3"),
            mock.patch.object(config, "TESTCASE_DIR", self.data_dir / "testcases"),
            mock.patch.object(config, "ASSETS_DIR", self.data_dir / "assets"),
            mock.patch.object(config, "CONFIG_FILE", self.data_dir / "config.toml"),
            mock.patch.object(config, "SECRET_KEY_FILE", self.data_dir / "secret_key"),
            mock.patch.dict(os.environ, {"OJ_HTTPS_ONLY": "false"}, clear=False),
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

    def test_ojpkg_is_standalone_unlisted_and_serve_only(self) -> None:
        ojpkg_routes_list = [r.path for r in ojpkg_routes.router.routes]
        self.assertEqual(ojpkg_routes_list, ["/ojpkg"])

        res = ojpkg_routes.ojpkg_page(_make_request("/ojpkg"))
        html = res.body.decode("utf-8")
        self.assertEqual(res.status_code, 200)
        self.assertIn("OJ Package Studio", html)
        self.assertIn("/static/ojpkg.css", html)
        self.assertIn("/static/ojpkg.js", html)
        self.assertIn("jszip", html)
        # Standalone: no main site header/footer/privacy modal
        self.assertNotIn('class="topbar"', html)
        self.assertNotIn('class="container footer"', html)
        self.assertNotIn("privacy-modal-backdrop", html)

        conn = db.open_session()
        try:
            home = web_routes.problem_list(_make_request("/problems"), conn=conn)
            self.assertNotIn("/ojpkg", home.body.decode("utf-8"))
        finally:
            conn.close()

    def test_oj_yaml_and_split_markdown_import_compat(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("problem.yaml", "name: Sum Test\nlimits:\n  memory: 512\nvalidation: custom\n")
            zf.writestr("domjudge-problem.ini", "name=Sum Test\ntimelimit=2.5\nspecial_compare=1\n")
            zf.writestr(
                "oj.yaml",
                "\n".join([
                    'title: "Sum Test"',
                    "allowed_languages: [cpp17, python3]",
                    "visibility: private",
                    "judge_status: preparing",
                    'source_group: "ICPC > Test > 2027"',
                    'source_text: "Test Contest 2027 (A)"',
                    "authors: [alice, bob]",
                    "no_extra_time: true",
                    "category: unofficial",
                ]) + "\n",
            )
            zf.writestr("problem_statement/description.md", "Compute $A + B$.\n")
            zf.writestr("problem_statement/input.md", "Two integers.\n")
            zf.writestr("problem_statement/output.md", "One integer.\n")
            zf.writestr("problem_statement/hint.md", "Try `+`.\n")
            zf.writestr("problem_statement/note.md", "Sample note.\n")
            zf.writestr("data/sample/1.in", "1 2\n")
            zf.writestr("data/sample/1.ans", "3\n")
            zf.writestr("output_validators/validator.py", "import sys\nsys.exit(42)\n")

        conn = db.open_session()
        try:
            res = problem_package.import_package(conn, buf.getvalue())
            db_p = conn.scalar(select(Problem).where(Problem.id == res["problem_id"]))
            assert db_p is not None
            self.assertEqual(db_p.title, "Sum Test")
            self.assertEqual(db_p.author, "alice, bob")
            self.assertEqual(db_p.is_public, 0)
            self.assertEqual(db_p.is_preparing, 1)
            self.assertEqual(db_p.category, "UNOFFICIAL")
            self.assertEqual(db_p.no_extra_time, 1)
            self.assertEqual(db_p.time_limit_ms, 2500)
            self.assertEqual(db_p.memory_limit_mb, 512)
            self.assertEqual(db_p.is_special_judge, 1)
            self.assertEqual(db_p.description.strip(), "Compute $A + B$.")
            self.assertEqual(db_p.note.strip(), "Sample note.")
        finally:
            conn.close()
