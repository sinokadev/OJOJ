"""Unit and integration tests for single-problem and contest bundle package importers."""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from fastapi import Request
from sqlalchemy import func, select

from oj import assets, config, db, executables, judging, markdown_render, migrations, problem_package, security, testcases
from oj.models import Base, Problem, Submission, User
from oj.routes import admin as admin_routes
from oj.routes import judgehost_api as jh_routes
from oj.routes import web as web_routes


def _make_zip(entries: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, content in entries.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(path, data)
    return buf.getvalue()


def _basic_problem_files(
    *,
    yaml_text: str | None = "name: A+B\nlimits:\n  memory: 256\n  time_limit: 1.5\n",
    ini_text: str | None = None,
    statement_md: str = "# A+B\n\nAdd two integers.\n\n## Input\nTwo ints.\n\n## Output\nTheir sum.\n",
    extra: dict[str, bytes | str] | None = None,
) -> dict[str, bytes | str]:
    files: dict[str, bytes | str] = {
        "problem_statement/problem.md": statement_md,
        "data/sample/1.in": "1 2\n",
        "data/sample/1.ans": "3\n",
        "data/secret/1.in": "10 20\n",
        "data/secret/1.ans": "30\n",
    }
    if yaml_text is not None:
        files["problem.yaml"] = yaml_text
    if ini_text is not None:
        files["domjudge-problem.ini"] = ini_text
    if extra:
        files.update(extra)
    return files


def _prefixed(prefix: str, files: dict[str, bytes | str]) -> dict[str, bytes | str]:
    p = prefix.rstrip("/") + "/"
    return {p + k: v for k, v in files.items()}


class _TempDBTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self._orig_data_dir = config.DATA_DIR
        self._orig_db_path = config.DB_PATH
        self._orig_tc_dir = config.TESTCASE_DIR
        self._orig_assets_dir = config.ASSETS_DIR
        self._orig_cfg_file = config.CONFIG_FILE

        config.DATA_DIR = self.tmp
        config.DB_PATH = self.tmp / "test.sqlite3"
        config.TESTCASE_DIR = self.tmp / "testcases"
        config.ASSETS_DIR = self.tmp / "assets"
        config.CONFIG_FILE = self.tmp / "config.toml"
        config.ensure_data_dir()

        Base.metadata.create_all(bind=db.get_engine())
        self.conn = db.open_session()

    def tearDown(self) -> None:
        self.conn.close()
        db.reset_engine()
        config.DATA_DIR = self._orig_data_dir
        config.DB_PATH = self._orig_db_path
        config.TESTCASE_DIR = self._orig_tc_dir
        config.ASSETS_DIR = self._orig_assets_dir
        config.CONFIG_FILE = self._orig_cfg_file
        self._tmpdir.cleanup()


class SinglePackageBackwardCompatTests(_TempDBTestCase):
    def test_single_problem_root_zip(self) -> None:
        raw_zip = _make_zip(
            _basic_problem_files(
                yaml_text=(
                    "name:\n  en: Arcade Crane\n  ko: 아케이드 크레인\n"
                    "source: Sample Contest 2025\n"
                    "limits:\n  time_limit: 2.0\n  memory: 512\n"
                )
            )
        )
        self.assertFalse(problem_package.is_contest_package_zip(raw_zip))

        pkg = problem_package.parse_package_zip(raw_zip)
        self.assertEqual(pkg.title, "아케이드 크레인")
        self.assertEqual(pkg.source, "Sample Contest 2025")
        self.assertEqual(pkg.time_limit_ms, 2000)
        self.assertEqual(pkg.memory_limit_mb, 512)
        self.assertEqual(len(pkg.testcases), 2)

        res = problem_package.import_package(self.conn, raw_zip)
        self.assertEqual(res["problem_id"], config.FIRST_PROBLEM_ID)
        self.assertEqual(res["title"], "아케이드 크레인")
        self.assertEqual(res["sample_count"], 1)
        self.assertEqual(res["secret_count"], 1)

        row = self.conn.get(Problem, res["problem_id"])
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row.source, "Sample Contest 2025")

    def test_next_problem_id_picks_smallest_unused_gap(self) -> None:
        base = config.FIRST_PROBLEM_ID
        self.assertEqual(db.next_problem_id(self.conn), base)

        ts = db.now()
        with db.transaction(self.conn):
            for pid in (500, base, base + 2, 9999):
                self.conn.add(Problem(id=pid, title=f"P{pid}", created_at=ts, updated_at=ts))
        # Must pick base + 1 (not 10000)
        self.assertEqual(db.next_problem_id(self.conn), base + 1)

        # Contest import fills smallest gaps in order (base+1, base+3, base+4)
        entries: dict[str, bytes | str] = {
            "problems.yaml": "- id: a\n  label: A\n- id: b\n  label: B\n- id: c\n  label: C\n",
            **_prefixed("a", _basic_problem_files(yaml_text="name: A\n")),
            **_prefixed("b", _basic_problem_files(yaml_text="name: B\n")),
            **_prefixed("c", _basic_problem_files(yaml_text="name: C\n")),
        }
        res = problem_package.import_contest_package(self.conn, _make_zip(entries))
        self.assertEqual([p["problem_id"] for p in res["imported"]], [base + 1, base + 3, base + 4])

        # Deleting base frees it up as the next smallest ID
        with db.transaction(self.conn):
            p_base = self.conn.get(Problem, base)
            assert p_base is not None
            self.conn.delete(p_base)
        self.assertEqual(db.next_problem_id(self.conn), base)

    def test_single_problem_with_wrapper_and_attachment_zip_is_not_contest(self) -> None:
        files = _basic_problem_files(
            extra={"attachments/helper.zip": _make_zip({"readme.txt": "hello"})}
        )
        raw_zip = _make_zip(_prefixed("my_problem", files))
        self.assertFalse(problem_package.is_contest_package_zip(raw_zip))

        res = problem_package.import_package(self.conn, raw_zip, source_override="Custom Source")
        self.assertEqual(res["source"], "Custom Source")

    def test_single_problem_special_judge_bundle(self) -> None:
        files = _basic_problem_files(
            yaml_text="name: SPJ Prob\nvalidation: custom\n",
            extra={
                "output_validators/checker/validator.cpp": "#include <iostream>\nint main(){return 42;}\n",
                "output_validators/checker/validate.h": "// header\n",
            },
        )
        raw_zip = _make_zip(files)
        res = problem_package.import_package(self.conn, raw_zip)
        self.assertTrue(res["is_special_judge"])
        cid = res["compare_script_id"]
        self.assertEqual(cid, f"compare_p{res['problem_id']}")
        self.assertIsNotNone(executables.get_files(cid, conn=self.conn))
        self.assertIsNotNone(executables.get_immutable_hash(cid, conn=self.conn))

    def test_icpc_2023_statement_dir_bapctools_latex_and_singular_output_validator(self) -> None:
        tex = (
            "% NWERC 2025 style statement\n"
            "You are given $n$ blocks in an \\textbf{arcade} crane.\n"
            "\\illustration{0.4}{crane.png}{An arcade crane}\n\n"
            "\\begin{Input}\n"
            "The first line contains an integer $n$ ($1 \\le n \\le 100$).\n"
            "\\end{Input}\n\n"
            "\\begin{Output}\n"
            "Output the sequence of moves.\n"
            "\\end{Output}\n\n"
            "\\begin{Notes}\n"
            "Multiple valid answers exist.\n"
            "\\end{Notes}\n"
        )
        files = {
            "problem.yaml": "problem_format_version: 2023-07-draft\nname:\n  en: Arcade Crane\n",
            "statement/problem.en.tex": tex,
            "statement/solution.en.tex": "Secret editorial should not be picked",
            "output_validator/validator.cpp": "#include <iostream>\nint main(){return 42;}\n",
            "data/sample/1.in": "3\n",
            "data/sample/1.ans": "1\n",
        }
        raw_zip = _make_zip(files)
        pkg = problem_package.parse_package_zip(raw_zip)
        self.assertEqual(pkg.title, "Arcade Crane")
        self.assertIn("**arcade** crane", pkg.description)
        self.assertIn("*[그림: An arcade crane]*", pkg.description)
        self.assertIn("$1 \\le n \\le 100$", pkg.input_spec)
        self.assertEqual(pkg.output_spec, "Output the sequence of moves.")
        self.assertEqual(pkg.hint, "Multiple valid answers exist.")
        self.assertTrue(pkg.is_special_judge)
        self.assertEqual(pkg.validator_lang, "cpp17")

        res = problem_package.import_package(self.conn, raw_zip)
        self.assertTrue(res["is_special_judge"])
        self.assertIsNotNone(executables.get_immutable_hash(res["compare_script_id"], conn=self.conn))

    def test_root_html_and_root_pdf_statement_extraction(self) -> None:
        # Root problem.html (DOMjudge export)
        html_zip = _make_zip(
            {
                "problem.yaml": "name: HTML Prob\n",
                "problem.html": "<h1>HTML Prob</h1><p>Find the sum.</p><h2>Input</h2><p>Two numbers.</p><h2>Output</h2><p>One number.</p>",
                "data/sample/1.in": "1 2\n",
                "data/sample/1.ans": "3\n",
            }
        )
        pkg_html = problem_package.parse_package_zip(html_zip)
        self.assertEqual(pkg_html.description, "Find the sum.")
        self.assertEqual(pkg_html.input_spec, "Two numbers.")
        self.assertEqual(pkg_html.output_spec, "One number.")

        # Root problem.pdf with mocked pdftotext extraction
        pdf_zip = _make_zip(
            {
                "problem.yaml": "name: PDF Prob\n",
                "problem.pdf": b"%PDF-1.4 dummy",
                "data/sample/1.in": "1 2\n",
                "data/sample/1.ans": "3\n",
            }
        )
        fake_stdout = (
            b"Problem A\nPDF Prob\nTime limit: 2 seconds\n\n"
            b"Given two integers, compute their sum.\n\n"
            b"Input\nTwo integers a and b.\n\n"
            b"Output\nPrint a + b.\n\n"
            b"Sample Input 1    Sample Output 1\n1 2\n3\n"
        )
        fake_proc = mock.Mock(returncode=0, stdout=fake_stdout)
        with mock.patch("shutil.which", return_value="/usr/bin/pdftotext"), mock.patch(
            "subprocess.run", return_value=fake_proc
        ):
            pkg_pdf = problem_package.parse_package_zip(pdf_zip)
        self.assertEqual(pkg_pdf.description, "Given two integers, compute their sum.")
        self.assertEqual(pkg_pdf.input_spec, "Two integers a and b.")
        self.assertEqual(pkg_pdf.output_spec, "Print a + b.")
        self.assertTrue(any("PDF" in w for w in pkg_pdf.warnings))


