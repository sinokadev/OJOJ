"""ICPC / DOMjudge Problem Package (.zip) parser and atomic importer."""

from __future__ import annotations

import base64
import io
import json
import re
import sqlite3
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from . import config, executables, testcases
from .db import next_problem_id, now, transaction

MAX_VALIDATOR_BUNDLE_BYTES = 2 * 1024 * 1024  # 2 MB total for multi-file validator bundles (e.g. testlib.h)

_STANDARD_TOP_DIRS = {
    "data",
    "problem_statement",
    "output_validators",
    "input_validators",
    "submissions",
    "attachments",
    "generators",
    "graders",
}


class PackageImportError(RuntimeError):
    """Structured error carrying the exact failure stage for user feedback."""

    def __init__(self, stage: str, message: str):
        self.stage = stage
        self.message = message
        super().__init__(f"[{stage}] {message}")


@dataclass
class ParsedTestcase:
    name: str
    inp: bytes
    out: bytes
    is_sample: bool


@dataclass
class ParsedPackage:
    title: str
    source: str
    description: str
    input_spec: str
    output_spec: str
    hint: str
    time_limit_ms: int
    memory_limit_mb: int
    is_special_judge: bool = False
    validator_lang: str = "python3"
    validator_code: str = ""
    validator_filename: str = ""
    validator_files_json: str = ""
    testcases: list[ParsedTestcase] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _natural_key(name: str):
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", name)]


# --------------------------------------------------------------------------- YAML & INI parsers (stdlib only)


def _strip_yaml_comment(s: str) -> str:
    in_sq = False
    in_dq = False
    escaped = False
    for i, ch in enumerate(s):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_dq:
            escaped = True
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch == "#" and not in_sq and not in_dq:
            if i == 0 or s[i - 1].isspace():
                return s[:i].rstrip()
    return s.rstrip()


