"""Compile / run commands for supported languages.

The server tells us which compile script to use (``compile_script`` / ``langid``
in the next-judging response). DOMjudge would download compile/run executables;
here they are built in to keep the judge dependency free.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Language:
    langid: str
    source_name: str
    compile_cmd: list[str]
    run_cmd: list[str]
    # Extra address-space allowance on top of the memory limit (interpreter overhead, etc.)
    as_slack_bytes: int = 64 * 1024 * 1024


def build_languages(python: str | None = None, gxx: str | None = None) -> dict[str, Language]:
    py = python or shutil.which("python3") or "python3"
    cxx = gxx or shutil.which("g++") or "g++"
    cat = shutil.which("cat") or "/bin/cat"
    check_py = (
        "import sys\n"
        "src = open(sys.argv[1], 'rb').read()\n"
        "compile(src, sys.argv[1], 'exec')\n"
    )
    return {
        "cpp17": Language(
            langid="cpp17",
            source_name="main.cpp",
            compile_cmd=[cxx, "-std=gnu++17", "-O2", "-pipe", "-DONLINE_JUDGE", "-o", "main", "main.cpp"],
            run_cmd=["./main"],
        ),
        "python3": Language(
            langid="python3",
            source_name="main.py",
            compile_cmd=[py, "-c", check_py, "main.py"],
            run_cmd=[py, "-B", "main.py"],
            as_slack_bytes=128 * 1024 * 1024,
        ),
        "text": Language(
            langid="text",
            source_name="main.txt",
            compile_cmd=[],
            run_cmd=[cat, "--", "main.txt"],
        ),
    }


def resolve_run_cmd(lang: Language, workdir: Path) -> list[str]:
    cmd = list(lang.run_cmd)
    if cmd and cmd[0].startswith("./"):
        cmd[0] = str(workdir / cmd[0][2:])
    return cmd
