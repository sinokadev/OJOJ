"""Built-in & per-problem DOMjudge executable archives (compile/run/compare) for domjudge/judgehost."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import sqlite3
import zipfile

CPP17_COMPILE = """#!/bin/sh
DEST="$1" ; shift
MEMLIMIT="$1" ; shift
exec g++ -x c++ -std=gnu++17 -Wall -O2 -static -pipe -DONLINE_JUDGE -DDOMJUDGE -o "$DEST" "$@"
"""

PYTHON3_COMPILE = """#!/bin/sh
DEST="$1" ; shift
MEMLIMIT="$1" ; shift
MAINSOURCE="$1"
python3 -m py_compile "$MAINSOURCE" || exit 1
cat > "$DEST" <<EOF
#!/bin/sh
exec python3 "\\$(dirname "\\$0")/$MAINSOURCE" "\\$@"
EOF
chmod a+x "$DEST"
exit 0
"""

DEFAULT_RUN = """#!/bin/sh
TESTIN="$1" ; shift
PROGRAMOUT="$1" ; shift
exec "$@" < "$TESTIN" > "$PROGRAMOUT"
"""

DEFAULT_COMPARE = """#!/usr/bin/env python3
import os
import sys

def norm(data: bytes):
    lines = [ln.rstrip(b" \\t\\r\\f\\v") for ln in data.split(b"\\n")]
    while lines and lines[-1] == b"":
        lines.pop()
    return lines

testin, testans, feedbackdir = sys.argv[1], sys.argv[2], sys.argv[3]
expected = norm(open(testans, "rb").read())
actual = norm(sys.stdin.buffer.read())

if expected == actual:
    sys.exit(42)

msg = "outputs differ"
for i in range(max(len(expected), len(actual))):
    e = expected[i] if i < len(expected) else None
    a = actual[i] if i < len(actual) else None
    if e != a:
        es = "<EOF>" if e is None else e[:200].decode("utf-8", "replace")
        as_ = "<EOF>" if a is None else a[:200].decode("utf-8", "replace")
        msg = f"line {i + 1}: expected '{es}', got '{as_}'"
        break

try:
    with open(os.path.join(feedbackdir, "judgemessage.txt"), "w", encoding="utf-8") as f:
        f.write(msg + "\\n")
except OSError:
    pass
sys.exit(43)
"""

CPP17_VALIDATOR_BUILD = """#!/bin/sh
set -e
cd "$(dirname "$0")"
if g++ -O2 -std=gnu++20 -Wall -pipe -static -o run validator.cpp 2>/dev/null; then
    exit 0
fi
if g++ -O2 -std=gnu++20 -Wall -pipe -o run validator.cpp 2>/dev/null; then
    exit 0
fi
if g++ -O2 -std=gnu++17 -Wall -pipe -static -o run validator.cpp 2>/dev/null; then
    exit 0