class ContestStructureAndMetadataTests(_TempDBTestCase):
    def test_contest_root_problems_yaml_ordering_and_fallbacks(self) -> None:
        problems_yaml = (
            "- id: zeta\n"
            "  label: A\n"
            "  name:\n"
            "    en: Zeta Problem\n"
            "    ko: 제타 문제\n"
            "  rgb: '#ff0000'\n"
            "  time_limit: 3.5\n"
            "- id: alpha\n"
            "  label: B\n"
            "  name: Alpha Fallback\n"
            "  rgb: '#00ff00'\n"
            "  time_limit: 2.0\n"
        )
        contest_yaml = (
            "id: nwerc2025\n"
            "formal_name: Northwestern Europe Regional Contest 2025\n"
            "short_name: NWERC 2025\n"
        )
        entries: dict[str, bytes | str] = {
            "problems.yaml": problems_yaml,
            "contest.yaml": contest_yaml,
        }
        # zeta has NO name and NO time_limit in problem.yaml -> must inherit from problems.yaml
        entries.update(
            _prefixed(
                "zeta",
                _basic_problem_files(yaml_text="limits:\n  memory: 1024\n", statement_md="Body without heading"),
            )
        )
        # alpha HAS its own name and timelimit in domjudge-problem.ini -> overrides problems.yaml
        entries.update(
            _prefixed(
                "alpha",
                _basic_problem_files(
                    yaml_text="name: Alpha Own Name\n",
                    ini_text="timelimit = 4.0\n",
                ),
            )
        )
        raw_zip = _make_zip(entries)
        self.assertTrue(problem_package.is_contest_package_zip(raw_zip))

        parsed = problem_package.parse_contest_zip(raw_zip)
        self.assertEqual(parsed.contest_name, "Northwestern Europe Regional Contest 2025")
        self.assertEqual(len(parsed.problems), 2)
        self.assertEqual(len(parsed.failed), 0)

        p_a, p_b = parsed.problems
        self.assertEqual((p_a.problem_key, p_a.label, p_a.rgb), ("zeta", "A", "#ff0000"))
        self.assertEqual(p_a.title, "제타 문제")
        self.assertEqual(p_a.time_limit_ms, 3500)
        self.assertEqual(p_a.memory_limit_mb, 1024)
        self.assertEqual(p_a.source, "Northwestern Europe Regional Contest 2025 (A)")

        self.assertEqual((p_b.problem_key, p_b.label, p_b.rgb), ("alpha", "B", "#00ff00"))
        self.assertEqual(p_b.title, "Alpha Own Name")
        self.assertEqual(p_b.time_limit_ms, 4000)
        self.assertEqual(p_b.source, "Northwestern Europe Regional Contest 2025 (B)")

    def test_wrapper_dir_and_problems_subdir(self) -> None:
        entries: dict[str, bytes | str] = {
            "nwerc2025/problems.yaml": "- id: arcadecrane\n  label: A\n- id: bisectingbargain\n  label: B\n",
        }
        entries.update(_prefixed("nwerc2025/problems/arcadecrane", _basic_problem_files(yaml_text="name: Arcade Crane\n")))
        entries.update(
            _prefixed("nwerc2025/problems/bisectingbargain", _basic_problem_files(yaml_text="name: Bisecting Bargain\n"))
        )
        raw_zip = _make_zip(entries)
        self.assertTrue(problem_package.is_contest_package_zip(raw_zip))

        parsed = problem_package.parse_contest_zip(raw_zip)
        self.assertEqual([p.title for p in parsed.problems], ["Arcade Crane", "Bisecting Bargain"])
        self.assertEqual(parsed.problems[0].source, "NWERC 2025 (A)")
        self.assertEqual(parsed.problems[1].source, "NWERC 2025 (B)")

    def test_nested_zip_problems_and_natural_sorting_without_problems_yaml(self) -> None:
        z1 = _make_zip(_basic_problem_files(yaml_text="name: Problem One\n"))
        z2 = _make_zip(_prefixed("inner_dir", _basic_problem_files(yaml_text="name: Problem Two\n")))
        z10 = _make_zip(_basic_problem_files(yaml_text="name: Problem Ten\n"))
        raw_zip = _make_zip(
            {
                "nwerc2025/prob10.zip": z10,
                "nwerc2025/prob2.zip": z2,
                "nwerc2025/prob1.zip": z1,
            }
        )
        self.assertTrue(problem_package.is_contest_package_zip(raw_zip))

        parsed = problem_package.parse_contest_zip(raw_zip)
        self.assertEqual([p.title for p in parsed.problems], ["Problem One", "Problem Two", "Problem Ten"])
        self.assertEqual(parsed.problems[0].source, "NWERC 2025")

    def test_nested_zip_with_problems_yaml_skips_non_problem_archive_and_reports_missing(self) -> None:
        z_a = _make_zip(_basic_problem_files(yaml_text="name: Arcade Crane\n"))
        slides_zip = _make_zip({"slides.pdf": b"%PDF-1.4\n"})
        raw_zip = _make_zip(
            {
                "nwerc2025/problems.yaml": (
                    "- id: arcadecrane\n  label: A\n  time_limit: 2.5\n"
                    "- id: missingprob\n  label: B\n"
                ),
                "nwerc2025/problems/arcadecrane.zip": z_a,
                "nwerc2025/slides.zip": slides_zip,
            }
        )
        self.assertTrue(problem_package.is_contest_package_zip(raw_zip))
        parsed = problem_package.parse_contest_zip(raw_zip)
        self.assertEqual(len(parsed.problems), 1)
        self.assertEqual(parsed.problems[0].title, "Arcade Crane")
        self.assertEqual(parsed.problems[0].time_limit_ms, 2500)
        self.assertEqual(parsed.problems[0].source, "NWERC 2025 (A)")
        self.assertEqual(len(parsed.failed), 1)
        self.assertEqual((parsed.failed[0].id, parsed.failed[0].label), ("missingprob", "B"))

    def test_contest_limits_allow_more_files_than_single_problem_limit(self) -> None:
        entries: dict[str, bytes | str] = {
            "problems.yaml": "- id: p1\n  label: A\n- id: p2\n  label: B\n",
        }
        entries.update(_prefixed("p1", _basic_problem_files(yaml_text="name: P1\n")))
        entries.update(_prefixed("p2", _basic_problem_files(yaml_text="name: P2\n")))
        raw_zip = _make_zip(entries)

        with mock.patch.object(config, "MAX_ZIP_FILES", 5), mock.patch.object(config, "MAX_CONTEST_ZIP_FILES", 50):
            # Contest parser uses MAX_CONTEST_ZIP_FILES, so >5 files succeeds
            res = problem_package.import_contest_package(self.conn, raw_zip)
            self.assertEqual(len(res["imported"]), 2)
            self.assertEqual(len(res["failed"]), 0)

            # Single-problem parser still enforces MAX_ZIP_FILES
            single_zip = _make_zip(_basic_problem_files())
            with self.assertRaises(problem_package.PackageImportError):
                problem_package.parse_package_zip(single_zip)


