"""Tests for per-problem allowed_languages and OJ_SUBMISSION_LANG in output_validator."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from sqlalchemy import func, select
from starlette.requests import Request

from oj import assets, config, db, executables, judging, main, ratelimit, security, testcases
from oj.models import Problem, SchemaMigration, Submission, Testcase, User
from oj.routes import judgehost_api as jh_routes

from tests.test_board import _SimpleAsgiClient, _extract_csrf

REPO_ROOT = Path(__file__).resolve().parents[2]
JUDGE_DIR = REPO_ROOT / "judge"
if str(JUDGE_DIR) not in sys.path:
    sys.path.insert(0, str(JUDGE_DIR))

from judgedaemon.daemon import DaemonConfig, JudgeDaemon  # noqa: E402
from judgedaemon.sandbox import Sandbox, build_runguard  # noqa: E402


class AllowedLanguagesTests(unittest.TestCase):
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
                session.add_all([
                    User(username="admin", password_hash=pw, is_admin=1, privacy_policy_version=config.PRIVACY_POLICY_VERSION, privacy_policy_agreed_at=ts, created_at=ts),
                    User(username="alice", password_hash=pw, is_admin=0, privacy_policy_version=config.PRIVACY_POLICY_VERSION, privacy_policy_agreed_at=ts, created_at=ts),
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
        st, _, _ = client.post("/login", {"csrf_token": csrf, "username": username, "password": "password123"})
        self.assertEqual(st, 303)
        st, _, html2 = client.get("/problems")
        self.assertEqual(st, 200)
        return _extract_csrf(html2)

    def test_migration_011_and_backward_compat_defaults(self) -> None:
        session = db.open_session()
        try:
            self.assertIsNotNone(session.get(SchemaMigration, "011"))
            p = session.get(Problem, config.FIRST_PROBLEM_ID)
            assert p is not None
            self.assertIsNone(p.allowed_languages)
            self.assertEqual(set(config.get_allowed_languages(p.allowed_languages)), set(config.LANGUAGES))
            self.assertTrue(config.is_language_allowed(None, "cpp17"))
            self.assertTrue(config.is_language_allowed("", "python3"))
            self.assertTrue(config.is_language_allowed("[]", "cpp17"))
        finally:
            session.close()

    def test_admin_form_setting_ui_filtering_and_backend_400_validation(self) -> None:
        admin = _SimpleAsgiClient(self.app)
        alice = _SimpleAsgiClient(self.app)
        admin_csrf = self._login(admin, "admin")
        alice_csrf = self._login(alice, "alice")

        # Admin edit page includes allowed_languages checkboxes and OJ_SUBMISSION_LANG note
        st, _, edit_html = admin.get("/admin/problems/1000/edit")
        self.assertEqual(st, 200)
        self.assertIn("허용 언어 제한", edit_html)
        self.assertIn("OJ_SUBMISSION_LANG", edit_html)

        # Restrict problem 1000 to python3 only
        st, _, _ = admin.post(
            "/admin/problems/1000/edit",
            {
                "csrf_token": admin_csrf,
                "title": "A+B",
                "source": "OJOJ",
                "author": "",
                "category": "OFFICIAL",
                "time_limit": "1.0",
                "memory_limit": "128",
                "is_public": "1",
                "is_special_judge": "0",
                "allowed_languages": "python3",
                "description": "desc",
                "input_spec": "in",
                "output_spec": "out",
                "hint": "",
            },
        )
        self.assertEqual(st, 303)

        session = db.open_session()
        try:
            p = session.get(Problem, 1000)
            assert p is not None
            self.assertEqual(p.allowed_languages, '["python3"]')
        finally:
            session.close()

        # Problem page displays restriction notice
        st, _, prob_html = alice.get("/problems/1000")
        self.assertEqual(st, 200)
        self.assertIn("언어 제한: Python 3", prob_html)

        # Submit page filters dropdown to python3 only
        st, _, sub_html = alice.get("/problems/1000/submit")
        self.assertEqual(st, 200)
        self.assertIn('value="python3"', sub_html)
        self.assertNotIn('value="cpp17"', sub_html)

        # Direct POST with disallowed cpp17 -> 400 error & no submission inserted
        st, _, bad_html = alice.post(
            "/problems/1000/submit",
            {"csrf_token": alice_csrf, "language": "cpp17", "source": "int main(){}"},
        )
        self.assertEqual(st, 400)
        self.assertIn("제출할 수 없습니다", bad_html)
        session = db.open_session()
        try:
            self.assertEqual(session.scalar(select(func.count(Submission.id)).where(Submission.problem_id == 1000)), 0)
        finally:
            session.close()

        # Direct POST with allowed python3 -> 303 & submission inserted
        st, _, _ = alice.post(
            "/problems/1000/submit",
            {"csrf_token": alice_csrf, "language": "python3", "source": "print(1+2)"},
        )
        self.assertEqual(st, 303)
        session = db.open_session()
        try:
            self.assertEqual(session.scalar(select(func.count(Submission.id)).where(Submission.problem_id == 1000)), 1)
        finally:
            session.close()

        # Admin resets to allow_all_languages -> NULL (both languages allowed again)
        st, _, _ = admin.post(
            "/admin/problems/1000/edit",
            {
                "csrf_token": admin_csrf,
                "title": "A+B",
                "source": "OJOJ",
                "author": "",
                "category": "OFFICIAL",
                "time_limit": "1.0",
                "memory_limit": "128",
                "is_public": "1",
                "is_special_judge": "0",
                "allow_all_languages": "1",
                "description": "desc",
                "input_spec": "in",
                "output_spec": "out",
                "hint": "",
            },
        )
        self.assertEqual(st, 303)
        st, _, sub_html2 = alice.get("/problems/1000/submit")
        self.assertEqual(st, 200)
        self.assertIn('value="cpp17"', sub_html2)
        self.assertIn('value="python3"', sub_html2)

    def test_problem_note_displayed_on_pdf_and_markdown_problems(self) -> None:
        admin = _SimpleAsgiClient(self.app)
        alice = _SimpleAsgiClient(self.app)
        admin_csrf = self._login(admin, "admin")
        self._login(alice, "alice")

        session = db.open_session()
        try:
            self.assertIsNotNone(session.get(SchemaMigration, "012"))
            # Turn problem 1000 into a PDF-only problem with no markdown body
            saved_pdf = assets.save_asset(1000, "statement.pdf", b"%PDF-1.4\n%fake\n")
            with db.transaction(session):
                p = session.get(Problem, 1000)
                assert p is not None
                p.statement_pdf = saved_pdf
                p.prefer_pdf = 1
                p.description = ""
                p.input_spec = ""
                p.output_spec = ""
                p.hint = "markdown-only-hint"
                p.note = ""
        finally:
            session.close()

        # Without note: no 노트 heading in PDF view
        st, _, html_no_note = alice.get("/problems/1000")
        self.assertEqual(st, 200)
        self.assertIn("data-pdf-viewer", html_no_note)
        self.assertNotIn("<h2>노트</h2>", html_no_note)
        self.assertNotIn("markdown-only-hint", html_no_note)

        # Admin edits problem 1000 to add a note
        st, _, edit_html = admin.get("/admin/problems/1000/edit")
        self.assertEqual(st, 200)
        self.assertIn('name="note"', edit_html)

        st, _, _ = admin.post(
            "/admin/problems/1000/edit",
            {
                "csrf_token": admin_csrf,
                "title": "A+B",
                "source": "OJOJ",
                "author": "",
                "category": "OFFICIAL",
                "time_limit": "1.0",
                "memory_limit": "128",
                "is_public": "1",
                "is_special_judge": "0",
                "prefer_pdf": "1",
                "description": "",
                "input_spec": "",
                "output_spec": "",
                "hint": "markdown-only-hint",
                "note": "PDF 지문에서도 보이는 **중요 노트**입니다. <!-- comment -->",
            },
        )
        self.assertEqual(st, 303)

        # PDF-only view displays 노트, keeps hint hidden, and does not show 마크다운 보기
        st, _, pdf_html = alice.get("/problems/1000")
        self.assertEqual(st, 200)
        self.assertIn("data-pdf-viewer", pdf_html)
        self.assertIn("<h2>노트</h2>", pdf_html)
        self.assertIn("<strong>중요 노트</strong>", pdf_html)
        self.assertIn("<!-- comment -->", pdf_html)
        self.assertNotIn("markdown-only-hint", pdf_html)
        self.assertNotIn("마크다운 보기", pdf_html)

        # Markdown view also displays 노트 when markdown body exists
        session = db.open_session()
        try:
            with db.transaction(session):
                p = session.get(Problem, 1000)
                assert p is not None
                p.description = "본문 내용"
        finally:
            session.close()

        st, _, md_html = alice.get("/problems/1000?view=md")
        self.assertEqual(st, 200)
        self.assertNotIn("data-pdf-viewer", md_html)
        self.assertIn("<h2>노트</h2>", md_html)
        self.assertIn("<strong>중요 노트</strong>", md_html)

    def test_language_time_limits_configurable_via_config_toml(self) -> None:
        alice = _SimpleAsgiClient(self.app)
        self._login(alice, "alice")

        # Default: no arbitrary extra time for python3 (1.0x + 0.0s)
        py_default = config.get_language("python3")
        self.assertEqual(py_default["time_factor"], 1.0)
        self.assertEqual(py_default["time_extra"], 0.0)

        st, _, sub_default = alice.get("/problems/1000/submit")
        self.assertEqual(st, 200)
        self.assertIn("C++17 1 초, Python 3 1 초", sub_default)

        # Configure custom time_factor / time_extra in config.toml (hot-reloaded)
        config.CONFIG_FILE.write_text(
            "[languages.python3]\ntime_factor = 3.0\ntime_extra = 2.0\n"
            "[languages.cpp17]\ntime_factor = 1.5\ntime_extra = 0.5\n",
            encoding="utf-8",
        )
        # Bump mtime explicitly in case same-tick write occurred
        st_stat = config.CONFIG_FILE.stat()
        os.utime(config.CONFIG_FILE, ns=(st_stat.st_atime_ns, st_stat.st_mtime_ns + 1_000_000))

        self.assertEqual(config.get_language("python3")["time_factor"], 3.0)
        self.assertEqual(config.get_language("python3")["time_extra"], 2.0)
        self.assertEqual(config.get_language("cpp17")["time_factor"], 1.5)
        self.assertEqual(config.get_language("cpp17")["time_extra"], 0.5)

        st, _, sub_custom = alice.get("/problems/1000/submit")
        self.assertEqual(st, 200)
        self.assertIn("C++17 2 초, Python 3 5 초", sub_custom)

        # Verify judging.assign_next uses live config.toml values
        session = db.open_session()
        try:
            u = session.scalar(select(User).where(User.username == "alice"))
            assert u is not None
            with db.transaction(session):
                session.add(
                    Submission(
                        problem_id=1000,
                        user_id=u.id,
                        language="python3",
                        source="print(1)",
                        code_length=8,
                        result="PD",
                        submitted_at=db.now(),
                    )
                )
            job = judging.assign_next(session, "jh-cfg-test")
            assert job is not None
            self.assertEqual(job["maxruntime"], 5.0)
            langs_api = jh_routes.languages()
            py_api = next(x for x in langs_api if x["id"] == "python3")
            self.assertEqual(py_api["time_factor"], 3.0)
        finally:
            session.close()

        # Invalid/out-of-range values fall back safely to defaults (1.0 / 0.0)
        config.CONFIG_FILE.write_text(
            "[languages.python3]\ntime_factor = -5.0\ntime_extra = 999.0\n",
            encoding="utf-8",
        )
        st_stat2 = config.CONFIG_FILE.stat()
        os.utime(config.CONFIG_FILE, ns=(st_stat2.st_atime_ns, st_stat2.st_mtime_ns + 2_000_000))
        self.assertEqual(config.get_language("python3")["time_factor"], 1.0)
        self.assertEqual(config.get_language("python3")["time_extra"], 0.0)


class _FakeJudgeAPI:
    def __init__(self, source: bytes, validator_script: bytes, tc_in: bytes = b"1\n", tc_out: bytes = b"1\n") -> None:
        self.source = source
        self.tc_in = tc_in
        self.tc_out = tc_out
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            info = zipfile.ZipInfo("run")
            info.external_attr = 0o100755 << 16
            zf.writestr(info, validator_script)
        self.exec_zip = buf.getvalue()
        self.exec_md5 = hashlib.md5(self.exec_zip).hexdigest()
        self.runs: list[dict] = []
        self.compile_ok: bool | None = None

    def source_code(self, cid, submitid):
        return [{"source": base64.b64encode(self.source).decode("ascii")}]

    def update_judging(self, host, jid, compile_ok, compile_text):
        self.compile_ok = compile_ok

    def testcase_file(self, tcid, kind):
        return self.tc_in if kind == "input" else self.tc_out

    def executable(self, execid):
        return self.exec_zip

    def add_judging_run(self, host, jid, run):
        self.runs.append(run)
        return {"judging_valid": True}


class ValidatorSubmissionLangEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.runguard = build_runguard(self.tmp / "rg_cache")
        self.sandbox = Sandbox(self.runguard)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _run_judge_case(
        self,
        *,
        langid: str,
        source: bytes,
        validator_script: bytes,
        combined: bool = False,
        pass_limit: int = 1,
    ) -> dict:
        api = _FakeJudgeAPI(source=source, validator_script=validator_script)
        dcfg = DaemonConfig(
            hostname="test-jh",
            poll_interval=0.1,
            work_dir=self.tmp / f"work-{langid}-{combined}-{pass_limit}",
            cache_dir=self.tmp / f"cache-{langid}-{combined}-{pass_limit}",
        )
        daemon = JudgeDaemon(api, self.sandbox, dcfg)
        job = {
            "judgingid": 1,
            "submitid": 1,
            "cid": 1,
            "probid": 1000,
            "langid": langid,
            "compile_script": langid,
            "maxruntime": 2.0,
            "memlimit": 256 * 1024,
            "outputlimit": 64 * 1024,
            "pass_limit": pass_limit,
            "combined_run_compare": combined,
            "run": "run_p1000" if combined else "run",
            "compare": "compare" if combined else "compare_p1000",
            "run_md5sum": api.exec_md5 if combined else "",
            "compare_md5sum": "" if combined else api.exec_md5,
            "testcases": {
                "1": {
                    "testcaseid": 1,
                    "rank": 1,
                    "md5sum_input": hashlib.md5(api.tc_in).hexdigest(),
                    "md5sum_output": hashlib.md5(api.tc_out).hexdigest(),
                }
            },
        }
        daemon.judge(job)
        self.assertTrue(api.compile_ok)
        self.assertEqual(len(api.runs), 1)
        return api.runs[0]

    def test_single_pass_validator_receives_submission_lang_and_preserves_env(self) -> None:
        val = (
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "assert os.environ.get('PATH'), 'existing env PATH must be preserved'\n"
            "assert 'OJ_TEST_HOST_SECRET' not in os.environ, 'host env must not leak'\n"
            "sys.exit(42 if os.environ.get('OJ_SUBMISSION_LANG') == 'python3' else 43)\n"
        ).encode("utf-8")

        with mock.patch.dict(os.environ, {"OJ_TEST_HOST_SECRET": "must-not-leak"}, clear=False):
            run_py = self._run_judge_case(langid="python3", source=b"print(1)\n", validator_script=val)
            self.assertEqual(run_py["runresult"], "correct")

            run_cpp = self._run_judge_case(
                langid="cpp17",
                source=b"#include <iostream>\nint main(){std::cout << 1 << '\\n';}\n",
                validator_script=val,
            )
            self.assertEqual(run_cpp["runresult"], "wrong-answer")

    def test_multipass_validator_receives_submission_lang_on_every_pass(self) -> None:
        val = (
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "fb = sys.argv[3]\n"
            "assert 'OJ_TEST_HOST_SECRET' not in os.environ, 'host env must not leak'\n"
            "if os.environ.get('OJ_SUBMISSION_LANG') != 'python3':\n"
            "    sys.exit(43)\n"
            "marker = os.path.join(fb, 'pass1.done')\n"
            "if not os.path.exists(marker):\n"
            "    open(marker, 'w').write('ok')\n"
            "    open(os.path.join(fb, 'nextpass.in'), 'w').write('2\\n')\n"
            "    sys.exit(42)\n"
            "sys.exit(42 if sys.stdin.read().strip() == '2' else 43)\n"
        ).encode("utf-8")

        with mock.patch.dict(os.environ, {"OJ_TEST_HOST_SECRET": "must-not-leak"}, clear=False):
            run_mp = self._run_judge_case(
                langid="python3",
                source=b"import sys\nprint(sys.stdin.read().strip())\n",
                validator_script=val,
                pass_limit=2,
            )
            self.assertEqual(run_mp["runresult"], "correct")

    def test_interactive_validator_receives_submission_lang_and_preserves_env(self) -> None:
        interactor = (
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "assert os.environ.get('PATH'), 'existing env PATH must be preserved'\n"
            "assert 'OJ_TEST_HOST_SECRET' not in os.environ, 'host env must not leak'\n"
            "print('42', flush=True)\n"
            "ans = sys.stdin.readline().strip()\n"
            "if ans == '42' and os.environ.get('OJ_SUBMISSION_LANG') == 'python3':\n"
            "    sys.exit(42)\n"
            "sys.exit(43)\n"
        ).encode("utf-8")

        with mock.patch.dict(os.environ, {"OJ_TEST_HOST_SECRET": "must-not-leak"}, clear=False):
            run_py = self._run_judge_case(
                langid="python3",
                source=b"import sys\nprint(sys.stdin.readline().strip(), flush=True)\n",
                validator_script=interactor,
                combined=True,
            )
            self.assertEqual(run_py["runresult"], "correct")

            run_cpp = self._run_judge_case(
                langid="cpp17",
                source=b"#include <iostream>\nint main(){int x; if(std::cin>>x) std::cout<<x<<std::endl;}\n",
                validator_script=interactor,
                combined=True,
            )
            self.assertEqual(run_cpp["runresult"], "wrong-answer")


class SandboxBoundaryExecutableWrapperTests(unittest.TestCase):
    """Verify OJ_SUBMISSION_LANG reaches output_validator even when runguard strips env to ['LC_CTYPE', 'PATH']."""

    RUNGUARD_STRIPPED_ENV = {"LC_CTYPE": "C.UTF-8", "PATH": "/usr/local/bin:/usr/bin:/bin"}

    def setUp(self) -> None:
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
        db.init_db()
        self.conn = db.open_session()

    def tearDown(self) -> None:
        self.conn.close()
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

    def _unpack_and_build(self, exec_id: str, subdir: str) -> Path:
        res = executables.get_executable(exec_id, conn=self.conn)
        self.assertIsNotNone(res)
        assert res is not None
        zip_bytes, _ = res
        dest = self.tmp / subdir
        dest.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            for info in zf.infolist():
                out = dest / info.filename
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(zf.read(info))
                mode = (info.external_attr >> 16) & 0o777
                out.chmod(0o755 if (mode & 0o111) else 0o644)
        build_script = dest / "build"
        if build_script.exists():
            proc = subprocess.run([str(build_script)], cwd=str(dest), capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, f"build failed: {proc.stderr or proc.stdout}")
        run_path = dest / "run"
        self.assertTrue(run_path.exists() and os.access(run_path, os.X_OK))
        return run_path

    def _run_under_stripped_env(self, run_path: Path, stdin_bytes: bytes = b"1\n") -> subprocess.CompletedProcess[bytes]:
        fb = self.tmp / f"fb-{run_path.parent.name}"
        fb.mkdir(parents=True, exist_ok=True)
        tin = self.tmp / "test.in"
        tans = self.tmp / "test.ans"
        tin.write_bytes(b"1\n")
        tans.write_bytes(b"1\n")
        return subprocess.run(
            [str(run_path), str(tin), str(tans), str(fb)],
            input=stdin_bytes,
            env=dict(self.RUNGUARD_STRIPPED_ENV),
            capture_output=True,
            timeout=15,
        )

    def test_python3_validator_receives_only_stripped_env_plus_submission_lang(self) -> None:
        val_code = (
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "keys = sorted(os.environ.keys())\n"
            "lang = os.environ.get('OJ_SUBMISSION_LANG')\n"
            "sys.stderr.write(json.dumps({'keys': keys, 'lang': lang}))\n"
            "sys.exit(42 if lang == 'python3' else 43)\n"
        )
        with db.transaction(self.conn):
            p = self.conn.get(Problem, config.FIRST_PROBLEM_ID)
            assert p is not None
            p.is_special_judge = 1
            p.validator_lang = "python3"
            p.validator_code = val_code

        py_id = executables.problem_compare_id(config.FIRST_PROBLEM_ID, "python3")
        cpp_id = executables.problem_compare_id(config.FIRST_PROBLEM_ID, "cpp17")
        self.assertNotEqual(
            executables.get_immutable_hash(py_id, conn=self.conn),
            executables.get_immutable_hash(cpp_id, conn=self.conn),
        )

        run_py = self._unpack_and_build(py_id, "py_val_python3")
        proc_py = self._run_under_stripped_env(run_py)
        self.assertEqual(proc_py.returncode, 42)
        payload_py = json.loads(proc_py.stderr.decode("utf-8"))
        self.assertEqual(payload_py["lang"], "python3")
        self.assertEqual(set(payload_py["keys"]) - {"PWD", "SHLVL", "_"}, {"LC_CTYPE", "OJ_SUBMISSION_LANG", "PATH"})

        run_cpp = self._unpack_and_build(cpp_id, "py_val_cpp17")
        proc_cpp = self._run_under_stripped_env(run_cpp)
        self.assertEqual(proc_cpp.returncode, 43)
        payload_cpp = json.loads(proc_cpp.stderr.decode("utf-8"))
        self.assertEqual(payload_cpp["lang"], "cpp17")
        self.assertEqual(set(payload_cpp["keys"]) - {"PWD", "SHLVL", "_"}, {"LC_CTYPE", "OJ_SUBMISSION_LANG", "PATH"})

    def test_cpp17_compiled_validator_receives_submission_lang_under_stripped_env(self) -> None:
        cpp_val = (
            "#include <cstdlib>\n"
            "#include <iostream>\n"
            "#include <string>\n"
            "int main() {\n"
            "    const char* v = std::getenv(\"OJ_SUBMISSION_LANG\");\n"
            "    if (v && std::string(v) == \"cpp17\") return 42;\n"
            "    return 43;\n"
            "}\n"
        )
        with db.transaction(self.conn):
            p = self.conn.get(Problem, config.FIRST_PROBLEM_ID)
            assert p is not None
            p.is_special_judge = 1
            p.validator_lang = "cpp17"
            p.validator_code = cpp_val

        run_cpp = self._unpack_and_build(
            executables.problem_compare_id(config.FIRST_PROBLEM_ID, "cpp17"), "cpp_val_cpp17"
        )
        self.assertEqual(self._run_under_stripped_env(run_cpp).returncode, 42)

        run_py = self._unpack_and_build(
            executables.problem_compare_id(config.FIRST_PROBLEM_ID, "python3"), "cpp_val_python3"
        )
        self.assertEqual(self._run_under_stripped_env(run_py).returncode, 43)

    def test_multifile_bundle_with_build_and_run_and_fetch_work_all_modes(self) -> None:
        # Bundle resembling ICPC build + run + helper (works for interactive & multi-pass too)
        bundle = [
            {
                "filename": "build",
                "content_b64": base64.b64encode(
                    b"#!/bin/sh\nset -e\ncp helper.py built_helper.py\nchmod +x built_helper.py\n"
                ).decode("ascii"),
                "is_executable": True,
            },
            {
                "filename": "run",
                "content_b64": base64.b64encode(
                    b"#!/bin/sh\nexec python3 \"$(dirname \"$0\")/built_helper.py\" \"$@\"\n"
                ).decode("ascii"),
                "is_executable": True,
            },
            {
                "filename": "helper.py",
                "content_b64": base64.b64encode(
                    b"import os, sys\nsys.exit(42 if os.environ.get('OJ_SUBMISSION_LANG') == 'python3' else 43)\n"
                ).decode("ascii"),
                "is_executable": False,
            },
        ]
        with db.transaction(self.conn):
            u = User(username="bob", password_hash="x", is_admin=0, created_at=db.now())
            self.conn.add(u)
            self.conn.flush()
            p = self.conn.get(Problem, config.FIRST_PROBLEM_ID)
            assert p is not None
            p.is_special_judge = 1
            p.is_interactive = 1
            p.pass_limit = 2
            p.validator_files_json = json.dumps(bundle)
            self.conn.add(
                Submission(
                    problem_id=p.id,
                    user_id=u.id,
                    language="python3",
                    source="print(1)",
                    code_length=8,
                    result="PD",
                    submitted_at=db.now(),
                )
            )

        req = Request(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/v4/judgehosts/fetch-work",
                "raw_path": b"/api/v4/judgehosts/fetch-work",
                "query_string": b"hostname=jh-env-test",
                "headers": [],
            }
        )
        tasks = asyncio.run(jh_routes.fetch_work(req, self.conn))
        self.assertGreaterEqual(len(tasks), 1)
        run_exec_id = tasks[0]["run_script_id"]
        self.assertEqual(run_exec_id, f"run_p{config.FIRST_PROBLEM_ID}_python3")
        self.assertEqual(
            json.loads(tasks[0]["run_config"])["hash"],
            executables.get_immutable_hash(run_exec_id, conn=self.conn),
        )

        # Unpack, build, and execute under runguard-stripped environment
        run_path = self._unpack_and_build(run_exec_id, "bundle_interactive_py")
        self.assertEqual(self._run_under_stripped_env(run_path).returncode, 42)

        # Same problem for cpp17 must see OJ_SUBMISSION_LANG=cpp17 -> exit 43
        run_path_cpp = self._unpack_and_build(
            executables.problem_run_id(config.FIRST_PROBLEM_ID, "cpp17"), "bundle_interactive_cpp"
        )
        self.assertEqual(self._run_under_stripped_env(run_path_cpp).returncode, 43)


class TextLanguageTests(unittest.TestCase):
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
                session.add_all([
                    User(username="admin", password_hash=pw, is_admin=1, privacy_policy_version=config.PRIVACY_POLICY_VERSION, privacy_policy_agreed_at=ts, created_at=ts),
                    User(username="alice", password_hash=pw, is_admin=0, privacy_policy_version=config.PRIVACY_POLICY_VERSION, privacy_policy_agreed_at=ts, created_at=ts),
                ])
        finally:
            session.close()

        self.app = main.create_app()
        self.runguard = build_runguard(self.tmp / "rg_cache")
        self.sandbox = Sandbox(self.runguard)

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
        st, _, _ = client.post("/login", {"csrf_token": csrf, "username": username, "password": "password123"})
        self.assertEqual(st, 303)
        st, _, html2 = client.get("/problems")
        self.assertEqual(st, 200)
        return _extract_csrf(html2)

    def test_text_language_web_submit_restriction_and_domjudge_api(self) -> None:
        admin = _SimpleAsgiClient(self.app)
        alice = _SimpleAsgiClient(self.app)
        admin_csrf = self._login(admin, "admin")
        alice_csrf = self._login(alice, "alice")

        # Languages API exposes text
        langs_api = jh_routes.languages()
        text_api = next((x for x in langs_api if x["id"] == "text"), None)
        self.assertIsNotNone(text_api)
        assert text_api is not None
        self.assertEqual(text_api["name"], "Text")
        self.assertEqual(text_api["extensions"], ["txt"])

        # Restrict problem 1000 to text only
        st, _, _ = admin.post(
            "/admin/problems/1000/edit",
            {
                "csrf_token": admin_csrf,
                "title": "Output Only",
                "source": "OJOJ",
                "author": "",
                "category": "OFFICIAL",
                "time_limit": "1.0",
                "memory_limit": "128",
                "is_public": "1",
                "is_special_judge": "0",
                "allowed_languages": "text",
                "description": "desc",
                "input_spec": "in",
                "output_spec": "out",
                "hint": "",
            },
        )
        self.assertEqual(st, 303)

        st, _, sub_html = alice.get("/problems/1000/submit")
        self.assertEqual(st, 200)
        self.assertIn('value="text"', sub_html)
        self.assertIn('data-hljs="plaintext"', sub_html)
        self.assertNotIn('value="cpp17"', sub_html)

        # Submit text answer
        st, _, _ = alice.post(
            "/problems/1000/submit",
            {"csrf_token": alice_csrf, "language": "text", "source": "Hello, OJOJ!\n42"},
        )
        self.assertEqual(st, 303)

        session = db.open_session()
        try:
            sub = session.scalar(select(Submission).order_by(Submission.id.desc()))
            assert sub is not None
            self.assertEqual(sub.language, "text")

            # Source endpoint returns main.txt
            src_files = jh_routes.get_files_source(sub.id, conn=session)
            self.assertEqual(src_files[0]["filename"], "main.txt")
            self.assertEqual(base64.b64decode(src_files[0]["content"]).decode("utf-8"), "Hello, OJOJ!\n42")

            # DOMjudge fetch-work assigns text compile script with matching immutable hash
            req = Request(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "http",
                    "path": "/api/v4/judgehosts/fetch-work",
                    "raw_path": b"/api/v4/judgehosts/fetch-work",
                    "query_string": b"hostname=jh-text-test",
                    "headers": [],
                }
            )
            tasks = asyncio.run(jh_routes.fetch_work(req, session))
            self.assertGreaterEqual(len(tasks), 1)
            self.assertEqual(tasks[0]["compile_script_id"], "text")
            compile_cfg = json.loads(tasks[0]["compile_config"])
            self.assertEqual(compile_cfg["language_extensions"], ["txt"])
            self.assertEqual(compile_cfg["hash"], executables.get_immutable_hash("text"))
        finally:
            session.close()

    def test_domjudge_text_compile_executable_preserves_exact_content(self) -> None:
        res = executables.get_executable("text")
        self.assertIsNotNone(res)
        assert res is not None
        zip_bytes, _ = res

        comp_dir = self.tmp / "domjudge_text_compile"
        comp_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            for info in zf.infolist():
                out = comp_dir / info.filename
                out.write_bytes(zf.read(info))
                out.chmod(0o755 if ((info.external_attr >> 16) & 0o111) else 0o644)

        tricky_payload = b"Hello $HOME `uname` \"quoted\" 'single'\nEOF\n\xed\x95\x9c\xea\xb8\x80 no-newline"
        (comp_dir / "main.txt").write_bytes(tricky_payload)

        proc = subprocess.run(
            [str(comp_dir / "run"), "program", "131072", "main.txt"],
            cwd=str(comp_dir),
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        program_path = comp_dir / "program"
        self.assertTrue(program_path.exists() and os.access(program_path, os.X_OK))

        run_proc = subprocess.run(
            ["./program"],
            cwd=str(comp_dir),
            input=b"ignored stdin\n",
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(run_proc.returncode, 0)
        self.assertEqual(run_proc.stdout, tricky_payload)

    def test_builtin_judgedaemon_judges_text_default_and_custom_validator(self) -> None:
        # 1. Default compare: matching output -> correct, mismatch -> wrong-answer
        for expected_verdict, submitted in (("correct", b"hello world\n42\n"), ("wrong-answer", b"wrong\n")):
            api = _FakeJudgeAPI(source=submitted, validator_script=b"", tc_in=b"unused\n", tc_out=b"hello world\n42\n")
            dcfg = DaemonConfig(
                hostname="test-jh",
                poll_interval=0.1,
                work_dir=self.tmp / f"work-text-{expected_verdict}",
                cache_dir=self.tmp / f"cache-text-{expected_verdict}",
            )
            daemon = JudgeDaemon(api, self.sandbox, dcfg)
            job = {
                "judgingid": 1,
                "submitid": 1,
                "cid": 1,
                "probid": 1000,
                "langid": "text",
                "compile_script": "text",
                "maxruntime": 2.0,
                "memlimit": 256 * 1024,
                "outputlimit": 64 * 1024,
                "pass_limit": 1,
                "combined_run_compare": False,
                "run": "run",
                "compare": "compare",
                "run_md5sum": "",
                "compare_md5sum": "",
                "testcases": {
                    "1": {
                        "testcaseid": 1,
                        "rank": 1,
                        "md5sum_input": hashlib.md5(api.tc_in).hexdigest(),
                        "md5sum_output": hashlib.md5(api.tc_out).hexdigest(),
                    }
                },
            }
            daemon.judge(job)
            self.assertTrue(api.compile_ok)
            self.assertEqual(len(api.runs), 1)
            self.assertEqual(api.runs[0]["runresult"], expected_verdict)

        # 2. Custom validator receives exact text output + OJ_SUBMISSION_LANG=text
        val = (
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "out = sys.stdin.read()\n"
            "if os.environ.get('OJ_SUBMISSION_LANG') == 'text' and out == 'exact $text':\n"
            "    sys.exit(42)\n"
            "sys.exit(43)\n"
        ).encode("utf-8")
        api_val = _FakeJudgeAPI(source=b"exact $text", validator_script=val)
        dcfg_val = DaemonConfig(
            hostname="test-jh",
            poll_interval=0.1,
            work_dir=self.tmp / "work-text-val",
            cache_dir=self.tmp / "cache-text-val",
        )
        daemon_val = JudgeDaemon(api_val, self.sandbox, dcfg_val)
        job_val = {
            "judgingid": 2,
            "submitid": 2,
            "cid": 1,
            "probid": 1000,
            "langid": "text",
            "compile_script": "text",
            "maxruntime": 2.0,
            "memlimit": 256 * 1024,
            "outputlimit": 64 * 1024,
            "pass_limit": 1,
            "combined_run_compare": False,
            "run": "run",
            "compare": "compare_p1000",
            "run_md5sum": "",
            "compare_md5sum": api_val.exec_md5,
            "testcases": {
                "1": {
                    "testcaseid": 1,
                    "rank": 1,
                    "md5sum_input": hashlib.md5(api_val.tc_in).hexdigest(),
                    "md5sum_output": hashlib.md5(api_val.tc_out).hexdigest(),
                }
            },
        }
        daemon_val.judge(job_val)
        self.assertTrue(api_val.compile_ok)
        self.assertEqual(len(api_val.runs), 1)
        self.assertEqual(api_val.runs[0]["runresult"], "correct")


if __name__ == "__main__":
    unittest.main()
