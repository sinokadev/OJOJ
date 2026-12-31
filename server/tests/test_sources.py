"""Tests for hierarchical source groups, markdown notes, routes, and string migration."""

from __future__ import annotations

import io
import re
import tempfile
import unittest
import zipfile
from pathlib import Path

from oj import config, db, problem_package, security, sources as src_svc
from oj.main import create_app
from oj.models import Problem, SourceGroup, User
from tests.test_board import _SimpleAsgiClient

_CSRF_RE = re.compile(r'name="csrf_token"\s+value="([^"]+)"')


def _extract_csrf(html: str) -> str:
    m = _CSRF_RE.search(html)
    assert m is not None, "csrf_token not found in HTML"
    return m.group(1)


class SourceParserTests(unittest.TestCase):
    def test_parse_source_path_variants(self) -> None:
        self.assertEqual(src_svc.parse_source_path(""), [])
        self.assertEqual(src_svc.parse_source_path("ICPC > NCPC > 2025"), ["ICPC", "NCPC", "2025"])
        self.assertEqual(
            src_svc.parse_source_path("Northwestern Europe Regional Contest (NWERC) 2025 (A) (CC BY-SA)"),
            ["ICPC", "NWERC", "2025"],
        )
        self.assertEqual(
            src_svc.parse_source_path("49th ICPC World Finals 2025 (A)"),
            ["ICPC", "World Finals", "2025"],
        )
        self.assertEqual(
            src_svc.parse_source_path("49th ICPC World Championship (L)"),
            ["ICPC", "World Championship", "49th"],
        )
        self.assertEqual(src_svc.parse_source_path("OJOJ 기본 예제"), ["OJOJ", "기본 예제"])
        self.assertEqual(src_svc.parse_source_path("OJOJ 오리지널 (Diamond 구현)"), ["OJOJ", "오리지널"])
        self.assertEqual(
            src_svc.extract_source_code("Northwestern Europe Regional Contest (NWERC) 2025 (A) (CC BY-SA)"),
            "A",
        )
        self.assertEqual(src_svc.extract_source_code("49th ICPC World Finals 2025 (L)"), "L")
        self.assertEqual(src_svc.extract_source_code("OJOJ 기본 예제"), "")


class SourceGroupWebTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self._orig = (
            config.DATA_DIR,
            config.DB_PATH,
            config.TESTCASE_DIR,
            config.ASSETS_DIR,
            config.CONFIG_FILE,
        )
        config.DATA_DIR = self.tmp
        config.DB_PATH = self.tmp / "sources_test.sqlite3"
        config.TESTCASE_DIR = self.tmp / "testcases"
        config.ASSETS_DIR = self.tmp / "assets"
        config.CONFIG_FILE = self.tmp / "config.toml"
        db.init_db()
        session = db.open_session()
        try:
            ts = db.now()
            with db.transaction(session):
                session.add(
                    User(
                        username="admin",
                        password_hash=security.hash_password("AdminPass1!"),
                        is_admin=1,
                        privacy_policy_version=config.PRIVACY_POLICY_VERSION,
                        privacy_policy_agreed_at=ts,
                        created_at=ts,
                    )
                )
                session.add(
                    User(
                        username="alice",
                        password_hash=security.hash_password("AlicePass1!"),
                        is_admin=0,
                        privacy_policy_version=config.PRIVACY_POLICY_VERSION,
                        privacy_policy_agreed_at=ts,
                        created_at=ts,
                    )
                )
                session.add(
                    Problem(
                        id=3001,
                        title="Sample NWERC",
                        source="Northwestern Europe Regional Contest (NWERC) 2025 (A) (CC BY-SA)",
                        is_public=1,
                        created_at=ts,
                        updated_at=ts,
                    )
                )
        finally:
            session.close()
        self.client = _SimpleAsgiClient(create_app())

    def tearDown(self) -> None:
        db.reset_engine()
        (
            config.DATA_DIR,
            config.DB_PATH,
            config.TESTCASE_DIR,
            config.ASSETS_DIR,
            config.CONFIG_FILE,
        ) = self._orig
        self._tmpdir.cleanup()

    def _login(self, username: str, password: str) -> str:
        _, _, body = self.client.request("GET", "/login")
        csrf = _extract_csrf(body)
        status, _, _ = self.client.request(
            "POST",
            "/login",
            data={"csrf_token": csrf, "username": username, "password": password},
        )
        self.assertEqual(status, 303)
        _, _, body2 = self.client.request("GET", "/sources")
        return _extract_csrf(body2)

    def test_auto_migrate_and_hierarchy_pages(self) -> None:
        csrf = self._login("admin", "AdminPass1!")

        # Preview shows ungrouped problem 3001 mapped to ICPC > NWERC > 2025
        status, _, prev_html = self.client.request("GET", "/admin/sources/migrate")
        self.assertEqual(status, 200)
        self.assertIn("ICPC &gt; NWERC &gt; 2025", prev_html)

        # Execute migration
        status, _, _ = self.client.request("POST", "/admin/sources/migrate", data={"csrf_token": csrf})
        self.assertEqual(status, 303)

        # Verify hierarchy in DB and idempotency
        session = db.open_session()
        try:
            p = session.get(Problem, 3001)
            assert p is not None and p.source_group_id is not None
            leaf = session.get(SourceGroup, p.source_group_id)
            assert leaf is not None
            self.assertEqual(leaf.name, "2025")
            groups_map = src_svc.load_groups_map(session)
            self.assertEqual(src_svc.get_path_label(groups_map, leaf.id), "ICPC > NWERC > 2025")
            leaf_id = leaf.id

            # Running again without overwrite does nothing
            second = src_svc.auto_migrate_sources(session, overwrite=False)
            self.assertEqual(second["planned"], 0)
            self.assertEqual(second["migrated"], 0)
        finally:
            session.close()

        # Root page shows ICPC
        _, _, root_html = self.client.request("GET", "/sources")
        self.assertIn("ICPC", root_html)

        # Leaf page shows breadcrumb, problem, and accepts Markdown note
        _, _, leaf_html = self.client.request("GET", f"/sources/{leaf_id}")
        self.assertIn("ICPC", leaf_html)
        self.assertIn("NWERC", leaf_html)
        self.assertIn("Sample NWERC", leaf_html)

        # Save markdown note (with XSS attempt stripped)
        status, _, _ = self.client.request(
            "POST",
            f"/sources/{leaf_id}/note",
            data={
                "csrf_token": csrf,
                "note": "## 대회 메모\n\n공식 **에디토리얼** 링크 <script>alert(1)</script>",
            },
        )
        self.assertEqual(status, 303)
        _, _, leaf_after = self.client.request("GET", f"/sources/{leaf_id}")
        self.assertIn("<h2>대회 메모</h2>", leaf_after)
        self.assertIn("<strong>에디토리얼</strong>", leaf_after)
        self.assertNotIn("<script>alert(1)</script>", leaf_after)

        # Problem page shows clickable breadcrumb, and source_code is editable in 출처 tab only
        _, _, prob_html = self.client.get("/problems/3001") if hasattr(self.client, "get") else self.client.request("GET", "/problems/3001")
        self.assertIn(f"/sources/{leaf_id}", prob_html)
        self.assertIn("NWERC", prob_html)

        status, _, _ = self.client.request(
            "POST",
            f"/sources/{leaf_id}/problems/3001/code",
            data={"csrf_token": csrf, "source_code": "P-01"},
        )
        self.assertEqual(status, 303)
        _, _, leaf_code_html = self.client.request("GET", f"/sources/{leaf_id}")
        self.assertIn("P-01", leaf_code_html)
        _, _, probs_html = self.client.request("GET", "/problems")
        self.assertNotIn("P-01", probs_html)
        _, _, prob_detail_html = self.client.request("GET", "/problems/3001")
        self.assertNotIn("P-01", prob_detail_html)

    def test_non_admin_forbidden_and_cycle_prevented(self) -> None:
        # Admin creates parent -> child
        csrf_admin = self._login("admin", "AdminPass1!")
        _, hdr1, _ = self.client.request(
            "POST",
            "/sources/new",
            data={"csrf_token": csrf_admin, "name": "Parent", "parent_id": ""},
        )
        parent_id = int(hdr1["location"].rsplit("/", 1)[-1])
        _, hdr2, _ = self.client.request(
            "POST",
            "/sources/new",
            data={"csrf_token": csrf_admin, "name": "Child", "parent_id": str(parent_id)},
        )
        child_id = int(hdr2["location"].rsplit("/", 1)[-1])

        # Attempting to make Parent a child of Child must be rejected
        self.client.request(
            "POST",
            f"/sources/{parent_id}/edit",
            data={"csrf_token": csrf_admin, "name": "Parent", "parent_id": str(child_id), "sort_order": "0", "note": ""},
        )
        session = db.open_session()
        try:
            parent = session.get(SourceGroup, parent_id)
            assert parent is not None
            self.assertIsNone(parent.parent_id)
        finally:
            session.close()

        # Non-admin gets 403 on write endpoints
        csrf_alice = self._login("alice", "AlicePass1!")
        status, _, _ = self.client.request(
            "POST",
            "/sources/new",
            data={"csrf_token": csrf_alice, "name": "Hack", "parent_id": ""},
        )
        self.assertEqual(status, 403)
        status_mig, _, _ = self.client.request("GET", "/admin/sources/migrate")
        self.assertEqual(status_mig, 403)

    def test_delete_group_nulls_problem_fk(self) -> None:
        csrf = self._login("admin", "AdminPass1!")
        _, hdr, _ = self.client.request(
            "POST",
            "/sources/new",
            data={"csrf_token": csrf, "name": "TempGroup", "parent_id": ""},
        )
        gid = int(hdr["location"].rsplit("/", 1)[-1])
        self.client.request(
            "POST",
            f"/sources/{gid}/problems",
            data={"csrf_token": csrf, "problem_id": "3001"},
        )
        self.client.request(
            "POST",
            f"/sources/{gid}/delete",
            data={"csrf_token": csrf},
        )
        session = db.open_session()
        try:
            self.assertIsNone(session.get(SourceGroup, gid))
            p = session.get(Problem, 3001)
            assert p is not None
            self.assertIsNone(p.source_group_id)
        finally:
            session.close()

    def test_ojoj_yaml_extension_in_package_import(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "problem.yaml",
                "name: Extended Package Problem\n"
                "limits:\n"
                "  memory: 512\n",
            )
            zf.writestr(
                "ojoj.yaml",
                'source: "NCPC 2025 (B)"\n'
                'source_group: "ICPC > NCPC > 2025"\n'
                'source_code: "B1"\n'
                "author: [admin, alice]\n"
                "category: UNOFFICIAL\n"
                "is_public: false\n"
                "is_preparing: true\n"
                "no_extra_time: true\n"
                "allowed_languages: [cpp17, python3]\n"
                'note: "패키지 노트"\n',
            )
            zf.writestr("data/sample/1.in", "1 2\n")
            zf.writestr("data/sample/1.ans", "3\n")

        session = db.open_session()
        try:
            res = problem_package.import_package(session, buf.getvalue())
            p = session.get(Problem, res["problem_id"])
            assert p is not None
            self.assertEqual(p.title, "Extended Package Problem")
            self.assertEqual(p.source, "NCPC 2025 (B)")
            self.assertEqual(p.source_code, "B1")
            self.assertEqual(p.author, "admin, alice")
            self.assertEqual(p.category, "UNOFFICIAL")
            self.assertEqual(p.is_public, 0)
            self.assertEqual(p.is_preparing, 1)
            self.assertEqual(p.no_extra_time, 1)
            self.assertEqual(config.parse_allowed_languages(p.allowed_languages), ["cpp17", "python3"])
            self.assertEqual(p.note, "패키지 노트")
            assert p.source_group_id is not None
            gmap = src_svc.load_groups_map(session)
            self.assertEqual(src_svc.get_path_label(gmap, p.source_group_id), "ICPC > NCPC > 2025")
        finally:
            session.close()


if __name__ == "__main__":
    unittest.main()