class SourceResolutionTests(unittest.TestCase):
    def _build_contest_zip(
        self,
        problem_yaml: str,
        *,
        contest_yaml: str | None = None,
        contest_ini: str | None = None,
        wrapper: str = "",
        label: str = "A",
    ) -> bytes:
        prefix = (wrapper.rstrip("/") + "/") if wrapper else ""
        entries: dict[str, bytes | str] = {
            f"{prefix}problems.yaml": f"- id: prob\n  label: {label}\n",
        }
        if contest_yaml is not None:
            entries[f"{prefix}contest.yaml"] = contest_yaml
        if contest_ini is not None:
            entries[f"{prefix}contest.ini"] = contest_ini
        entries.update(_prefixed(f"{prefix}prob", _basic_problem_files(yaml_text=problem_yaml)))
        return _make_zip(entries)

    def test_source_priority_override_first_and_label_dedup(self) -> None:
        raw_zip = self._build_contest_zip(
            "name: P\nsource: Individual Source\nlicense: cc by-sa\nsource_url: https://2025.nwerc.eu\n",
            contest_yaml="name: Contest YAML Name\n",
            label="A",
        )
        parsed = problem_package.parse_contest_zip(raw_zip, source_override="NWERC 2025")
        pkg = parsed.problems[0]
        self.assertEqual(pkg.source, "NWERC 2025 (A) (CC BY-SA)")
        self.assertEqual(pkg.license, "CC BY-SA")
        self.assertEqual(pkg.source_url, "https://2025.nwerc.eu")

        # Deduplication: already contains label -> must NOT append "(A)" again
        for override in ("NWERC 2025 - Problem A", "NWERC 2025 - A", "NWERC 2025 (A)", "NWERC 2025 A번"):
            parsed_dup = problem_package.parse_contest_zip(raw_zip, source_override=override)
            self.assertEqual(parsed_dup.problems[0].source, f"{override} (CC BY-SA)")

        # False-positive guard: "Regional" contains 'a', MUST still append "(A)"
        parsed_reg = problem_package.parse_contest_zip(
            raw_zip, source_override="Northwestern Europe Regional Contest 2025"
        )
        self.assertEqual(
            parsed_reg.problems[0].source,
            "Northwestern Europe Regional Contest 2025 (A) (CC BY-SA)",
        )

    def test_source_priority_problem_yaml_over_contest_yaml(self) -> None:
        # Both legacy string source and ICPC 2023-07 list-of-dicts source
        raw_zip = self._build_contest_zip(
            "name: P\nsource:\n  - name: Custom Regional 2025\n    url: https://example.org/r2025\nlicense: mit\n",
            contest_yaml="name: Contest YAML Name\n",
            label="B",
        )
        parsed = problem_package.parse_contest_zip(raw_zip)
        pkg = parsed.problems[0]
        # Problem-level source also receives contest label "(B)" and formatted license
        self.assertEqual(pkg.source, "Custom Regional 2025 (B) (MIT)")
        self.assertEqual(pkg.source_url, "https://example.org/r2025")

    def test_source_priority_contest_yaml_and_ini(self) -> None:
        raw_zip = self._build_contest_zip(
            "name: P\nrights_owner: Jury\nlicense: cc by-sa\n",
            contest_yaml="formal_name: Northwestern Europe Regional Contest 2025\nshort_name: NWERC 2025\n",
            label="C",
        )
        parsed = problem_package.parse_contest_zip(raw_zip)
        self.assertEqual(parsed.problems[0].source, "Northwestern Europe Regional Contest 2025 (C) (CC BY-SA)")

        raw_ini_zip = self._build_contest_zip(
            "name: P\n",
            contest_ini="name = BAPC 2025\n",
            label="D",
        )
        parsed_ini = problem_package.parse_contest_zip(raw_ini_zip)
        self.assertEqual(parsed_ini.problems[0].source, "BAPC 2025 (D)")

    def test_source_priority_rights_owner_and_author(self) -> None:
        raw_zip_owner = self._build_contest_zip(
            "name: P\nrights_owner: NWERC Jury\nauthor: Alice\n",
            wrapper="nwerc2025",
            label="A",
        )
        self.assertEqual(problem_package.parse_contest_zip(raw_zip_owner).problems[0].source, "NWERC Jury (A)")

        # Special ICPC sentinel: rights_owner: author -> falls through to author/credits
        raw_zip_author = self._build_contest_zip(
            "name: P\nrights_owner: author\ncredits:\n  authors:\n    - Alice\n    - Bob\n",
            wrapper="nwerc2025",
            label="A",
        )
        self.assertEqual(problem_package.parse_contest_zip(raw_zip_author).problems[0].source, "Alice, Bob (A)")

    def test_source_priority_inferred_from_wrapper_or_filename(self) -> None:
        raw_zip_wrap = self._build_contest_zip("name: P\nlicense: unknown\n", wrapper="nwerc2025", label="A")
        self.assertEqual(
            problem_package.parse_contest_zip(raw_zip_wrap).problems[0].source,
            "NWERC 2025 (A)",
        )

        # No wrapper -> infer from uploaded ZIP filename
        raw_zip_flat = self._build_contest_zip("name: P\n", wrapper="", label="B")
        self.assertEqual(
            problem_package.parse_contest_zip(raw_zip_flat, filename="nwerc2025.zip").problems[0].source,
            "NWERC 2025 (B)",
        )


