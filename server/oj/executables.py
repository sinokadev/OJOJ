"""Built-in & per-problem DOMjudge executable archives (compile/run/compare) for domjudge/judgehost."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import zipfile

from sqlalchemy.orm import Session

from .models import Problem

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

PYPY3_COMPILE = """#!/bin/sh
DEST="$1" ; shift
MEMLIMIT="$1" ; shift
MAINSOURCE="$1"
pypy3 -m py_compile "$MAINSOURCE" || exit 1
cat > "$DEST" <<EOF
#!/bin/sh
exec pypy3 "\\$(dirname "\\$0")/$MAINSOURCE" "\\$@"
EOF
chmod a+x "$DEST"
exit 0
"""

TEXT_COMPILE = """#!/bin/sh
DEST="$1" ; shift
MEMLIMIT="$1" ; shift
MAINSOURCE="$1"
cp -- "$MAINSOURCE" "${DEST}.txt" || exit 1
chmod a+r "${DEST}.txt" || exit 1
cat > "$DEST" <<'EOF'
#!/bin/sh
exec cat -- "$0.txt"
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
    "pypy3": PYPY3_COMPILE,
    "text": TEXT_COMPILE,
    "run": DEFAULT_RUN,
    "compare": DEFAULT_COMPARE,
}

_LANG_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_PROBLEM_EXEC_RE = re.compile(r"^(?:compare|run)_p(\d+)(?:_([A-Za-z0-9_-]{1,32}))?$")
_cache: dict[str, tuple[bytes, str]] = {}

ExecutableFile = tuple[str, bytes, bool]  # (filename, content_bytes, is_executable)


def _format_problem_exec_id(prefix: str, problem_id: int, lang_id: str | None = None) -> str:
    base = f"{prefix}_p{int(problem_id)}"
    if not lang_id:
        return base
    cleaned = str(lang_id).strip()
    if not _LANG_ID_RE.fullmatch(cleaned):
        raise ValueError(f"invalid submission language id for executable: {lang_id!r}")
    return f"{base}_{cleaned}"


def problem_compare_id(problem_id: int, lang_id: str | None = None) -> str:
    return _format_problem_exec_id("compare", problem_id, lang_id)


def problem_run_id(problem_id: int, lang_id: str | None = None) -> str:
    return _format_problem_exec_id("run", problem_id, lang_id)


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


def _unique_name(existing: set[str], preferred: str) -> str:
    if preferred not in existing:
        existing.add(preferred)
        return preferred
    idx = 1
    while f"{preferred}_{idx}" in existing:
        idx += 1
    name = f"{preferred}_{idx}"
    existing.add(name)
    return name


_COMBINED_RUNPIPE_PY = (
    "import os, subprocess, sys\n"
    "val_bin, testin, progout, testans, _cmeta, fbdir = sys.argv[1:7]\n"
    "sub_cmd = sys.argv[7:]\n"
    "val_bin = os.path.abspath(val_bin)\n"
    "testin = os.path.abspath(testin)\n"
    "testans = os.path.abspath(testans)\n"
    "fbdir = os.path.abspath(fbdir)\n"
    "os.makedirs(fbdir, exist_ok=True)\n"
    "if not os.path.exists(progout):\n"
    "    open(progout, \"wb\").close()\n"
    "v2s_r, v2s_w = os.pipe()\n"
    "s2v_r, s2v_w = os.pipe()\n"
    "try:\n"
    "    val = subprocess.Popen([val_bin, testin, testans, fbdir], stdin=s2v_r, stdout=v2s_w)\n"
    "    sub = subprocess.Popen(sub_cmd, stdin=v2s_r, stdout=s2v_w)\n"
    "finally:\n"
    "    for fd in (v2s_r, v2s_w, s2v_r, s2v_w):\n"
    "        try:\n"
    "            os.close(fd)\n"
    "        except OSError:\n"
    "            pass\n"
    "val_rc = val.wait()\n"
    "sub.wait()\n"
    "sys.exit(val_rc)\n"
)


def _make_lang_run_wrapper(target_name: str, lang_id: str, *, is_combined: bool = False) -> bytes:
    """Create a POSIX /bin/sh entrypoint that exports OJ_SUBMISSION_LANG and execs the real validator.

    When is_combined=True (DOMjudge interactive run_p*), also adapts DOMjudge's combined run/compare
    invocation (6+ args: testin progout testans compare.meta feedbackdir <runguard cmd...>) into
    bidirectional pipes connected to the validator (testin testans feedbackdir).
    """
    combined_block = ""
    if is_combined:
        combined_block = (
            'if [ "$#" -ge 6 ]; then\n'
            "    exec python3 -c '\n"
            f"{_COMBINED_RUNPIPE_PY}"
            f"' \"$_oj_dir/{target_name}\" \"$@\"\n"
            "fi\n"
        )
    return (
        "#!/bin/sh\n"
        f"export OJ_SUBMISSION_LANG='{lang_id}'\n"
        'case "$0" in\n'
        '    */*) _oj_dir="${0%/*}" ;;\n'
        '    *) _oj_dir="." ;;\n'
        "esac\n"
        f"{combined_block}"
        f'exec "$_oj_dir/{target_name}" "$@"\n'
    ).encode("utf-8")