def _unquote(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        inner = val[1:-1]
        if val[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
        else:
            inner = inner.replace("''", "'")
        return inner
    return val


def _parse_flow_map(text: str) -> dict:
    inner = text.strip()[1:-1].strip()
    out: dict = {}
    if not inner:
        return out
    for part in inner.split(","):
        if ":" not in part:
            continue
        k, v = part.split(":", 1)
        out[_unquote(k.strip())] = _unquote(v.strip())
    return out


def parse_problem_yaml(text: str) -> dict:
    """Parse the subset of YAML used in ICPC / DOMjudge problem.yaml files."""
    data: dict = {}
    current_map_key: str | None = None
    current_indent: int = 0

    for raw_line in text.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        cleaned = _strip_yaml_comment(raw_line)
        if not cleaned.strip() or cleaned.strip() in ("---", "..."):
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.strip()

        if indent == 0:
            current_map_key = None
            if ":" not in stripped:
                raise PackageImportError("메타데이터 파싱", f"problem.yaml 형식이 올바르지 않습니다: '{stripped[:60]}'")
            key, rest = stripped.split(":", 1)
            key = _unquote(key.strip())
            rest = rest.strip()
            if not rest:
                data[key] = {}
                current_map_key = key
                current_indent = 0
            elif rest.startswith("{") and rest.endswith("}"):
                data[key] = _parse_flow_map(rest)
            else:
                data[key] = _unquote(rest)
        elif current_map_key is not None and indent > current_indent:
            if stripped.startswith("- "):
                if isinstance(data[current_map_key], dict) and not data[current_map_key]:
                    data[current_map_key] = []
                if isinstance(data[current_map_key], list):
                    data[current_map_key].append(_unquote(stripped[2:].strip()))
            elif ":" in stripped:
                if not isinstance(data[current_map_key], dict):
                    data[current_map_key] = {}
                sub_k, sub_v = stripped.split(":", 1)
                data[current_map_key][_unquote(sub_k.strip())] = _unquote(sub_v.strip())
    return data


def parse_domjudge_ini(text: str) -> dict[str, str]:
    """Parse key=value pairs from domjudge-problem.ini (sectionless INI)."""
    out: dict[str, str] = {}
    for raw_line in text.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";") or (line.startswith("[") and line.endswith("]")):
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        out[key.strip().lower()] = _unquote(val.strip())
    return out


# --------------------------------------------------------------------------- Statement parsing


def _split_markdown_sections(md: str) -> tuple[str, str, str, str, str]:
    """Split markdown into (inferred_title, description, input_spec, output_spec, hint)."""
    text = md.replace("\r\n", "\n").replace("\r", "\n").strip()
    inferred_title = ""
    lines = text.splitlines()
    if lines and lines[0].startswith("# "):
        inferred_title = lines[0][2:].strip()
        text = "\n".join(lines[1:]).strip()

    heading_re = re.compile(r"^#{1,3}\s+(.+?)\s*$", re.MULTILINE)
    matches = list(heading_re.finditer(text))
    if not matches:
        return inferred_title, text, "", "", ""

    sections: dict[str, list[str]] = {"desc": [], "input": [], "output": [], "hint": []}
    intro = text[: matches[0].start()].strip()
    if intro:
        sections["desc"].append(intro)

    for idx, m in enumerate(matches):
        title = m.group(1).strip().lower()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        if title in ("입력", "input", "input specification", "input format"):
            sections["input"].append(body)
        elif title in ("출력", "output", "output specification", "output format"):
            sections["output"].append(body)
        elif title in ("힌트", "노트", "참고", "note", "notes", "hint", "explanation"):
            sections["hint"].append(body)
        elif title in ("문제", "problem", "description", "statement"):
            sections["desc"].append(body)
        elif title in ("예제", "예제 입출력", "sample", "samples", "example", "examples"):
            continue
        else:
            sections["desc"].append(f"### {m.group(1).strip()}\n\n{body}")

    return (
        inferred_title,
        "\n\n".join(p for p in sections["desc"] if p).strip(),
        "\n\n".join(p for p in sections["input"] if p).strip(),
        "\n\n".join(p for p in sections["output"] if p).strip(),
        "\n\n".join(p for p in sections["hint"] if p).strip(),
    )


def _clean_latex_inline(s: str) -> str:
    s = re.sub(r"(?<!\\)%.*$", "", s, flags=re.MULTILINE)
    s = re.sub(r"\\textbf\{([^{}]*)\}", r"**\1**", s)
    s = re.sub(r"\\(?:textit|emph)\{([^{}]*)\}", r"*\1*", s)
    s = re.sub(r"\\texttt\{([^{}]*)\}", r"`\1`", s)
    s = re.sub(r"\\begin\{(?:itemize|enumerate)\}", "", s)
    s = re.sub(r"\\end\{(?:itemize|enumerate)\}", "", s)
    s = re.sub(r"^\s*\\item\s*", "- ", s, flags=re.MULTILINE)
    s = re.sub(r"\\(?:noindent|par)\b", "\n\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _parse_latex_statement(tex: str) -> tuple[str, str, str, str, str]:
    text = tex.replace("\r\n", "\n").replace("\r", "\n")
    inferred_title = ""
    m_title = re.search(r"\\problemname\{([^{}]*)\}", text)
    if m_title:
        inferred_title = m_title.group(1).strip()
        text = text[: m_title.start()] + text[m_title.end() :]

    m_doc = re.search(r"\\begin\{document\}(.*?)\\end\{document\}", text, flags=re.DOTALL)
    if m_doc:
        text = m_doc.group(1)

    sec_re = re.compile(r"\\section\*?\{([^{}]*)\}")
    matches = list(sec_re.finditer(text))
    if not matches:
        return inferred_title, _clean_latex_inline(text), "", "", ""

    desc_parts, input_parts, output_parts, hint_parts = [], [], [], []
    intro = _clean_latex_inline(text[: matches[0].start()])
    if intro:
        desc_parts.append(intro)

    for idx, m in enumerate(matches):
        name = m.group(1).strip().lower()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = _clean_latex_inline(text[start:end])
        if name in ("input", "입력"):
            input_parts.append(body)
        elif name in ("output", "출력"):
            output_parts.append(body)
        elif name in ("note", "notes", "hint", "힌트", "참고"):
            hint_parts.append(body)
        elif name in ("sample", "samples", "examples", "예제"):
            continue
        else:
            desc_parts.append(body)

    return (
        inferred_title,
        "\n\n".join(p for p in desc_parts if p),
        "\n\n".join(p for p in input_parts if p),
        "\n\n".join(p for p in output_parts if p),
        "\n\n".join(p for p in hint_parts if p),
    )


def _pick_preferred_file(files: dict[str, bytes], prefix: str, exts: tuple[str, ...]) -> tuple[str, bytes] | None:
    candidates = [
        k for k in files
        if k.startswith(prefix) and any(k.lower().endswith(ext) for ext in exts)
    ]
    if not candidates:
        return None

    def rank(path: str) -> tuple[int, str]:
        name = path.rsplit("/", 1)[-1].lower()
        if ".ko." in name:
            return (0, path)
        if name.startswith("problem.") and name.count(".") == 1:
            return (1, path)
        if ".en." in name:
            return (2, path)
        return (3, path)

    candidates.sort(key=rank)
    best = candidates[0]
    return best, files[best]


# --------------------------------------------------------------------------- Output validator parsing


def _detect_lang(filename: str, text: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in (".cpp", ".cc", ".cxx", ".c"):
        return "cpp17"
    if ext == ".py":
        return "python3"
    if ext == ".sh":
        return "sh"
    first = text.lstrip().splitlines()[0] if text.strip() else ""
    if first.startswith("#!") and "python" in first:
        return "python3"
    if first.startswith("#!") and ("/sh" in first or "bash" in first):
        return "sh"
    return "python3"


def _parse_output_validators(
    files: dict[str, bytes], wants_custom: bool
) -> tuple[bool, str, str, str, str]:
    """Parse output_validators/ into (is_special_judge, lang, code, filename, files_json)."""
    val_entries: dict[str, bytes] = {}
    for path, content in files.items():
        if not path.startswith("output_validators/"):
            continue
        rel = path[len("output_validators/") :]
        if not rel or rel.endswith("/"):
            continue
        val_entries[rel] = content

    if not val_entries:
        if wants_custom:
            raise PackageImportError(
                "스페셜 저지 파싱",
                "problem.yaml에 커스텀 채점(validation: custom)이 설정되어 있지만 "
                "output_validators/ 디렉토리에 validator 파일이 없습니다.",
            )
        return False, "python3", "", "", ""

    # Strip single validator subdirectory name (e.g., output_validators/my_checker/...)
    first_parts = {p.split("/", 1)[0] for p in val_entries if "/" in p}
    has_root_files = any("/" not in p for p in val_entries)
    if not has_root_files and len(first_parts) == 1:
        sub = next(iter(first_parts)) + "/"
        val_entries = {p[len(sub) :]: c for p, c in val_entries.items()}

    # Ignore documentation/build-artifact clutter if actual source/script files exist
    cleaned: dict[str, bytes] = {}
    total_size = 0
    for rel, content in sorted(val_entries.items()):
        name = rel.rsplit("/", 1)[-1]
        if name.lower().startswith("readme") or name.endswith((".o", ".pyc")):
            continue
        if b"\x00" in content:
            raise PackageImportError(
                "스페셜 저지 파싱",
                f"output_validators/{rel} 파일은 바이너리입니다. "
                "사전 컴파일된 바이너리 대신 소스 코드(.py, .cpp, .sh) 또는 build 스크립트를 포함해 주세요.",
            )
        total_size += len(content)
        if total_size > MAX_VALIDATOR_BUNDLE_BYTES:
            raise PackageImportError(
                "스페셜 저지 파싱",
                f"output_validators 전체 크기가 제한({MAX_VALIDATOR_BUNDLE_BYTES // 1024}KB)을 초과합니다.",
            )
        cleaned[rel] = content

    if not cleaned:
        raise PackageImportError(
            "스페셜 저지 파싱",
            "output_validators/ 안에 유효한 validator 소스 또는 실행 스크립트가 없습니다.",
        )

    # Case A: Single flat file (run, *.py, *.sh, *.cpp) -> editable directly in validator_code
    if len(cleaned) == 1 and "/" not in next(iter(cleaned)):
        fname, raw = next(iter(cleaned.items()))
        if len(raw) > config.MAX_VALIDATOR_BYTES:
            raise PackageImportError(
                "스페셜 저지 파싱",
                f"validator 파일({fname}) 크기가 제한({config.MAX_VALIDATOR_BYTES // 1024}KB)을 초과합니다.",
            )
        text = raw.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
        lang = _detect_lang(fname, text)
        return True, lang, text, fname, ""

    # Case B: Multi-file validator bundle (e.g., build + validator.cpp + validate.h / testlib.h)
    bundle: list[dict] = []
    has_build = "build" in cleaned
    has_run = "run" in cleaned
    cpp_sources = [p for p in cleaned if Path(p).suffix.lower() in (".cpp", ".cc", ".cxx")]
    py_sources = [p for p in cleaned if Path(p).suffix.lower() == ".py"]
    sh_sources = [p for p in cleaned if Path(p).suffix.lower() == ".sh"]

    if not has_build and not has_run:
        if cpp_sources:
            quoted_srcs = " ".join(f'"{s}"' for s in sorted(cpp_sources))
            auto_build = (
                "#!/bin/sh\nset -e\ncd \"$(dirname \"$0\")\"\n"
                f"if g++ -O2 -std=gnu++17 -Wall -pipe -static -o run {quoted_srcs} 2>/dev/null; then exit 0; fi\n"
                f"exec g++ -O2 -std=gnu++17 -Wall -pipe -o run {quoted_srcs}\n"
            )
            bundle.append({
                "filename": "build",
                "content_b64": base64.b64encode(auto_build.encode("utf-8")).decode("ascii"),
                "is_executable": True,
            })
        elif len(py_sources) == 1:
            auto_run = f"#!/bin/sh\nexec python3 \"$(dirname \"$0\")/{py_sources[0]}\" \"$@\"\n"
            bundle.append({
                "filename": "run",
                "content_b64": base64.b64encode(auto_run.encode("utf-8")).decode("ascii"),
                "is_executable": True,
            })
        elif len(sh_sources) == 1:
            auto_run = f"#!/bin/sh\nexec sh \"$(dirname \"$0\")/{sh_sources[0]}\" \"$@\"\n"
            bundle.append({
                "filename": "run",
                "content_b64": base64.b64encode(auto_run.encode("utf-8")).decode("ascii"),
                "is_executable": True,
            })
        else:
            raise PackageImportError(
                "스페셜 저지 파싱",
                "output_validators/에 실행 진입점(run, build 또는 단일 .py/.sh/.cpp 소스)을 찾을 수 없습니다.",
            )

    primary_code = ""
    primary_lang = "cpp17" if cpp_sources else ("sh" if sh_sources and not py_sources else "python3")
    primary_candidates = ["run", *cpp_sources, *py_sources, *sh_sources, "build"]
    primary_name = next((c for c in primary_candidates if c in cleaned), next(iter(cleaned)))

    for rel, raw in sorted(cleaned.items()):
        norm_text = raw.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
        if rel == primary_name:
            primary_code = norm_text[: config.MAX_VALIDATOR_BYTES]
        is_exec = rel in ("run", "build") or norm_text.startswith("#!")
        bundle.append({
            "filename": rel,
            "content_b64": base64.b64encode(norm_text.encode("utf-8")).decode("ascii"),
            "is_executable": is_exec,
        })

    # Ensure deterministic order (build/run first, then alphabetical)
    bundle.sort(key=lambda item: (0 if item["filename"] in ("build", "run") else 1, item["filename"]))
    names_summary = ", ".join(item["filename"] for item in bundle[:5])
    if len(bundle) > 5:
        names_summary += f" 외 {len(bundle) - 5}개"
    return True, primary_lang, primary_code, names_summary, json.dumps(bundle, ensure_ascii=False)


# --------------------------------------------------------------------------- Main package parser & importer


def parse_package_zip(raw_zip: bytes) -> ParsedPackage:
    """Validate and parse an ICPC / DOMjudge Problem Package ZIP into a ParsedPackage."""
    if not raw_zip:
        raise PackageImportError("패키지 검증", "업로드된 ZIP 파일이 비어 있습니다.")
    if len(raw_zip) > config.MAX_ZIP_UPLOAD_BYTES:
        raise PackageImportError(
            "패키지 검증",
            f"ZIP 파일 크기는 최대 {config.MAX_ZIP_UPLOAD_BYTES // (1024 * 1024)}MB 까지 허용됩니다.",
        )
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_zip))
    except zipfile.BadZipFile:
        raise PackageImportError("패키지 검증", "올바른 ZIP 압축 파일이 아닙니다.")

    raw_files: dict[str, bytes] = {}
    file_count = 0
    total_uncompressed = 0
    for info in zf.infolist():
        if info.is_dir():
            continue
        path_norm = info.filename.replace("\\", "/").lstrip("/")
        if path_norm.startswith("./"):
            path_norm = path_norm[2:]
        parts = [p for p in path_norm.split("/") if p]
        if not parts or "__MACOSX" in parts or parts[-1] == ".DS_Store":
            continue
        if any(p == ".." or "\x00" in p for p in parts):
            raise PackageImportError("패키지 검증", f"허용되지 않는 파일 경로가 포함되어 있습니다: {info.filename}")

        file_count += 1
        if file_count > config.MAX_ZIP_FILES:
            raise PackageImportError("패키지 검증", f"ZIP 내 파일 수는 최대 {config.MAX_ZIP_FILES}개까지 허용됩니다.")
        if info.file_size > config.MAX_TESTCASE_FILE_BYTES:
            raise PackageImportError(
                "패키지 검증",
                f"개별 파일({info.filename}) 크기가 제한({config.MAX_TESTCASE_FILE_BYTES // (1024 * 1024)}MB)을 초과합니다.",
            )
        total_uncompressed += info.file_size
        if total_uncompressed > config.MAX_ZIP_UNCOMPRESSED_BYTES:
            raise PackageImportError(
                "패키지 검증",
                f"압축 해제 총 크기가 제한({config.MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)}MB)을 초과합니다.",
            )
        raw_files["/".join(parts)] = zf.read(info)

    if not raw_files:
        raise PackageImportError("패키지 검증", "ZIP 파일 안에 유효한 파일이 없습니다.")

    # Strip a single wrapper root directory if present (e.g., my_problem/problem.yaml)
    top_dirs = {p.split("/", 1)[0] for p in raw_files if "/" in p}
    has_root_file = any("/" not in p for p in raw_files)
    if not has_root_file and len(top_dirs) == 1:
        only_dir = next(iter(top_dirs))
        if only_dir not in _STANDARD_TOP_DIRS:
            prefix = only_dir + "/"
            raw_files = {p[len(prefix) :]: c for p, c in raw_files.items()}

    # 1. Metadata: problem.yaml & domjudge-problem.ini
    has_yaml = "problem.yaml" in raw_files
    has_ini = "domjudge-problem.ini" in raw_files
    if not has_yaml and not has_ini:
        raise PackageImportError(
            "메타데이터 파싱",
            "패키지 루트에 problem.yaml 또는 domjudge-problem.ini 파일이 없습니다.",
        )

    yaml_meta = parse_problem_yaml(raw_files["problem.yaml"].decode("utf-8", "replace")) if has_yaml else {}
    ini_meta = parse_domjudge_ini(raw_files["domjudge-problem.ini"].decode("utf-8", "replace")) if has_ini else {}

    # 2. Problem statement
    warnings: list[str] = []
    inferred_title = ""
    description = input_spec = output_spec = hint = ""

    md_pick = _pick_preferred_file(raw_files, "problem_statement/", (".md", ".markdown"))
    tex_pick = _pick_preferred_file(raw_files, "problem_statement/", (".tex",))
    txt_pick = _pick_preferred_file(raw_files, "problem_statement/", (".txt",))
    pdf_pick = _pick_preferred_file(raw_files, "problem_statement/", (".pdf",))

    if md_pick is not None:
        inferred_title, description, input_spec, output_spec, hint = _split_markdown_sections(
            md_pick[1].decode("utf-8", "replace")
        )
    elif tex_pick is not None:
        inferred_title, description, input_spec, output_spec, hint = _parse_latex_statement(
            tex_pick[1].decode("utf-8", "replace")
        )
    elif txt_pick is not None:
        description = txt_pick[1].decode("utf-8", "replace").replace("\r\n", "\n").strip()
    elif pdf_pick is not None:
        description = f"문제 본문이 PDF(`{pdf_pick[0]}`)로만 제공되어 있습니다. 수정 화면에서 본문을 입력해 주세요."
        warnings.append("problem_statement에 Markdown/LaTeX 없이 PDF만 있어 본문은 직접 확인이 필요합니다.")

    # Resolve title
    raw_name = yaml_meta.get("name")
    title = ""
    if isinstance(raw_name, dict):
        title = str(raw_name.get("ko") or raw_name.get("en") or next(iter(raw_name.values()), "")).strip()
    elif isinstance(raw_name, str):
        title = raw_name.strip()
    if not title:
        title = (ini_meta.get("name") or inferred_title or "").strip()
    if not title:
        raise PackageImportError(
            "메타데이터 파싱",
            "문제 제목(name)을 찾을 수 없습니다. problem.yaml 또는 domjudge-problem.ini에 name을 입력해 주세요.",
        )

    # Resolve source
    raw_source = yaml_meta.get("source") or yaml_meta.get("author") or yaml_meta.get("rights_owner") or ""
    if isinstance(raw_source, list):
        source = ", ".join(str(x).strip() for x in raw_source if str(x).strip())
    elif isinstance(raw_source, dict):
        source = ", ".join(str(v).strip() for v in raw_source.values() if str(v).strip())
    else:
        source = str(raw_source).strip()

    # Resolve time & memory limits
    limits = yaml_meta.get("limits") if isinstance(yaml_meta.get("limits"), dict) else {}
    raw_tl = ini_meta.get("timelimit") or limits.get("time_limit") or limits.get("timelimit") or yaml_meta.get("timelimit")
    try:
        tl_sec = float(raw_tl) if raw_tl not in (None, "") else 1.0
    except ValueError:
        raise PackageImportError("메타데이터 파싱", f"시간 제한(timelimit) 값이 올바르지 않습니다: '{raw_tl}'")
    time_limit_ms = int(round(tl_sec * 1000))
    if not (100 <= time_limit_ms <= 60000):
        raise PackageImportError("메타데이터 파싱", f"시간 제한은 0.1초 ~ 60초 사이여야 합니다. (입력값: {tl_sec}초)")

    raw_mem = limits.get("memory") or limits.get("memory_limit") or ini_meta.get("memlimit") or ini_meta.get("memory_limit")
    try:
        memory_limit_mb = int(float(raw_mem)) if raw_mem not in (None, "") else 256
    except ValueError:
        raise PackageImportError("메타데이터 파싱", f"메모리 제한(memory) 값이 올바르지 않습니다: '{raw_mem}'")
    if not (16 <= memory_limit_mb <= 4096):
        raise PackageImportError("메타데이터 파싱", f"메모리 제한은 16MB ~ 4096MB 사이여야 합니다. (입력값: {memory_limit_mb}MB)")

    # Resolve validation mode & output_validators/
    validation_str = str(yaml_meta.get("validation") or "").strip().lower()
    validation_tokens = set(validation_str.split())
    if "interactive" in validation_tokens:
        raise PackageImportError("스페셜 저지 파싱", "interactive(양방향) 채점 패키지는 아직 지원하지 않습니다.")
    wants_custom = ("custom" in validation_tokens) or bool(ini_meta.get("special_compare"))
    is_spj, val_lang, val_code, val_filename, val_files_json = _parse_output_validators(raw_files, wants_custom)

    # 3. Testcases: data/sample/ and data/secret/
    parsed_tcs: list[ParsedTestcase] = []
    unmatched: list[str] = []
    for folder, is_sample in (("data/sample/", True), ("data/secret/", False)):
        ins: dict[str, bytes] = {}
        outs: dict[str, bytes] = {}
        ans_priority: set[str] = set()
        for path, content in raw_files.items():
            if not path.startswith(folder):
                continue
            rel = path[len(folder) :]
            if "." not in rel:
                continue
            stem, ext = rel.rsplit(".", 1)
            ext = ext.lower()
            if ext == "in":
                ins[stem] = content
            elif ext == "ans":
                outs[stem] = content
                ans_priority.add(stem)
            elif ext == "out" and stem not in ans_priority:
                outs[stem] = content

        for stem in sorted(ins.keys() | outs.keys(), key=_natural_key):
            if stem in ins and stem in outs:
                parsed_tcs.append(ParsedTestcase(name=f"{folder}{stem}", inp=ins[stem], out=outs[stem], is_sample=is_sample))
            else:
                missing_ext = ".ans/.out" if stem in ins else ".in"
                unmatched.append(f"{folder}{stem} ({missing_ext} 누락)")

    if unmatched:
        preview = ", ".join(unmatched[:5])
        if len(unmatched) > 5:
            preview += f" 외 {len(unmatched) - 5}건"
        raise PackageImportError("테스트케이스 파싱", f"짝이 맞지 않는 테스트케이스 파일이 있습니다: {preview}")

    if not parsed_tcs:
        raise PackageImportError(
            "테스트케이스 파싱",
            "data/sample/ 또는 data/secret/에서 유효한 .in / .ans(.out) 테스트케이스 쌍을 찾지 못했습니다.",
        )

    return ParsedPackage(
        title=title,
        source=source,
        description=description,
        input_spec=input_spec,
        output_spec=output_spec,
        hint=hint,
        time_limit_ms=time_limit_ms,
        memory_limit_mb=memory_limit_mb,
        is_special_judge=is_spj,
        validator_lang=val_lang,
        validator_code=val_code,
        validator_filename=val_filename,
        validator_files_json=val_files_json,
        testcases=parsed_tcs,
        warnings=warnings,
    )


def import_package(
    conn: sqlite3.Connection,
    raw_zip: bytes,
    *,
    category: str = "OFFICIAL",
    is_public: bool = True,
    problem_id: int | None = None,
) -> dict:
    """Parse and atomically import an ICPC/DOMjudge package into DB and judgehost executable store."""
    cat = (category or "OFFICIAL").strip().upper()
    if cat not in config.PROBLEM_CATEGORIES:
        raise PackageImportError("메타데이터 파싱", f"유효하지 않은 문제 구분입니다: '{category}'")

    pkg = parse_package_zip(raw_zip)

    allocated_pid: int | None = None
    try:
        with transaction(conn):
            pid = problem_id if problem_id is not None else next_problem_id(conn)
            if pid < 1:
                raise PackageImportError("DB 저장 및 DOMjudge 동기화", "문제 번호는 1 이상의 정수여야 합니다.")
            if conn.execute("SELECT 1 FROM problems WHERE id = ?", (pid,)).fetchone():
                raise PackageImportError("DB 저장 및 DOMjudge 동기화", f"{pid}번 문제가 이미 존재합니다.")
            allocated_pid = pid
            ts = now()
            conn.execute(
                "INSERT INTO problems (id, title, source, description, input_spec, output_spec, hint,"
                " time_limit_ms, memory_limit_mb, is_public, category, is_special_judge,"
                " validator_lang, validator_code, validator_filename, validator_files_json,"
                " created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    pid,
                    pkg.title,
                    pkg.source,
                    pkg.description,
                    pkg.input_spec,
                    pkg.output_spec,
                    pkg.hint,
                    pkg.time_limit_ms,
                    pkg.memory_limit_mb,
                    1 if is_public else 0,
                    cat,
                    1 if pkg.is_special_judge else 0,
                    pkg.validator_lang,
                    pkg.validator_code,
                    pkg.validator_filename,
                    pkg.validator_files_json,
                    ts,
                    ts,
                ),
            )
            for tc in pkg.testcases:
                testcases.add_testcase(conn, pid, tc.inp, tc.out, is_sample=tc.is_sample)

            compare_id = "compare"
            if pkg.is_special_judge:
                compare_id = executables.problem_compare_id(pid)
                if executables.get_files(compare_id, conn=conn) is None or not executables.get_immutable_hash(
                    compare_id, conn=conn
                ):
                    raise PackageImportError(
                        "DB 저장 및 DOMjudge 동기화",
                        f"DOMjudge compare executable({compare_id}) 동기화 검증에 실패했습니다.",
                    )
    except PackageImportError:
        if allocated_pid is not None:
            testcases.delete_problem_files(allocated_pid)
        raise
    except Exception as e:
        if allocated_pid is not None:
            testcases.delete_problem_files(allocated_pid)
        raise PackageImportError("DB 저장 및 DOMjudge 동기화", f"저장 중 오류가 발생했습니다: {e}") from e

    sample_count = sum(1 for tc in pkg.testcases if tc.is_sample)
    secret_count = len(pkg.testcases) - sample_count
    return {
        "problem_id": allocated_pid,
        "title": pkg.title,
        "category": cat,
        "is_public": is_public,
        "is_special_judge": pkg.is_special_judge,
        "compare_script_id": executables.problem_compare_id(allocated_pid) if pkg.is_special_judge else "compare",
        "sample_count": sample_count,
        "secret_count": secret_count,
        "warnings": pkg.warnings,
    }