class PartialFailureAndRollbackTests(_TempDBTestCase):
    def _build_mixed_contest(self) -> bytes:
        entries: dict[str, bytes | str] = {
            "contest.yaml": "name: NWERC 2025\n",
            "problems.yaml": (
                "- id: good_a\n  label: A\n  time_limit: 2.0\n"
                "- id: interactive_b\n  label: B\n"
                "- id: spj_c\n  label: C\n"
                "- id: binval_d\n  label: D\n"
                "- id: good_e\n  label: E\n"
            ),
        }
        entries.update(_prefixed("good_a", _basic_problem_files(yaml_text="name: Good A\n")))
        entries.update(
            _prefixed("interactive_b", _basic_problem_files(yaml_text="name: Interactive B\nvalidation: custom interactive\n"))
        )
        entries.update(
            _prefixed(
                "spj_c",
                _basic_problem_files(
                    yaml_text="name: SPJ C\nvalidation: custom\n",
                    extra={"output_validators/check.py": "#!/usr/bin/env python3\nimport sys\nsys.exit(42)\n"},
                ),
            )
        )
        entries.update(
            _prefixed(
                "binval_d",
                _basic_problem_files(
                    yaml_text="name: Binary Val D\nvalidation: custom\n",
                    extra={"output_validators/checker": b"\x7fELF\x00binary"},
                ),
            )
        )
        entries.update(_prefixed("good_e", _basic_problem_files(yaml_text="name: Good E\n")))
        return _make_zip(entries)

    def test_partial_failure_keeps_valid_and_rolls_back_failed_db_problem(self) -> None:
        raw_zip = self._build_mixed_contest()

        # Also simulate a DB/file failure specifically on good_e (after its first testcase file is written)
        orig_add_tc = testcases.add_testcase
        seen_e_pids: list[int] = []

        def flaky_add_tc(conn, pid, inp, out, is_sample=False, rank=None):
            row = conn.get(Problem, pid)
            if row and row.title == "Good E":
                seen_e_pids.append(pid)
                if not is_sample:
                    # First sample testcase was already written to disk; now fail on secret testcase!
                    raise RuntimeError("simulated disk error on Good E")
            return orig_add_tc(conn, pid, inp, out, is_sample=is_sample, rank=rank)

        with mock.patch.object(testcases, "add_testcase", side_effect=flaky_add_tc):
            res = problem_package.import_contest_package(self.conn, raw_zip, stop_on_error=False)

        # A and C succeeded; B (interactive), D (binary validator), E (simulated DB failure) failed
        self.assertEqual([item["id"] for item in res["imported"]], ["good_a", "spj_c"])
        self.assertEqual([item["label"] for item in res["imported"]], ["A", "C"])
        self.assertEqual(
            [(f["id"], f["label"]) for f in res["failed"]],
            [("interactive_b", "B"), ("binval_d", "D"), ("good_e", "E")],
        )
        self.assertEqual(res["failed"][0]["stage"], "스페셜 저지 파싱")
        self.assertEqual(res["failed"][1]["stage"], "스페셜 저지 파싱")
        self.assertEqual(res["failed"][2]["stage"], "DB 저장 및 DOMjudge 동기화")

        # Verify Good E was rolled back in DB AND its testcase directory on disk was cleaned up
        self.assertTrue(seen_e_pids)
        failed_e_pid = seen_e_pids[0]
        self.assertIsNone(self.conn.get(Problem, failed_e_pid))
        self.assertFalse((config.TESTCASE_DIR / str(failed_e_pid)).exists())

        # Verify Good A and SPJ C remain committed in DB, on disk, and in judgehost executable store
        rows = list(self.conn.scalars(select(Problem).order_by(Problem.id)))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].title, "Good A")
        self.assertEqual(rows[0].source, "NWERC 2025 (A)")
        self.assertTrue((config.TESTCASE_DIR / str(rows[0].id)).exists())

        self.assertEqual(rows[1].title, "SPJ C")
        self.assertEqual(rows[1].is_special_judge, 1)
        spj_cid = executables.problem_compare_id(rows[1].id)
        self.assertIsNotNone(executables.get_files(spj_cid, conn=self.conn))
        self.assertIsNotNone(executables.get_immutable_hash(spj_cid, conn=self.conn))

    def test_stop_on_error_true_leaves_no_partial_state(self) -> None:
        raw_zip = self._build_mixed_contest()
        with self.assertRaises(problem_package.PackageImportError):
            problem_package.import_contest_package(self.conn, raw_zip, stop_on_error=True)
        cnt = self.conn.scalar(select(func.count(Problem.id)))
        self.assertEqual(cnt, 0)

    def test_stop_on_error_true_rolls_back_previous_problems_on_db_error(self) -> None:
        entries: dict[str, bytes | str] = {
            "problems.yaml": "- id: p1\n  label: A\n- id: p2\n  label: B\n",
        }
        entries.update(_prefixed("p1", _basic_problem_files(yaml_text="name: P1\n")))
        entries.update(_prefixed("p2", _basic_problem_files(yaml_text="name: P2\n")))
        raw_zip = _make_zip(entries)

        orig_add_tc = testcases.add_testcase

        def fail_on_p2(conn, pid, inp, out, is_sample=False, rank=None):
            row = conn.get(Problem, pid)
            if row and row.title == "P2":
                raise RuntimeError("boom on P2")
            return orig_add_tc(conn, pid, inp, out, is_sample=is_sample, rank=rank)

        with mock.patch.object(testcases, "add_testcase", side_effect=fail_on_p2):
            with self.assertRaises(problem_package.PackageImportError):
                problem_package.import_contest_package(self.conn, raw_zip, stop_on_error=True)

        self.assertEqual(self.conn.scalar(select(func.count(Problem.id))), 0)
        self.assertEqual(list(config.TESTCASE_DIR.iterdir()), [])

    def test_icpc_2023_interactive_and_multipass_supported(self) -> None:
        inter_files: dict[str, bytes | str] = {
            "problem.yaml": "name: Guess Number\ntype: interactive\n",
            "statement/problem.md": "# Guess Number\n\nGuess the secret.\n",
            "output_validator/interactor.py": "#!/usr/bin/env python3\nimport sys\nsys.exit(42)\n",
            "data/sample/1.in": "42\n",
            "data/sample/1.interaction": "<1 100\n>? 42\n<=\n",
            "data/secret/1.in": "77\n",
        }
        inter_mp_files = _basic_problem_files(
            yaml_text="name: InterMP\ntype: interactive multi-pass\nlimits:\n  validation_passes: 2\n",
            extra={
                "output_validator/interactor.py": "#!/usr/bin/env python3\nimport sys\nsys.exit(42)\n",
            },
        )
        mp_files = _basic_problem_files(
            yaml_text="name: MultiPass\ntype: multi-pass\nlimits:\n  validation_passes: 3\n",
            extra={
                "output_validator/validator.py": "#!/usr/bin/env python3\nimport sys\nsys.exit(42)\n",
                "data/sample/1.interaction": "<1\n>2\n---\n<2\n>1\n",
            },
        )
        raw_zip = _make_zip(
            {
                "problems.yaml": (
                    "- id: inter\n  label: A\n"
                    "- id: inter_mp\n  label: B\n"
                    "- id: mp\n  label: C\n"
                    "- id: inter_noval\n  label: D\n"
                    "- id: mp_noval\n  label: E\n"
                ),
                **_prefixed("inter", inter_files),
                **_prefixed("inter_mp", inter_mp_files),
                **_prefixed("mp", mp_files),
                **_prefixed("inter_noval", _basic_problem_files(yaml_text="name: NoValInter\ntype: interactive\n")),
                **_prefixed("mp_noval", _basic_problem_files(yaml_text="name: NoValMP\ntype: multi-pass\n")),
            }
        )
        res = problem_package.import_contest_package(self.conn, raw_zip)
        self.assertEqual([x["id"] for x in res["imported"]], ["inter", "inter_mp", "mp"])
        self.assertEqual([x["id"] for x in res["failed"]], ["inter_noval", "mp_noval"])
        self.assertEqual(res["failed"][0]["stage"], "스페셜 저지 파싱")
        self.assertEqual(res["failed"][1]["stage"], "스페셜 저지 파싱")

        # 1) Interactive problem (with .in-only testcases and .interaction hint)
        inter_pid = res["imported"][0]["problem_id"]
        self.assertTrue(res["imported"][0]["is_interactive"])
        self.assertEqual(res["imported"][0]["pass_limit"], 1)
        self.assertEqual(res["imported"][0]["sample_count"], 1)
        self.assertEqual(res["imported"][0]["secret_count"], 1)
        inter_row = self.conn.get(Problem, inter_pid)
        assert inter_row is not None
        self.assertEqual(inter_row.is_interactive, 1)
        self.assertEqual(inter_row.pass_limit, 1)
        self.assertIn("[채점기 → 제출] 1 100", inter_row.hint)
        self.assertIn("[제출 → 채점기] ? 42", inter_row.hint)

        # 2) Interactive multi-pass problem
        imp_pid = res["imported"][1]["problem_id"]
        self.assertTrue(res["imported"][1]["is_interactive"])
        self.assertEqual(res["imported"][1]["pass_limit"], 2)

        # 3) Multi-pass problem
        mp_pid = res["imported"][2]["problem_id"]
        self.assertFalse(res["imported"][2]["is_interactive"])
        self.assertEqual(res["imported"][2]["pass_limit"], 3)
        mp_row = self.conn.get(Problem, mp_pid)
        assert mp_row is not None
        self.assertEqual(mp_row.pass_limit, 3)
        self.assertIn("Pass 1", mp_row.hint)
        self.assertIn("Pass 2", mp_row.hint)

        # Verify judgehost_api.fetch_work emits combined_run_compare=True & run_p{id} for interactive,
        # and pass_limit=3 & compare_p{id} for multi-pass
        with db.transaction(self.conn):
            u = User(username="alice", password_hash="x", is_admin=0, created_at=db.now())
            self.conn.add(u)
            self.conn.flush()
            uid = u.id
            for pid in (inter_pid, imp_pid, mp_pid):
                self.conn.add(
                    Submission(
                        problem_id=pid,
                        user_id=uid,
                        language="python3",
                        source="print(1)",
                        code_length=8,
                        result="PD",
                        submitted_at=db.now(),
                    )
                )

        def _fetch():
            req = Request(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "http",
                    "path": "/api/v4/judgehosts/fetch-work",
                    "raw_path": b"/api/v4/judgehosts/fetch-work",
                    "query_string": b"hostname=jh-test",
                    "headers": [],
                }
            )
            return asyncio.run(jh_routes.fetch_work(req, self.conn))

        # Interactive task
        t_inter = _fetch()
        self.assertEqual(len(t_inter), 2)
        self.assertEqual(t_inter[0]["run_script_id"], f"run_p{inter_pid}_python3")
        self.assertIsNone(t_inter[0]["compare_script_id"])
        self.assertTrue(json.loads(t_inter[0]["run_config"])["combined_run_compare"])
        self.assertTrue(json.loads(t_inter[0]["compare_config"])["combined_run_compare"])
        self.assertIsNotNone(json.loads(t_inter[0]["run_config"])["hash"])
        self.assertIsNotNone(executables.get_files(f"run_p{inter_pid}", conn=self.conn))
        self.assertIsNotNone(executables.get_files(f"run_p{inter_pid}_python3", conn=self.conn))

        # Interactive multi-pass task
        t_imp = _fetch()
        self.assertEqual(t_imp[0]["run_script_id"], f"run_p{imp_pid}_python3")
        self.assertEqual(json.loads(t_imp[0]["run_config"])["pass_limit"], 2)
        self.assertTrue(json.loads(t_imp[0]["compare_config"])["combined_run_compare"])

        # Multi-pass task
        t_mp = _fetch()
        self.assertEqual(t_mp[0]["run_script_id"], "run")
        self.assertEqual(t_mp[0]["compare_script_id"], f"compare_p{mp_pid}_python3")
        self.assertEqual(json.loads(t_mp[0]["run_config"])["pass_limit"], 3)
        self.assertFalse(json.loads(t_mp[0]["compare_config"])["combined_run_compare"])

    def test_bapctools_nwerc_latex_macros_images_samples_and_assets_route(self) -> None:
        tex = (
            "\\problemname{}\n\n"
            "\\illustration{0.3}{photo.jpg}{\n"
            "    CC BY-SA 4.0 by blaze\\_rob on \\href{https://example.org/File:D\\%C3\\%BClmen_--_2013.jpg}{Wikimedia Commons}%\n"
            "    \\vspace{-5mm}% comment\n"
            "}\n\n"
            "\\newcommand{\\maxn}{5 \\cdot 10^5}\n"
            "\\newcommand{\\nameA}{Jonathan}\n\n"
            "This year, \\nameA~built a machine (see Figure~\\ref{fig:sample}).\n"
            "% comment line should not split paragraph\n"
            "It handles colors -- red, green, blue.\n\n"
            "\\begin{figure}[h]\n"
            "  \\centering\n"
            "  \\includegraphics[width=10cm]{diagram}\n"
            "  \\caption{Sample diagram with $45$ units.}\n"
            "  \\label{fig:sample}\n"
            "\\end{figure}\n\n"
            "\\begin{Input}\n"
            "    The input consists of:\n"
            "    \\begin{itemize}\n"
            "        \\item One line with $n$ ($1 \\le n \\le \\maxn$, $a \\neq\n"
            "            b$).\n"
            "        \\item Characters `\\texttt r', `\\texttt{K}', `\\texttt{\\#}'.\\footnote{Foot note.}\n"
            "        \\begin{itemize}\n"
            "            \\item Nested item.\n"
            "        \\end{itemize}\n"
            "    \\end{itemize}\n"
            "    Extra paragraph after list.\n"
            "\\end{Input}\n\n"
            "\\begin{Output}\n"
            "    Output ``\\texttt{yes}''.\n\n"
            "    Second indented paragraph.\n"
            "\\end{Output}\n\n"
            "\\nextsample\n\n"
            "\\nextsample\n"
            "Sample 2 explanation.\n"
        )
        fake_jpg = b"\xff\xd8\xff\xe0dummyjpg"
        fake_svg = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"
        raw_zip = _make_zip(
            {
                "problem.yaml": "problem_format_version: 2025-09\ntype: pass-fail\nname:\n  en: Fancy Problem\n",
                "statement/problem.en.tex": tex,
                "statement/photo.jpg": fake_jpg,
                "statement/diagram.svg": fake_svg,
                "statement/diagram.pdf": b"%PDF-1.4 dummy",
                "data/sample/1.in": "1\n",
                "data/sample/1.ans": "yes\n",
            }
        )
        res = problem_package.import_package(self.conn, raw_zip, is_public=True)
        pid = res["problem_id"]
        row = self.conn.get(Problem, pid)
        assert row is not None

        # Macros expanded and stripped; illustration/figure resolved to real asset URLs (preferring .svg over .pdf)
        self.assertNotIn("\\newcommand", row.description)
        self.assertNotIn("\\illustration", row.description)
        self.assertIn(f"/problems/{pid}/assets/photo.jpg", row.description)
        self.assertIn(f"/problems/{pid}/assets/diagram.svg", row.description)
        self.assertIn("https://example.org/File:D%C3%BClmen_--_2013.jpg", row.description)
        self.assertIn("Jonathan built a machine (see Figure 1).", row.description)
        self.assertIn("colors – red, green, blue.", row.description)

        # Input: macros expanded, inline math unwrapped, quotes/texttt fixed, footnote cleaned, nested list
        self.assertIn("$1 \\le n \\le 5 \\cdot 10^5$", row.input_spec)
        self.assertIn("$a \\neq b$", row.input_spec)
        self.assertIn("`r`, `K`, `#`", row.input_spec)
        self.assertIn("*(참고: Foot note.)*", row.input_spec)
        self.assertIn("    - Nested item.", row.input_spec)

        # Output: no indented <pre><code>, no \nextsample leak
        self.assertNotIn("\\nextsample", row.output_spec)
        out_html = markdown_render.render_markdown(row.output_spec)
        self.assertNotIn("<pre>", out_html)
        in_html = markdown_render.render_markdown(row.input_spec)
        self.assertIn("<ul>", in_html)
        self.assertNotIn("<pre>", in_html)

        # Post-output \nextsample note routed to hint under Sample 2
        self.assertIn("### 예제 2 설명", row.hint)
        self.assertIn("Sample 2 explanation.", row.hint)

        # Asset files saved on disk and served safely via route
        self.assertTrue((config.ASSETS_DIR / str(pid) / "photo.jpg").is_file())
        self.assertTrue((config.ASSETS_DIR / str(pid) / "diagram.svg").is_file())
        req = Request(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": f"/problems/{pid}/assets/diagram.svg",
                "raw_path": f"/problems/{pid}/assets/diagram.svg".encode(),
                "query_string": b"",
                "headers": [],
                "session": {},
            }
        )
        asset_resp = web_routes.problem_asset(req, pid, "diagram.svg", self.conn)
        self.assertEqual(asset_resp.status_code, 200)
        self.assertEqual(asset_resp.media_type, "image/svg+xml")
        self.assertEqual(asset_resp.headers.get("content-security-policy"), "sandbox")
        self.assertEqual(asset_resp.body, fake_svg)

        # Cleanup on delete
        assets.delete_problem_assets(pid)
        self.assertFalse((config.ASSETS_DIR / str(pid)).exists())

    def test_pdf_statement_viewer_import_toggle_and_serving(self) -> None:
        fake_pdf = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
        raw_zip = _make_zip(
            {
                "problem.yaml": "name: PDF + TeX Prob\n",
                "statement/problem.en.tex": "Solve the puzzle.\n\\begin{Input}\nOne integer $n$.\n\\end{Input}\n\\begin{Output}\nPrint answer.\n\\end{Output}\n",
                "statement/problem.en.pdf": fake_pdf,
                "data/sample/1.in": "5\n",
                "data/sample/1.ans": "10\n",
            }
        )
        res = problem_package.import_package(self.conn, raw_zip, is_public=True, prefer_pdf=True)
        pid = res["problem_id"]
        self.assertTrue(res["has_pdf"])
        self.assertTrue(res["prefer_pdf"])

        row = self.conn.get(Problem, pid)
        assert row is not None
        self.assertEqual(row.statement_pdf, "problem.en.pdf")
        self.assertEqual(row.prefer_pdf, 1)

        def _req(path: str, qs: str = "") -> Request:
            return Request(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode(),
                    "query_string": qs.encode(),
                    "headers": [],
                    "session": {},
                }
            )

        # Default view -> PDF.js viewer shown + toggle link to Markdown
        resp_pdf_view = web_routes.problem_detail(_req(f"/problems/{pid}"), pid, view="", conn=self.conn)
        body_pdf = resp_pdf_view.body.decode("utf-8")
        self.assertIn("data-pdf-viewer", body_pdf)
        self.assertIn(f"/problems/{pid}/statement.pdf", body_pdf)
        self.assertIn("pdf.min.mjs", body_pdf)
        self.assertIn(f"/problems/{pid}?view=md", body_pdf)

        # Toggle to Markdown view -> Markdown shown + link back to PDF
        resp_md_view = web_routes.problem_detail(_req(f"/problems/{pid}", "view=md"), pid, view="md", conn=self.conn)
        body_md = resp_md_view.body.decode("utf-8")
        self.assertNotIn("data-pdf-viewer", body_md)
        self.assertIn("Solve the puzzle.", body_md)
        self.assertIn(f"/problems/{pid}?view=pdf", body_md)

        # PDF serving endpoint (inline & download)
        pdf_resp = web_routes.problem_statement_pdf(_req(f"/problems/{pid}/statement.pdf"), pid, download=0, conn=self.conn)
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp.media_type, "application/pdf")
        self.assertEqual(pdf_resp.headers.get("x-frame-options"), "SAMEORIGIN")
        self.assertIn("inline;", pdf_resp.headers.get("content-disposition", ""))
        self.assertEqual(pdf_resp.body, fake_pdf)

        dl_resp = web_routes.problem_statement_pdf(_req(f"/problems/{pid}/statement.pdf", "download=1"), pid, download=1, conn=self.conn)
        self.assertIn("attachment;", dl_resp.headers.get("content-disposition", ""))

        # Private problem PDF must not be accessible to anonymous users
        with db.transaction(self.conn):
            p_priv = self.conn.get(Problem, pid)
            assert p_priv is not None
            p_priv.is_public = 0
        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as ctx:
            web_routes.problem_statement_pdf(_req(f"/problems/{pid}/statement.pdf"), pid, download=0, conn=self.conn)
        self.assertEqual(ctx.exception.status_code, 404)

    def test_kattis_2arg_illustration_slide_skip_and_figure_pdf_not_statement(self) -> None:
        tex = (
            "\\problemname{Instagraph}\n\n"
            "\\illustration{0.25}{logo.png}\n\n"
            "Main body.\n\n"
            "\\begin{Input}\nOne integer $n$.\n\\end{Input}\n\n"
            "\\begin{Output}\nPrint answer.\n\\end{Output}\n\n"
            "\\subsection*{Explanation of Sample 1}\nSample details.\n"
        )
        raw_zip = _make_zip(
            {
                "problem.yaml": "name: Instagraph\n",
                "problem_statement/problem-slide.en.tex": "\\problemname{Slide Only}\nShort slide.\n",
                "problem_statement/problem.en.tex": tex,
                "problem_statement/logo.png": b"\x89PNG\r\n\x1a\nfake",
                "problem_statement/signs.pdf": b"%PDF-1.4\n%%EOF\n",
                "data/sample/1.in": "1\n",
                "data/sample/1.ans": "1\n",
            }
        )
        res = problem_package.import_package(self.conn, raw_zip, is_public=True, prefer_pdf=True)
        pid = res["problem_id"]
        # Figure PDF (signs.pdf) must NOT be treated as statement_pdf
        self.assertFalse(res["has_pdf"])
        self.assertFalse(res["prefer_pdf"])
        row = self.conn.get(Problem, pid)
        assert row is not None
        self.assertEqual(row.statement_pdf, "")
        # problem.en.tex must beat problem-slide.en.tex
        self.assertIn("Main body.", row.description)
        self.assertNotIn("Short slide.", row.description)
        # 2-arg \illustration must resolve cleanly without leaking LaTeX
        self.assertNotIn("\\illustration", row.description)
        self.assertIn(f"/problems/{pid}/assets/logo.png", row.description)
        # \subsection* in post-Output hint must convert to Markdown heading
        self.assertIn("#### Explanation of Sample 1", row.hint)
        self.assertNotIn("\\subsection", row.hint)

    def test_problem_author_links_profile_and_hides_when_empty(self) -> None:
        ts = db.now()
        with db.transaction(self.conn):
            self.conn.add_all([
                User(username="Sinoka", password_hash="x", is_admin=0, created_at=ts),
                User(username="OtherUser", password_hash="x", is_admin=0, created_at=ts),
                Problem(
                    id=2001, title="No Author Prob", source="", author="", description="desc",
                    input_spec="in", output_spec="out", hint="", time_limit_ms=1000, memory_limit_mb=256,
                    is_public=1, created_at=ts, updated_at=ts,
                ),
                Problem(
                    id=2002, title="With Author Prob", source="", author="sinoka, GuestSetter", description="desc",
                    input_spec="in", output_spec="out", hint="", time_limit_ms=1000, memory_limit_mb=256,
                    is_public=1, created_at=ts, updated_at=ts,
                ),
            ])

        def _req(path: str) -> Request:
            return Request(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode(),
                    "query_string": b"",
                    "headers": [],
                    "session": {},
                }
            )

        # Empty author -> "출제자" section is completely hidden
        resp_empty = web_routes.problem_detail(_req("/problems/2001"), 2001, conn=self.conn)
        body_empty = resp_empty.body.decode("utf-8")
        self.assertNotIn("<h2>출제자</h2>", body_empty)

        # Existing user (case-insensitive) gets canonical profile link; non-existing user is plain text
        resp_auth = web_routes.problem_detail(_req("/problems/2002"), 2002, conn=self.conn)
        body_auth = resp_auth.body.decode("utf-8")
        self.assertIn("<h2>출제자</h2>", body_auth)
        self.assertIn('<a href="/users/Sinoka">Sinoka</a>', body_auth)
        self.assertIn("GuestSetter", body_auth)
        self.assertNotIn('/users/GuestSetter', body_auth)

        # Author's profile shows "출제한 문제", while user with no authored problems hides it
        prof_sinoka = web_routes.user_profile(_req("/users/Sinoka"), "Sinoka", conn=self.conn).body.decode("utf-8")
        self.assertIn("<h2>출제한 문제</h2>", prof_sinoka)
        self.assertIn("/problems/2002", prof_sinoka)

        prof_other = web_routes.user_profile(_req("/users/OtherUser"), "OtherUser", conn=self.conn).body.decode("utf-8")
        self.assertNotIn("<h2>출제한 문제</h2>", prof_other)