def _wrap_files_with_submission_lang(
    files: list[ExecutableFile], lang_id: str, *, is_combined: bool = False
) -> list[ExecutableFile]:
    """Wrap validator executable files so `./run` injects OJ_SUBMISSION_LANG inside sandbox boundaries (runguard/chroot)."""
    if not _LANG_ID_RE.fullmatch(lang_id):
        raise ValueError(f"invalid submission language id: {lang_id!r}")

    existing_names = {name for name, _, _ in files}
    has_build = "build" in existing_names
    has_run = "run" in existing_names

    if not has_build:
        if not has_run:
            return list(files)
        target_name = _unique_name(existing_names, "_oj_validator_run")
        wrapped: list[ExecutableFile] = []
        for name, content, is_exec in files:
            if name == "run":
                wrapped.append((target_name, content, True))
            else:
                wrapped.append((name, content, is_exec))
        wrapped.append(("run", _make_lang_run_wrapper(target_name, lang_id, is_combined=is_combined), True))
        return wrapped

    orig_build_name = _unique_name(existing_names, "_oj_orig_build")
    target_name = _unique_name(existing_names, "_oj_validator_run")
    orig_run_name = _unique_name(existing_names, "_oj_orig_run") if has_run else None

    wrapped = []
    for name, content, is_exec in files:
        if name == "build":
            wrapped.append((orig_build_name, content, True))
        elif name == "run" and orig_run_name is not None:
            wrapped.append((orig_run_name, content, is_exec))
        else:
            wrapped.append((name, content, is_exec))

    wrapper_script = _make_lang_run_wrapper(target_name, lang_id, is_combined=is_combined).decode("utf-8")
    restore_orig_run = (
        f'if [ -f "$DIR/{orig_run_name}" ] && [ ! -e "$DIR/run" ]; then\n'
        f'    mv "$DIR/{orig_run_name}" "$DIR/run"\n'
        "fi\n"
        if orig_run_name is not None
        else ""
    )
    build_wrapper = (
        "#!/bin/sh\n"
        "set -e\n"
        'DIR="$(cd "$(dirname "$0")" && pwd)"\n'
        'cd "$DIR"\n'
        f'if [ -e "$DIR/{target_name}" ] && grep -q "OJ_SUBMISSION_LANG=" "$DIR/run" 2>/dev/null; then\n'
        f'    mv "$DIR/{target_name}" "$DIR/run"\n'
        "fi\n"
        f"{restore_orig_run}"
        f'"$DIR/{orig_build_name}" "$@"\n'
        'if [ ! -e "$DIR/run" ]; then\n'
        '    echo "validator build did not produce \'run\'" >&2\n'
        "    exit 1\n"
        "fi\n"
        f'mv "$DIR/run" "$DIR/{target_name}"\n'
        f'chmod a+rx "$DIR/{target_name}"\n'
        "cat > \"$DIR/run\" <<'__OJ_WRAPPER_EOF__'\n"
        f"{wrapper_script}"
        "__OJ_WRAPPER_EOF__\n"
        'chmod 0755 "$DIR/run"\n'
    ).encode("utf-8")
    wrapped.append(("build", build_wrapper, True))
    return wrapped


def get_files(exec_id: str, conn: Session | None = None) -> list[ExecutableFile] | None:
    """Return executable files [(filename, bytes, is_executable), ...] for built-in or per-problem validators."""
    if exec_id in SCRIPTS:
        return [("run", SCRIPTS[exec_id].encode("utf-8"), True)]

    m = _PROBLEM_EXEC_RE.match(exec_id)
    if not m:
        return None
    pid = int(m.group(1))
    lang_id = m.group(2)

    own_session = False
    if conn is None:
        from . import db

        conn = db.open_session()
        own_session = True
    try:
        problem = conn.get(Problem, pid)
    finally:
        if own_session:
            conn.close()

    if problem is None or not problem.is_special_judge:
        return None
    bundle = _parse_validator_bundle(problem.validator_files_json or "")
    if bundle is not None:
        files = bundle
    elif (problem.validator_code or "").strip():
        files = _build_validator_files(problem.validator_lang or "python3", problem.validator_code)
    else:
        return None

    if lang_id:
        return _wrap_files_with_submission_lang(files, lang_id, is_combined=exec_id.startswith("run_p"))
    return files


def get_executable(exec_id: str, conn: Session | None = None) -> tuple[bytes, str] | None:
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


def get_md5(exec_id: str, conn: Session | None = None) -> str | None:
    res = get_executable(exec_id, conn=conn)
    return res[1] if res else None


def get_immutable_hash(exec_id: str, conn: Session | None = None) -> str | None:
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