fi
exec g++ -O2 -std=gnu++17 -Wall -pipe -o run validator.cpp
"""

SCRIPTS: dict[str, str] = {
    "cpp17": CPP17_COMPILE,
    "python3": PYTHON3_COMPILE,
    "run": DEFAULT_RUN,
    "compare": DEFAULT_COMPARE,
}

_PROBLEM_EXEC_RE = re.compile(r"^(?:compare|run)_p(\d+)$")
_cache: dict[str, tuple[bytes, str]] = {}

ExecutableFile = tuple[str, bytes, bool]  # (filename, content_bytes, is_executable)


def problem_compare_id(problem_id: int) -> str:
    return f"compare_p{int(problem_id)}"


def problem_run_id(problem_id: int) -> str:
    return f"run_p{int(problem_id)}"


def _normalize_script(code: str, default_shebang: str) -> bytes:
    text = code.replace("\r\n", "\n").replace("\r", "\n")
    if not text.startswith("#!"):
        text = default_shebang + "\n" + text
    if not text.endswith("\n"):
        text += "\n"
    return text.encode("utf-8")


def normalize_validator_lang(lang: str | None) -> str:
    raw = (lang or "python3").strip().lower()
    if raw in ("cpp", "cpp17", "cpp20", "c++", "c++17", "c++20", "cc", "cxx"):
        return "cpp17"
    if raw in ("sh", "bash", "shell"):
        return "sh"
    return "python3"


def _build_validator_files(lang: str, code: str) -> list[ExecutableFile]:
    norm_lang = normalize_validator_lang(lang)
    if norm_lang == "cpp17":
        src = code.replace("\r\n", "\n").replace("\r", "\n")
        if not src.endswith("\n"):
            src += "\n"
        return [
            ("build", CPP17_VALIDATOR_BUILD.encode("utf-8"), True),
            ("validator.cpp", src.encode("utf-8"), False),
        ]
    if norm_lang == "sh":
        return [("run", _normalize_script(code, "#!/bin/sh"), True)]
    return [("run", _normalize_script(code, "#!/usr/bin/env python3"), True)]


def _build_zip(files: list[ExecutableFile]) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content, is_exec in sorted(files, key=lambda item: item[0]):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.create_system = 3  # Unix
            mode = 0o100755 if is_exec else 0o100644
            info.external_attr = (mode & 0xFFFF) << 16
            zf.writestr(info, content)
    data = buf.getvalue()
    return data, hashlib.md5(data).hexdigest()


def _parse_validator_bundle(raw_json: str) -> list[ExecutableFile] | None:
    if not raw_json or not raw_json.strip():
        return None
    try:
        items = json.loads(raw_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(items, list) or not items:
        return None
    out: list[ExecutableFile] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("filename") or "").strip()
        b64 = str(item.get("content_b64") or "")
        is_exec = bool(item.get("is_executable", False))
        if not name or ".." in name.split("/") or name.startswith("/"):
            continue
        try:
            content = base64.b64decode(b64)
        except Exception:
            continue
        out.append((name, content, is_exec))
    return out or None


def get_files(exec_id: str, conn: sqlite3.Connection | None = None) -> list[ExecutableFile] | None:
    """Return executable files [(filename, bytes, is_executable), ...] for built-in or per-problem validators."""
    if exec_id in SCRIPTS:
        return [("run", SCRIPTS[exec_id].encode("utf-8"), True)]

    m = _PROBLEM_EXEC_RE.match(exec_id)
    if not m:
        return None
    pid = int(m.group(1))

    own_conn = False
    if conn is None:
        from . import db

        conn = db.connect()
        own_conn = True
    try:
        row = conn.execute(
            "SELECT is_special_judge, validator_lang, validator_code, validator_files_json"
            " FROM problems WHERE id = ?",
            (pid,),
        ).fetchone()
    finally:
        if own_conn:
            conn.close()

    if row is None or not row["is_special_judge"]:
        return None
    bundle = _parse_validator_bundle(row["validator_files_json"] or "")
    if bundle is not None:
        return bundle
    if not (row["validator_code"] or "").strip():
        return None
    return _build_validator_files(row["validator_lang"] or "python3", row["validator_code"])


def get_executable(exec_id: str, conn: sqlite3.Connection | None = None) -> tuple[bytes, str] | None:
    if exec_id in SCRIPTS:
        if exec_id not in _cache:
            _cache[exec_id] = _build_zip([("run", SCRIPTS[exec_id].encode("utf-8"), True)])
        return _cache[exec_id]
    files = get_files(exec_id, conn=conn)
    if files is None:
        return None
    return _build_zip(files)


def get_script(exec_id: str) -> str | None:
    return SCRIPTS.get(exec_id)


def get_md5(exec_id: str, conn: sqlite3.Connection | None = None) -> str | None:
    res = get_executable(exec_id, conn=conn)
    return res[1] if res else None


def get_immutable_hash(exec_id: str, conn: sqlite3.Connection | None = None) -> str | None:
    """Compute DOMjudge 8.3+/9.0 ImmutableExecutable hash across all executable files.

    Matches DOMjudge judgedaemon.main.php exactly:
    files sorted by filename (strcmp), concatenated as md5(content) . filename . (is_executable ? '1' : '').
    Note: PHP stringifies boolean false as empty string '', NOT '0'.
    """
    files = get_files(exec_id, conn=conn)
    if files is None:
        return None
    parts = [
        f"{hashlib.md5(content).hexdigest()}{name}{'1' if is_exec else ''}"
        for name, content, is_exec in sorted(files, key=lambda item: item[0])
    ]
    return hashlib.md5("".join(parts).encode("utf-8")).hexdigest()