class AdminImportRouteTests(_TempDBTestCase):
    def setUp(self) -> None:
        super().setUp()
        with db.transaction(self.conn):
            u = User(username="admin", password_hash="dummyhash", is_admin=1, created_at=db.now())
            self.conn.add(u)
            self.conn.flush()
            self.admin_id = u.id

    def _make_multipart_request(
        self,
        *,
        zip_bytes: bytes,
        filename: str,
        source: str = "",
        note: str = "",
        accept: str = "text/html",
    ) -> Request:
        boundary = "----OJOJTestBoundary12345"
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"category\"\r\n\r\nOFFICIAL\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"is_public\"\r\n\r\n1\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"source\"\r\n\r\n{source}\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"note\"\r\n\r\n{note}\r\n".encode(),
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="package"; filename="{filename}"\r\n'
                f"Content-Type: application/zip\r\n\r\n"
            ).encode()
            + zip_bytes
            + b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
        body = b"".join(parts)

        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/admin/problems/import",
            "raw_path": b"/admin/problems/import",
            "query_string": b"",
            "headers": [
                (b"content-type", f"multipart/form-data; boundary={boundary}".encode()),
                (b"accept", accept.encode()),
            ],
            "session": {
                "uid": self.admin_id,
                "pw_sig": security.password_fingerprint("dummyhash"),
                "csrf_token": "testtoken",
                "flashes": [],
            },
        }
        return Request(scope, receive)

    def test_route_auto_detects_contest_zip_json_and_html(self) -> None:
        entries: dict[str, bytes | str] = {
            "problems.yaml": "- id: p1\n  label: A\n- id: p2\n  label: B\n",
        }
        entries.update(_prefixed("p1", _basic_problem_files(yaml_text="name: First\nlicense: cc by-sa\n")))
        entries.update(
            _prefixed("p2", _basic_problem_files(yaml_text="name: Second\nvalidation: custom interactive\n"))
        )
        raw_zip = _make_zip(entries)

        # JSON response mode
        req_json = self._make_multipart_request(
            zip_bytes=raw_zip, filename="nwerc2025.zip", source="NWERC 2025", accept="application/json"
        )
        resp_json = asyncio.run(admin_routes.import_problem_package(req_json, self.conn))
        self.assertEqual(resp_json.status_code, 200)
        payload = json.loads(resp_json.body.decode("utf-8"))
        self.assertEqual(payload["mode"], "contest")
        self.assertEqual(len(payload["imported"]), 1)
        self.assertEqual(payload["imported"][0]["source"], "NWERC 2025 (A) (CC BY-SA)")
        self.assertEqual(len(payload["failed"]), 1)
        self.assertEqual(payload["failed"][0]["id"], "p2")

        # HTML response mode
        req_html = self._make_multipart_request(
            zip_bytes=raw_zip, filename="nwerc2025.zip", source="", accept="text/html"
        )
        resp_html = asyncio.run(admin_routes.import_problem_package(req_html, self.conn))
        self.assertEqual(resp_html.status_code, 200)
        html = resp_html.body.decode("utf-8")
        self.assertIn("NWERC 2025 (A) (CC BY-SA)", html)
        self.assertIn("validator", html)

    def test_route_single_problem_with_source_override_redirects(self) -> None:
        raw_zip = _make_zip(_basic_problem_files(yaml_text="name: Single Prob\n"))
        req = self._make_multipart_request(
            zip_bytes=raw_zip, filename="single.zip", source="My Override 2025", accept="text/html"
        )
        resp = asyncio.run(admin_routes.import_problem_package(req, self.conn))
        self.assertEqual(resp.status_code, 303)
        row = self.conn.scalar(select(Problem).order_by(Problem.id.desc()).limit(1))
        assert row is not None
        self.assertEqual(row.title, "Single Prob")
        self.assertEqual(row.source, "My Override 2025")

    def test_route_contest_and_single_common_note_override(self) -> None:
        common_note = "공통 노트: **표준 입출력**으로 제출하세요."
        entries: dict[str, bytes | str] = {
            "problems.yaml": "- id: p1\n  label: A\n- id: p2\n  label: B\n",
        }
        entries.update(_prefixed("p1", _basic_problem_files(yaml_text="name: P1\n")))
        entries.update(_prefixed("p2", _basic_problem_files(yaml_text="name: P2\n")))
        req = self._make_multipart_request(
            zip_bytes=_make_zip(entries),
            filename="ioi2024.zip",
            source="IOI 2024",
            note=common_note,
            accept="application/json",
        )
        resp = asyncio.run(admin_routes.import_problem_package(req, self.conn))
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(len(payload["imported"]), 2)
        for item in payload["imported"]:
            p = self.conn.get(Problem, item["problem_id"])
            assert p is not None
            self.assertEqual(p.note, common_note)

        # Single package with common note override
        req_single = self._make_multipart_request(
            zip_bytes=_make_zip(_basic_problem_files(yaml_text="name: Single Note Prob\n")),
            filename="single_note.zip",
            note="단일 문제 노트",
            accept="text/html",
        )
        resp_single = asyncio.run(admin_routes.import_problem_package(req_single, self.conn))
        self.assertEqual(resp_single.status_code, 303)
        latest = self.conn.scalar(select(Problem).order_by(Problem.id.desc()).limit(1))
        assert latest is not None
        self.assertEqual(latest.note, "단일 문제 노트")


if __name__ == "__main__":
    unittest.main()
