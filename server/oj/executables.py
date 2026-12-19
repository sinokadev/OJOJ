"""Built-in DOMjudge executable ZIP archives (compile/run/compare) for official domjudge/judgehost."""

from __future__ import annotations

import hashlib
import io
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

SCRIPTS: dict[str, str] = {
    "cpp17": CPP17_COMPILE,
    "python3": PYTHON3_COMPILE,
    "run": DEFAULT_RUN,
    "compare": DEFAULT_COMPARE,
}

_cache: dict[str, tuple[bytes, str]] = {}


def _build_zip(script: str) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        info = zipfile.ZipInfo("run", date_time=(2026, 1, 1, 0, 0, 0))
        info.create_system = 3  # Unix
        info.external_attr = (0o100755 & 0xFFFF) << 16
        zf.writestr(info, script.encode("utf-8"))
    data = buf.getvalue()
    return data, hashlib.md5(data).hexdigest()


def get_executable(exec_id: str) -> tuple[bytes, str] | None:
    if exec_id not in SCRIPTS:
        return None
    if exec_id not in _cache:
        _cache[exec_id] = _build_zip(SCRIPTS[exec_id])
    return _cache[exec_id]


def get_script(exec_id: str) -> str | None:
    return SCRIPTS.get(exec_id)


def get_md5(exec_id: str) -> str | None:
    res = get_executable(exec_id)
    return res[1] if res else None


def get_immutable_hash(exec_id: str) -> str | None:
    """Compute DOMjudge 8.3+/9.0 ImmutableExecutable hash: md5(md5(content) + filename + is_executable)."""
    script = SCRIPTS.get(exec_id)
    if script is None:
        return None
    content_md5 = hashlib.md5(script.encode("utf-8")).hexdigest()
    return hashlib.md5(f"{content_md5}run1".encode("utf-8")).hexdigest()
