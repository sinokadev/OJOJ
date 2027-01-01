"""ICPC / DOMjudge Problem Package (.zip) and Contest Bundle parser and importer."""

from __future__ import annotations

import base64
import html
import io
import json
import re
import shlex
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

from sqlalchemy.orm import Session

from . import assets, config, executables, sources as src_svc, testcases
from .db import next_problem_id, now, transaction
from .models import Problem

MAX_VALIDATOR_BUNDLE_BYTES = 2 * 1024 * 1024  # 2 MB total for multi-file validator bundles (e.g. testlib.h)

_STANDARD_TOP_DIRS = {
    "data",
    "problem_statement",
    "problem_statements",
    "statement",
    "statements",
    "output_validators",
    "output_validator",
    "input_validators",
    "input_validator",
    "input_format_validators",
    "answer_validators",
    "submissions",
    "attachments",
    "generators",
    "graders",
}

_STATEMENT_DIRS = (
    "statement/",
    "problem_statement/",
    "statements/",
    "problem_statements/",
)
_STATEMENT_ROOT_PREFIXES = ("problem.", "problem-", "problem_", "statement.", "statement-", "statement_")
_STATEMENT_SKIP_PREFIXES = (
    "solution",
    "editorial",
    "header",
    "preamble",
    "macro",
    "template",
    "readme",
    "problem-slide",
    "problem_slide",
    "slide",
    "figure",
    "sample",
)
_OUTPUT_VALIDATOR_DIRS = ("output_validators/", "output_validator/")

_CONTEST_META_YAML_NAMES = ("contest.yaml", "contest.yml")
_CONTEST_META_INI_NAMES = ("contest.ini", "domjudge-contest.ini")
_PROBLEMS_YAML_NAMES = ("problems.yaml", "problems.yml")
_PROBLEM_MARKER_FILES = ("problem.yaml", "domjudge-problem.ini")
_OJOJ_META_FILES = ("oj.yaml", "oj.yml", "ojoj.yaml", "ojoj.yml")

_GENERIC_WRAPPER_NAMES = {
    "contest",
    "problems",
    "problem",
    "package",
    "packages",
    "archive",
    "archives",
    "bundle",
    "upload",
    "export",
    "src",
    "data",
    "root",
}

_KNOWN_ACRONYMS = {
    "icpc",
    "nwerc",
    "swerc",
    "bapc",
    "cerc",
    "neerc",
    "seerc",
    "ukiepc",
    "ncpc",
    "nac",
    "wf",
    "ioi",
    "koi",
    "ucpc",
    "suapc",
    "scpc",
    "apc",
    "kcpc",
    "ecna",
    "rmrc",
    "pacnw",
    "gnyr",
    "mcpc",
    "scusa",
    "ser",
    "ncna",
    "domjudge",
    "bapctools",
    "kattis",
    "acm",
    "cpc",
    "rpc",
    "abc",
    "arc",
    "agc",
    "boj",
}

_COMMON_SHORT_WORDS = {
    "open",
    "cup",
    "day",
    "div",
    "set",
    "test",
    "exam",
    "mock",
    "mini",
    "code",
    "week",
    "fall",
    "year",
    "part",
    "task",
    "main",
    "real",
}

_LICENSE_LABELS = {
    "cc by-sa": "CC BY-SA",
    "cc-by-sa": "CC BY-SA",
    "cc by": "CC BY",
    "cc-by": "CC BY",
    "cc0": "CC0",
    "mit": "MIT",
    "public domain": "Public Domain",
    "gpl": "GPL",
    "lgpl": "LGPL",
    "bsd": "BSD",
    "apache": "Apache",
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
    is_interactive: bool = False
    pass_limit: int = 1
    no_extra_time: bool = False
    validator_lang: str = "python3"
    validator_code: str = ""
    validator_filename: str = ""
    validator_files_json: str = ""
    testcases: list[ParsedTestcase] = field(default_factory=list)
    assets: dict[str, bytes] = field(default_factory=dict)
    statement_pdf: str = ""
    prefer_pdf: bool = False
    warnings: list[str] = field(default_factory=list)
    problem_key: str = ""
    label: str = ""
    rgb: str = ""
    license: str = ""
    source_url: str = ""
    # OJOJ-specific optional extensions (from ojoj.yaml/ojoj.yml or problem.yaml `ojoj:` section)
    source_group_path: list[str] = field(default_factory=list)
    source_code: str = ""
    author: str = ""
    note: str = ""
    category: str = ""
    is_public: bool | None = None
    is_preparing: bool | None = None
    allowed_languages: str | None = None
    prefer_pdf_override: bool | None = None


@dataclass
class ContestProblemFailure:
    id: str
    label: str
    stage: str
    message: str

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "stage": self.stage,
            "message": self.message,
        }


@dataclass
class ParsedContestPackage:
    contest_name: str = ""
    contest_meta: dict = field(default_factory=dict)
    problems: list[ParsedPackage] = field(default_factory=list)
    failed: list[ContestProblemFailure] = field(default_factory=list)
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


def _split_flow_items(inner: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_sq = False
    in_dq = False
    escaped = False
    depth = 0
    for ch in inner:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_dq:
            buf.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            buf.append(ch)
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
            buf.append(ch)
        elif not in_sq and not in_dq:
            if ch in "{[":
                depth += 1
                buf.append(ch)
            elif ch in "}]":
                depth = max(0, depth - 1)
                buf.append(ch)
            elif ch == "," and depth == 0:
                parts.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_yaml_kv(text: str) -> tuple[str, str] | None:
    """Split a YAML 'key: value' pair outside quotes, requiring ':' at EOL or before whitespace."""
    in_sq = False
    in_dq = False
    escaped = False
    n = len(text)
    for i, ch in enumerate(text):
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
        elif ch == ":" and not in_sq and not in_dq:
            if i + 1 == n or text[i + 1] in (" ", "\t"):
                key = _unquote(text[:i].strip())
                val = text[i + 1 :].strip()
                return key, val
    return None


def _parse_yaml_scalar_or_flow(val: str):
    val = val.strip()
    if val.startswith("{") and val.endswith("}"):
        return _parse_flow_map(val)
    if val.startswith("[") and val.endswith("]"):
        return _parse_flow_list(val)
    return _unquote(val)


def _parse_flow_map(text: str) -> dict:
    inner = text.strip()[1:-1].strip()
    out: dict = {}
    if not inner:
        return out
    for part in _split_flow_items(inner):
        kv = _split_yaml_kv(part)
        if kv is None:
            if ":" not in part:
                continue
            k, v = part.split(":", 1)
            out[_unquote(k.strip())] = _parse_yaml_scalar_or_flow(v)
        else:
            out[kv[0]] = _parse_yaml_scalar_or_flow(kv[1])
    return out


def _parse_flow_list(text: str) -> list:
    inner = text.strip()[1:-1].strip()
    if not inner:
        return []
    return [_parse_yaml_scalar_or_flow(part) for part in _split_flow_items(inner)]


def _is_seq_line(stripped: str) -> bool:
    return stripped == "-" or stripped.startswith("- ") or stripped.startswith("-\t")


def _parse_yaml_document(text: str, *, doc_name: str = "YAML"):
    """Parse the subset of YAML used in ICPC / DOMjudge metadata files."""
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    lines: list[tuple[int, str, str]] = []  # (indent, stripped, raw_no_comment)
    for raw_line in raw_lines:
        cleaned = _strip_yaml_comment(raw_line)
        stripped = cleaned.strip()
        if not stripped or stripped in ("---", "..."):
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        lines.append((indent, stripped, cleaned))

    if not lines:
        return {}

    def parse_block(idx: int) -> tuple[object, int]:
        indent, stripped, _ = lines[idx]
        if _is_seq_line(stripped):
            return parse_seq(idx, indent)
        return parse_map(idx, indent)

    def parse_seq(idx: int, seq_indent: int) -> tuple[list, int]:
        items: list = []
        while idx < len(lines):
            indent, stripped, raw_clean = lines[idx]
            if indent != seq_indent or not _is_seq_line(stripped):
                break
            after_dash = stripped[1:]
            rest = after_dash.strip()
            if not rest:
                idx += 1
                if idx < len(lines) and lines[idx][0] > seq_indent:
                    val, idx = parse_block(idx)
                else:
                    val = None
                items.append(val)
            elif rest.startswith("{") and rest.endswith("}"):
                items.append(_parse_flow_map(rest))
                idx += 1
            elif rest.startswith("[") and rest.endswith("]"):
                items.append(_parse_flow_list(rest))
                idx += 1
            else:
                kv = _split_yaml_kv(rest)
                if kv is not None:
                    # Inline mapping inside sequence item (e.g. "- id: foo\n  label: A")
                    leading_after_dash = len(after_dash) - len(after_dash.lstrip(" \t"))
                    item_map_indent = seq_indent + 1 + max(leading_after_dash, 1)
                    k, v = kv
                    mapping: dict = {}
                    idx += 1
                    mapping[k], idx = parse_map_value(v, idx, item_map_indent)
                    # Parse remaining keys belonging to this sequence item's mapping
                    while idx < len(lines):
                        n_indent, n_stripped, _ = lines[idx]
                        if n_indent <= seq_indent:
                            break
                        if _is_seq_line(n_stripped) and n_indent <= item_map_indent:
                            break
                        n_kv = _split_yaml_kv(n_stripped)
                        if n_kv is None:
                            break
                        nk, nv = n_kv
                        idx += 1
                        mapping[nk], idx = parse_map_value(nv, idx, n_indent)
                    items.append(mapping)
                else:
                    items.append(_unquote(rest))
                    idx += 1
        return items, idx

    def parse_map_value(v: str, idx: int, key_indent: int) -> tuple[object, int]:
        if v == "":
            if idx < len(lines):
                n_indent, n_stripped, _ = lines[idx]
                if n_indent > key_indent or (n_indent == key_indent and _is_seq_line(n_stripped)):
                    return parse_block(idx)
            return {}, idx
        if v in ("|", ">", "|-", ">-", "|+", ">+"):
            block_parts: list[str] = []
            while idx < len(lines) and lines[idx][0] > key_indent:
                block_parts.append(lines[idx][1])
                idx += 1
            joiner = "\n" if v.startswith("|") else " "
            return joiner.join(block_parts), idx
        return _parse_yaml_scalar_or_flow(v), idx

    def parse_map(idx: int, map_indent: int) -> tuple[dict, int]:
        mapping: dict = {}
        while idx < len(lines):
            indent, stripped, _ = lines[idx]
            if indent < map_indent:
                break
            if indent > map_indent:
                # Unexpected extra indent on stray line: skip safely
                idx += 1
                continue
            if _is_seq_line(stripped):
                break
            kv = _split_yaml_kv(stripped)
            if kv is None:
                if map_indent == 0:
                    raise PackageImportError(
                        "메타데이터 파싱",
                        f"{doc_name} 형식이 올바르지 않습니다: '{stripped[:60]}'",
                    )
                break
            k, v = kv
            idx += 1
            mapping[k], idx = parse_map_value(v, idx, map_indent)
        return mapping, idx

    result, _ = parse_block(0)
    return result


def parse_problem_yaml(text: str) -> dict:
    """Parse the subset of YAML used in ICPC / DOMjudge problem.yaml files."""
    parsed = _parse_yaml_document(text, doc_name="problem.yaml")
    if not isinstance(parsed, dict):
        raise PackageImportError("메타데이터 파싱", "problem.yaml 최상위 구조는 키-값 매핑이어야 합니다.")
    return parsed


def parse_problems_yaml(text: str) -> list[dict]:
    """Parse an ICPC / DOMjudge contest problems.yaml file into a list of problem metadata dicts."""
    parsed = _parse_yaml_document(text, doc_name="problems.yaml")
    if isinstance(parsed, dict):
        inner = parsed.get("problems")
        if isinstance(inner, list):
            parsed = inner
        elif not parsed:
            return []
        else:
            raise PackageImportError("메타데이터 파싱", "problems.yaml 최상위 구조는 문제 목록(리스트)이어야 합니다.")
    if not isinstance(parsed, list):
        raise PackageImportError("메타데이터 파싱", "problems.yaml 최상위 구조는 문제 목록(리스트)이어야 합니다.")
    out: list[dict] = []
    for item in parsed:
        if isinstance(item, dict):
            out.append(item)
        elif isinstance(item, str) and item.strip():
            out.append({"id": item.strip()})
    return out


def parse_contest_yaml(text: str) -> dict:
    """Parse contest.yaml metadata."""
    parsed = _parse_yaml_document(text, doc_name="contest.yaml")
    if not isinstance(parsed, dict):
        raise PackageImportError("메타데이터 파싱", "contest.yaml 최상위 구조는 키-값 매핑이어야 합니다.")
    return parsed


def _parse_ojoj_bool(val) -> bool | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("true", "yes", "on", "1"):
        return True
    if s in ("false", "no", "off", "0"):
        return False
    return None


def _load_split_markdown_sections(raw_files: dict[str, bytes]) -> dict | None:
    """Load split statement sections from problem_statement/{description,input,output,hint,note}.md."""
    section_names = ("description", "input", "output", "hint", "note")
    found: dict[str, tuple[str, bytes]] = {}
    for base_dir in _STATEMENT_DIRS:
        for sec in section_names:
            cand = f"{base_dir}{sec}.md"
            if cand in raw_files and sec not in found:
                found[sec] = (cand, raw_files[cand])
    if not found:
        return None
    collected_assets: dict[str, bytes] = {}
    out: dict[str, object] = {sec: "" for sec in section_names}
    for sec in section_names:
        if sec not in found:
            continue
        path, raw = found[sec]
        resolver = _StatementAssetResolver(raw_files, statement_path=path)
        text = _rewrite_markdown_local_images(raw.decode("utf-8", "replace"), resolver)
        out[sec] = text.replace("\r\n", "\n").strip()
        collected_assets.update(resolver.collected)
    out["assets"] = collected_assets
    return out


def _parse_ojoj_meta(raw_files: dict[str, bytes], yaml_meta: dict) -> dict:
    """Merge optional OJOJ-specific metadata from problem.yaml `ojoj:` and `ojoj.yaml`/`ojoj.yml`."""
    merged: dict = {}
    inline = yaml_meta.get("ojoj")
    if isinstance(inline, dict):
        merged.update(inline)
    for fname in _OJOJ_META_FILES:
        if fname in raw_files:
            parsed = _parse_yaml_document(raw_files[fname].decode("utf-8", "replace"), doc_name=fname)
            if isinstance(parsed, dict):
                merged.update(parsed)
    return merged


def _extract_ojoj_source_group(val) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        return src_svc.parse_source_path(val)
    return []


def _extract_ojoj_author(val) -> str:
    if isinstance(val, list):
        items = [str(x).strip() for x in val if str(x).strip()]
        return ", ".join(items)
    if isinstance(val, str):
        return ", ".join(part.strip() for part in val.split(",") if part.strip())
    return ""


def _extract_ojoj_category(val) -> str:
    s = str(val or "").strip().upper()
    if s in ("OFFICIAL", "공식"):
        return "OFFICIAL"
    if s in ("UNOFFICIAL", "번외"):
        return "UNOFFICIAL"
    return ""


def _extract_ojoj_allowed_languages(val) -> str | None:
    if val is None:
        return None
    if isinstance(val, str):
        raw_list = [p.strip() for p in val.split(",") if p.strip()]
    elif isinstance(val, list):
        raw_list = [str(p).strip() for p in val if str(p).strip()]
    else:
        return None
    valid = [lang for lang in raw_list if lang in config.LANGUAGES]
    return config.serialize_allowed_languages(valid) if valid else None


def parse_domjudge_ini(text: str) -> dict[str, str]:
    """Parse key=value pairs from domjudge-problem.ini or contest.ini (sectionless INI)."""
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


# --------------------------------------------------------------------------- Metadata & Source helpers


def _extract_localized_text(raw: object) -> str:
    if isinstance(raw, dict):
        return str(raw.get("ko") or raw.get("en") or next(iter(raw.values()), "")).strip()
    if isinstance(raw, str):
        return raw.strip()
    return ""


def _extract_yaml_source(yaml_meta: dict) -> tuple[str, str]:
    """Return (source_text, source_url) extracted from problem.yaml."""
    raw_source = yaml_meta.get("source")
    raw_url = str(yaml_meta.get("source_url") or "").strip()

    names: list[str] = []
    url = raw_url

    if isinstance(raw_source, str):
        s = raw_source.strip()
        if s:
            names.append(s)
    elif isinstance(raw_source, dict):
        name = str(raw_source.get("name") or raw_source.get("title") or "").strip()
        if name:
            names.append(name)
        else:
            for k, v in raw_source.items():
                if k == "url":
                    continue
                sv = str(v).strip()
                if sv:
                    names.append(sv)
        if not url and raw_source.get("url"):
            url = str(raw_source.get("url")).strip()
    elif isinstance(raw_source, list):
        for item in raw_source:
            if isinstance(item, dict):
                name = str(item.get("name") or item.get("title") or "").strip()
                if name:
                    names.append(name)
                if not url and item.get("url"):
                    url = str(item.get("url")).strip()
            else:
                sv = str(item).strip()
                if sv:
                    names.append(sv)

    return ", ".join(names), url


def _extract_author_list(raw: object) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                if name:
                    parts.append(name)
            else:
                sv = str(item).strip()
                if sv:
                    parts.append(sv)
        return ", ".join(parts)
    if isinstance(raw, dict):
        name = str(raw.get("name") or "").strip()
        if name:
            return name
        return ", ".join(str(v).strip() for v in raw.values() if str(v).strip())
    return ""


def _extract_yaml_owner_or_author(yaml_meta: dict) -> str:
    """Return rights_owner or author (including ICPC 2023 credits.authors) from problem.yaml."""
    owner = _extract_author_list(yaml_meta.get("rights_owner"))
    author = _extract_author_list(yaml_meta.get("author"))
    if not author and isinstance(yaml_meta.get("credits"), dict):
        credits_map = yaml_meta["credits"]
        author = _extract_author_list(credits_map.get("authors") or credits_map.get("author"))

    # In ICPC problem.yaml spec, `rights_owner: author` is a sentinel meaning the author owns rights.
    if owner and owner.lower() == "author" and author:
        return author
    return owner or author


def _format_license(raw_license: object) -> str:
    s = str(raw_license or "").strip()
    if not s or s.lower() == "unknown":
        return ""
    low = re.sub(r"\s+", " ", s.lower())
    return _LICENSE_LABELS.get(low, s)


def _infer_source_from_name(raw_name: str) -> str:
    """Infer a human-friendly contest source name from a directory or ZIP filename (e.g., nwerc2025 -> NWERC 2025)."""
    if not raw_name:
        return ""
    name = Path(raw_name.replace("\\", "/")).name.strip()
    if name.lower().endswith(".zip"):
        name = name[:-4].strip()
    if not name or name.lower() in _GENERIC_WRAPPER_NAMES:
        return ""

    spaced = re.sub(r"[_\-\.]+", " ", name)
    spaced = re.sub(r"([A-Za-z])(\d)", r"\1 \2", spaced)
    spaced = re.sub(r"(\d)([A-Za-z])", r"\1 \2", spaced)
    tokens = [t for t in spaced.split() if t]
    if not tokens:
        return ""

    has_year_pair = len(tokens) == 2 and tokens[0].isalpha() and tokens[1].isdigit() and len(tokens[1]) in (2, 3, 4)
    formatted: list[str] = []
    for idx, tok in enumerate(tokens):
        if tok.isdigit():
            formatted.append(tok)
        elif not tok.isascii():
            formatted.append(tok)
        elif not tok.islower():
            # Preserve intentional casing like NWERC, CodeForces, ICPC
            formatted.append(tok)
        else:
            low = tok.lower()
            if low in _KNOWN_ACRONYMS:
                formatted.append(tok.upper())
            elif has_year_pair and idx == 0 and len(tok) <= 6 and low not in _COMMON_SHORT_WORDS:
                formatted.append(tok.upper())
            elif len(tok) <= 3 and low not in _COMMON_SHORT_WORDS and tok.isalpha():
                formatted.append(tok.upper())
            else:
                formatted.append(tok.capitalize())
    return " ".join(formatted)


def _has_problem_label(source: str, label: str) -> bool:
    """Check whether `source` already contains the problem label (e.g., 'Problem A', '- A', '(A)', 'A번')."""
    lbl = label.strip()
    if not source or not lbl:
        return False
    esc = re.escape(lbl)
    patterns = (
        rf"(?:problem|prob\.?|문제)\s*{esc}(?![A-Za-z0-9])",
        rf"(?<![A-Za-z0-9]){esc}\s*번",
        rf"#{esc}(?![A-Za-z0-9])",
        rf"(?:[-–—:/]\s*|\(\s*|\[\s*){esc}\s*(?:\)|\]|$)",
    )
    return any(re.search(pat, source, flags=re.IGNORECASE) for pat in patterns)


def _resolve_source(
    *,
    source_override: str,
    yaml_meta: dict,
    contest_source: str,
    inferred_source: str,
    label: str,
) -> tuple[str, str, str]:
    """Resolve final (source, license_display, source_url) according to priority rules."""
    yaml_source, source_url = _extract_yaml_source(yaml_meta)
    yaml_owner_author = _extract_yaml_owner_or_author(yaml_meta)
    license_display = _format_license(yaml_meta.get("license"))

    override = (source_override or "").strip()
    contest_src = (contest_source or "").strip()
    inferred_src = (inferred_source or "").strip()
    lbl = (label or "").strip()

    base = ""

    if override:
        base = override
    elif yaml_source:
        base = yaml_source
    elif contest_src:
        base = contest_src
    elif yaml_owner_author:
        base = yaml_owner_author
    elif inferred_src:
        base = inferred_src

    if base and lbl and not _has_problem_label(base, lbl):
        base = f"{base} ({lbl})"

    if base and license_display and license_display.lower() not in base.lower():
        base = f"{base} ({license_display})"

    return base, license_display, source_url


def _extract_contest_name(contest_meta: dict) -> str:
    for key in ("formal_name", "formal-name", "name", "short_name", "short-name", "shortname"):
        val = contest_meta.get(key)
        text = _extract_localized_text(val) if isinstance(val, (dict, str)) else str(val or "").strip()
        if text:
            return text
    return ""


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


_ASSET_PLACEHOLDER_RE = re.compile(r"\{\{OJ_ASSET:([A-Za-z0-9._-]+)\}\}")
_WEB_IMAGE_EXTS = (".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif")
_ALL_IMAGE_EXTS = (*_WEB_IMAGE_EXTS, ".pdf")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"([^\"]*)\")?\)")


def _pdf_page_to_png(pdf_bytes: bytes) -> bytes | None:
    """Render the first page of a PDF figure to PNG using system `pdftoppm` if available."""
    pdftoppm_bin = shutil.which("pdftoppm")
    if not pdftoppm_bin or not pdf_bytes:
        return None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            in_pdf = tmp_dir / "fig.pdf"
            out_prefix = tmp_dir / "fig"
            in_pdf.write_bytes(pdf_bytes)
            proc = subprocess.run(
                [pdftoppm_bin, "-png", "-r", "150", "-singlefile", "-f", "1", "-l", "1", str(in_pdf), str(out_prefix)],
                capture_output=True,
                timeout=15,
                check=False,
            )
            if proc.returncode != 0:
                return None
            out_png = tmp_dir / "fig.png"
            if not out_png.is_file():
                return None
            data = out_png.read_bytes()
            if not data or len(data) > assets.MAX_ASSET_BYTES:
                return None
            return data
    except Exception:
        return None


class _StatementAssetResolver:
    """Resolve image/figure references inside a problem package and collect embeddable assets."""

    def __init__(self, raw_files: dict[str, bytes] | None, statement_path: str = "") -> None:
        self.raw_files = raw_files or {}
        self.statement_dir = statement_path.rsplit("/", 1)[0] + "/" if "/" in statement_path else ""
        self.collected: dict[str, bytes] = {}
        self._resolved_cache: dict[str, tuple[str | None, bool]] = {}
        self._path_lookup: dict[str, str] = {p.lower(): p for p in self.raw_files}

    def _find_source_path(self, ref: str) -> str | None:
        cleaned = ref.strip().replace("\\", "/")
        if cleaned.startswith("./"):
            cleaned = cleaned[2:]
        if not cleaned or ".." in cleaned.split("/"):
            return None

        prefixes: list[str] = []
        if self.statement_dir:
            prefixes.append(self.statement_dir)
        for d in _STATEMENT_DIRS:
            if d not in prefixes:
                prefixes.append(d)
        prefixes.append("")

        low_ref = cleaned.lower()
        has_ext = Path(low_ref).suffix in _ALL_IMAGE_EXTS
        stem_no_ext = cleaned[: -len(Path(cleaned).suffix)] if has_ext else cleaned

        # Prefer web-native formats (svg/png/jpg/webp/gif) over pdf when an extension is omitted or is .pdf
        if not has_ext or low_ref.endswith(".pdf"):
            for pref in prefixes:
                for ext in _WEB_IMAGE_EXTS:
                    cand = (pref + stem_no_ext + ext).lower()
                    if cand in self._path_lookup:
                        return self._path_lookup[cand]

        # Exact match (including .pdf or explicitly specified raster/svg extension)
        for pref in prefixes:
            cand = (pref + cleaned).lower()
            if cand in self._path_lookup:
                return self._path_lookup[cand]

        # Try appending .pdf when omitted
        if not has_ext:
            for pref in prefixes:
                cand = (pref + cleaned + ".pdf").lower()
                if cand in self._path_lookup:
                    return self._path_lookup[cand]

        # Fallback: match by basename within statement directories
        base_low = Path(cleaned).name.lower()
        base_stem_low = Path(stem_no_ext).name.lower()
        for pref in prefixes:
            if not pref:
                continue
            for ext in _WEB_IMAGE_EXTS:
                cand = (pref + base_stem_low + ext).lower()
                if cand in self._path_lookup:
                    return self._path_lookup[cand]
            cand = (pref + base_low).lower()
            if cand in self._path_lookup:
                return self._path_lookup[cand]
        return None

    def _allocate_name(self, desired: str, data: bytes) -> str:
        safe = assets.sanitize_filename(desired)
        if not safe:
            return ""
        if safe in self.collected:
            if self.collected[safe] == data:
                return safe
            stem = Path(safe).stem
            ext = Path(safe).suffix
            idx = 2
            while True:
                cand = assets.sanitize_filename(f"{stem}_{idx}{ext}")
                if cand and (cand not in self.collected or self.collected[cand] == data):
                    safe = cand
                    break
                idx += 1
        self.collected[safe] = data
        return safe

    def resolve(self, ref: str) -> tuple[str | None, bool]:
        """Return (asset_filename, is_embeddable_image) or (None, False) if not found in package."""
        key = ref.strip()
        if not key:
            return None, False
        if key in self._resolved_cache:
            return self._resolved_cache[key]

        src_path = self._find_source_path(key)
        if src_path is None:
            self._resolved_cache[key] = (None, False)
            return None, False

        data = self.raw_files[src_path]
        if not data or len(data) > assets.MAX_ASSET_BYTES:
            self._resolved_cache[key] = (None, False)
            return None, False

        ext = Path(src_path).suffix.lower()
        if ext in _WEB_IMAGE_EXTS:
            fname = self._allocate_name(Path(src_path).name, data)
            res = (fname, True) if fname else (None, False)
            self._resolved_cache[key] = res
            return res

        if ext == ".pdf":
            png_bytes = _pdf_page_to_png(data)
            if png_bytes is not None:
                fname = self._allocate_name(Path(src_path).stem + ".png", png_bytes)
                res = (fname, True) if fname else (None, False)
                self._resolved_cache[key] = res
                return res
            fname = self._allocate_name(Path(src_path).name, data)
            res = (fname, False) if fname else (None, False)
            self._resolved_cache[key] = res
            return res

        self._resolved_cache[key] = (None, False)
        return None, False


def _rewrite_markdown_local_images(md: str, resolver: _StatementAssetResolver) -> str:
    """Resolve relative image paths in Markdown statements to package asset placeholders."""
    def _repl(m: re.Match) -> str:
        alt, target, title = m.group(1), m.group(2), m.group(3)
        t = target.strip()
        if re.match(r"^(?:https?://|data:|/)", t, re.IGNORECASE):
            return m.group(0)
        fname, is_img = resolver.resolve(t)
        if not fname:
            return m.group(0)
        url = f"{{{{OJ_ASSET:{fname}}}}}"
        if is_img:
            title_part = f' "{title}"' if title else ""
            return f"![{alt}]({url}{title_part})"
        label = alt.strip() or fname
        return f"[{label}]({url})"

    return _MD_IMAGE_RE.sub(_repl, md)


# --------------------------------------------------------------------------- Balanced-brace LaTeX parser


def _strip_latex_comments(text: str) -> str:
    """Remove unescaped LaTeX % comments while preserving \\% and avoiding bogus blank lines."""
    out_lines: list[str] = []
    for raw_line in text.splitlines():
        if raw_line.lstrip().startswith("%"):
            # Comment-only lines in LaTeX are ignored without breaking paragraphs
            continue
        i = 0
        n = len(raw_line)
        cut = n
        while i < n:
            ch = raw_line[i]
            if ch == "\\":
                i += 2
                continue
            if ch == "%":
                cut = i
                break
            i += 1
        out_lines.append(raw_line[:cut].rstrip())
    return "\n".join(out_lines)


def _skip_ws(s: str, pos: int) -> int:
    n = len(s)
    while pos < n and s[pos] in " \t\r\n":
        pos += 1
    return pos


def _read_balanced(s: str, pos: int, open_ch: str, close_ch: str, *, allow_ws: bool = True) -> tuple[str, int] | None:
    if allow_ws:
        pos = _skip_ws(s, pos)
    n = len(s)
    if pos >= n or s[pos] != open_ch:
        return None
    depth = 0
    i = pos
    while i < n:
        ch = s[i]
        if ch == "\\":
            i += 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return s[pos + 1 : i], i + 1
        i += 1
    return None


def _read_braced_arg(s: str, pos: int, *, allow_ws: bool = True) -> tuple[str, int] | None:
    return _read_balanced(s, pos, "{", "}", allow_ws=allow_ws)


def _read_optional_arg(s: str, pos: int, *, allow_ws: bool = True) -> tuple[str, int] | None:
    return _read_balanced(s, pos, "[", "]", allow_ws=allow_ws)


def _expand_latex_macros(text: str) -> str:
    """Extract zero-arg \\newcommand/\\renewcommand/\\providecommand definitions and expand them."""
    macros: dict[str, str] = {}
    cmd_re = re.compile(r"\\(?:re|provide)?newcommand\*?")

    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = cmd_re.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos : m.start()])
        cur = _skip_ws(text, m.end())
        # Target macro name: either {\foo} or \foo
        name_arg = _read_braced_arg(text, cur, allow_ws=False)
        if name_arg is not None:
            raw_name, cur = name_arg
            raw_name = raw_name.strip()
        else:
            m_name = re.match(r"\\([A-Za-z@]+)", text[cur:])
            if not m_name:
                out.append(text[m.start() : m.end()])
                pos = m.end()
                continue
            raw_name = "\\" + m_name.group(1)
            cur += m_name.end()

        num_args = 0
        opt_n = _read_optional_arg(text, cur)
        if opt_n is not None:
            try:
                num_args = int(opt_n[0].strip())
            except ValueError:
                num_args = -1
            cur = opt_n[1]
            # Optional default value for first argument
            opt_def = _read_optional_arg(text, cur)
            if opt_def is not None:
                cur = opt_def[1]

        body_arg = _read_braced_arg(text, cur)
        if body_arg is None:
            out.append(text[m.start() : m.end()])
            pos = m.end()
            continue

        body, cur = body_arg
        if raw_name.startswith("\\"):
            macro_name = raw_name[1:].strip()
            if macro_name and num_args == 0 and re.fullmatch(r"[A-Za-z@]+", macro_name):
                macros[macro_name] = body.strip()
        pos = cur

    result = "".join(out)
    if not macros:
        return result

    ordered = sorted(macros.keys(), key=len, reverse=True)
    pat = re.compile(r"\\(" + "|".join(re.escape(k) for k in ordered) + r")(?![A-Za-z@])(?:\{\})?")
    for _ in range(5):
        updated = pat.sub(lambda m: macros[m.group(1)], result)
        if updated == result:
            break
        result = updated
    return result


def _stash_latex_math(text: str) -> tuple[str, list[str]]:
    """Replace LaTeX math spans with placeholders so text cleanup never corrupts math."""
    stash: list[str] = []
    out: list[str] = []
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt in ("[", "("):
                closer = "\\]" if nxt == "[" else "\\)"
                end = text.find(closer, i + 2)
                if end != -1:
                    raw_math = text[i : end + 2]
                    if nxt == "(":
                        inner = re.sub(r"\s*\n\s*", " ", raw_math[2:-2]).strip()
                        raw_math = f"\\({inner}\\)"
                    idx = len(stash)
                    stash.append(raw_math)
                    out.append(f"OJTEXMATH{idx}X")
                    i = end + 2
                    continue
            out.append(text[i : i + 2])
            i += 2
            continue

        if ch == "$":
            if i + 1 < n and text[i + 1] == "$":
                end = i + 2
                while end < n - 1:
                    if text[end] == "\\":
                        end += 2
                        continue
                    if text[end] == "$" and text[end + 1] == "$":
                        break
                    end += 1
                if end < n - 1 and text[end : end + 2] == "$$":
                    idx = len(stash)
                    stash.append(text[i : end + 2])
                    out.append(f"OJTEXMATH{idx}X")
                    i = end + 2
                    continue
            else:
                end = i + 1
                while end < n:
                    if text[end] == "\\":
                        end += 2
                        continue
                    if text[end] == "$":
                        break
                    end += 1
                if end < n and text[end] == "$" and end > i + 1:
                    inner = re.sub(r"\s*\n\s*", " ", text[i + 1 : end]).strip()
                    idx = len(stash)
                    stash.append(f"${inner}$")
                    out.append(f"OJTEXMATH{idx}X")
                    i = end + 1
                    continue

        out.append(ch)
        i += 1

    return "".join(out), stash


def _unescape_latex_url(url: str) -> str:
    return (
        url.strip()
        .replace(r"\%", "%")
        .replace(r"\_", "_")
        .replace(r"\#", "#")
        .replace(r"\&", "&")
        .replace(r"\~", "~")
        .replace(r"\$", "$")
    )


def _unescape_latex_code(code: str) -> str:
    return (
        code.replace(r"\_", "_")
        .replace(r"\#", "#")
        .replace(r"\%", "%")
        .replace(r"\&", "&")
        .replace(r"\$", "$")
        .replace(r"\{", "{")
        .replace(r"\}", "}")
        .replace(r"\~{}", "~")
        .replace(r"\textasciitilde{}", "~")
        .replace(r"\textasciicircum{}", "^")
        .replace(r"\textbackslash{}", "\\")
    )


def _replace_cmd_1arg(text: str, commands: tuple[str, ...], repl_fn) -> str:
    """Replace \\cmd{arg} (with balanced braces) across `text`."""
    pat = re.compile(r"\\(" + "|".join(re.escape(c) for c in commands) + r")(?![A-Za-z@])")
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = pat.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        arg = _read_braced_arg(text, m.end(), allow_ws=True)
        if arg is None:
            out.append(text[pos : m.end()])
            pos = m.end()
            continue
        out.append(text[pos : m.start()])
        out.append(repl_fn(m.group(1), arg[0]))
        pos = arg[1]
    return "".join(out)


def _replace_cmd_2args(text: str, commands: tuple[str, ...], repl_fn) -> str:
    """Replace \\cmd{arg1}{arg2} (with balanced braces) across `text`."""
    pat = re.compile(r"\\(" + "|".join(re.escape(c) for c in commands) + r")(?![A-Za-z@])")
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = pat.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        arg1 = _read_braced_arg(text, m.end(), allow_ws=True)
        if arg1 is None:
            out.append(text[pos : m.end()])
            pos = m.end()
            continue
        arg2 = _read_braced_arg(text, arg1[1], allow_ws=True)
        if arg2 is None:
            out.append(text[pos : m.end()])
            pos = m.end()
            continue
        out.append(text[pos : m.start()])
        out.append(repl_fn(m.group(1), arg1[0], arg2[0]))
        pos = arg2[1]
    return "".join(out)


def _plain_alt_text(md_caption: str, fallback: str) -> str:
    """Strip markdown formatting from a caption to produce clean alt text for ![alt](url)."""
    plain = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", md_caption)
    plain = re.sub(r"[*`#\[\]$]+", "", plain)
    plain = re.sub(r"\s+", " ", plain).strip()
    return (plain[:120] if plain else fallback)


def _format_figure_markdown(
    image_refs: list[tuple[str | None, bool, str]],
    caption_md: str,
) -> str:
    """Build clean Markdown for an illustration or figure block."""
    blocks: list[str] = []
    alt_fallback = _plain_alt_text(caption_md, "figure")
    for fname, is_img, orig_ref in image_refs:
        if not fname:
            continue
        url = f"{{{{OJ_ASSET:{fname}}}}}"
        if is_img:
            alt = alt_fallback or Path(orig_ref).stem or "figure"
            blocks.append(f"![{alt}]({url})")
        else:
            label = alt_fallback or Path(orig_ref).name or "그림"
            blocks.append(f"[그림 보기 (PDF): {label}]({url})")

    if blocks:
        if caption_md:
            blocks.append(f"*{caption_md}*")
        return "\n\n".join(blocks)
    if caption_md:
        return f"*[그림: {caption_md}]*"
    return ""


def _clean_latex_inline(
    s: str,
    *,
    resolver: _StatementAssetResolver | None = None,
    fig_state: dict | None = None,
    is_caption: bool = False,
) -> str:
    if not s or not s.strip():
        return ""
    if fig_state is None:
        fig_state = {"count": 0, "labels": {}}

    text = _strip_latex_comments(s)
    text, math_stash = _stash_latex_math(text)

    block_stash: list[str] = []
    code_stash: list[str] = []
    link_stash: list[str] = []

    def _stash_block(md_block: str) -> str:
        if not md_block:
            return ""
        idx = len(block_stash)
        block_stash.append(md_block)
        return f"\n\nOJTEXBLK{idx}X\n\n"

    def _stash_code(raw_code: str) -> str:
        unescaped = _unescape_latex_code(raw_code)
        # Use double backticks if the code itself contains a backtick
        if "`" in unescaped:
            rendered = f"`` {unescaped} ``"
        else:
            rendered = f"`{unescaped}`"
        idx = len(code_stash)
        code_stash.append(rendered)
        return f"OJTEXCODE{idx}X"

    def _stash_link(label_raw: str, url_raw: str) -> str:
        clean_url = _unescape_latex_url(url_raw)
        clean_lbl = _clean_latex_inline(
            _restore_math_in(label_raw), resolver=resolver, fig_state=fig_state, is_caption=True
        ) or clean_url
        idx = len(link_stash)
        link_stash.append(f"[{clean_lbl}]({clean_url})")
        return f"OJTEXLINK{idx}X"

    def _restore_math_in(fragment: str) -> str:
        return re.sub(
            r"OJTEXMATH(\d+)X",
            lambda m: math_stash[int(m.group(1))] if int(m.group(1)) < len(math_stash) else m.group(0),
            fragment,
        )

    # 1. Replace \illustration[opts]{width}{file}{caption} with balanced-brace parsing
    def _replace_illustrations(src: str) -> str:
        pat = re.compile(r"\\illustration(?![A-Za-z@])")
        out: list[str] = []
        pos = 0
        n = len(src)
        while pos < n:
            m = pat.search(src, pos)
            if not m:
                out.append(src[pos:])
                break
            cur = m.end()
            opt = _read_optional_arg(src, cur)
            if opt is not None:
                cur = opt[1]
            a_width = _read_braced_arg(src, cur)
            a_file = _read_braced_arg(src, a_width[1]) if a_width is not None else None
            if a_file is None:
                out.append(src[pos : m.end()])
                pos = m.end()
                continue
            # Third {caption} argument is optional in Kattis \illustration{width}{file}[{caption}]
            a_cap = _read_braced_arg(src, a_file[1])
            out.append(src[pos : m.start()])
            file_ref = a_file[0].strip()
            cap_md = ""
            if a_cap is not None:
                cap_raw = _restore_math_in(a_cap[0])
                cap_md = _clean_latex_inline(cap_raw, resolver=resolver, fig_state=fig_state, is_caption=True)
                pos = a_cap[1]
            else:
                pos = a_file[1]
            img_refs: list[tuple[str | None, bool, str]] = []
            if resolver is not None and file_ref:
                fname, is_img = resolver.resolve(file_ref)
                if fname:
                    img_refs.append((fname, is_img, file_ref))
            out.append(_stash_block(_format_figure_markdown(img_refs, cap_md)))
        return "".join(out)

    text = _replace_illustrations(text)

    # 2. Replace \begin{figure*}...\end{figure*} preserving all \includegraphics, \caption, and \label
    def _replace_figure_env(m: re.Match) -> str:
        inner = m.group(1)
        fig_state["count"] += 1
        fig_num = fig_state["count"]

        for lm in re.finditer(r"\\label\{([^{}]*)\}", inner):
            lbl = lm.group(1).strip()
            if lbl:
                fig_state["labels"][lbl] = fig_num

        # Extract all \includegraphics[opts]{file}
        img_refs: list[tuple[str | None, bool, str]] = []
        ig_pos = 0
        ig_pat = re.compile(r"\\includegraphics(?![A-Za-z@])")
        while True:
            igm = ig_pat.search(inner, ig_pos)
            if not igm:
                break
            cur = igm.end()
            opt = _read_optional_arg(inner, cur)
            if opt is not None:
                cur = opt[1]
            arg = _read_braced_arg(inner, cur)
            if arg is None:
                ig_pos = igm.end()
                continue
            file_ref = arg[0].strip()
            if resolver is not None and file_ref:
                fname, is_img = resolver.resolve(file_ref)
                if fname:
                    img_refs.append((fname, is_img, file_ref))
            ig_pos = arg[1]

        # Extract \caption[short]{long} with balanced braces
        cap_md = ""
        cm = re.search(r"\\caption(?![A-Za-z@])", inner)
        if cm:
            cur = cm.end()
            opt = _read_optional_arg(inner, cur)
            if opt is not None:
                cur = opt[1]
            carg = _read_braced_arg(inner, cur)
            if carg is not None:
                cap_raw = _restore_math_in(carg[0])
                cap_md = _clean_latex_inline(cap_raw, resolver=resolver, fig_state=fig_state, is_caption=True)

        return _stash_block(_format_figure_markdown(img_refs, cap_md))

    text = re.sub(
        r"\\begin\{figure\*?\}(?:\[[^\]]*\])?(.*?)\\end\{figure\*?\}",
        _replace_figure_env,
        text,
        flags=re.DOTALL,
    )

    # 3. Standalone \includegraphics outside figure environments
    def _replace_standalone_includegraphics(src: str) -> str:
        pat = re.compile(r"\\includegraphics(?![A-Za-z@])")
        out: list[str] = []
        pos = 0
        n = len(src)
        while pos < n:
            m = pat.search(src, pos)
            if not m:
                out.append(src[pos:])
                break
            cur = m.end()
            opt = _read_optional_arg(src, cur)
            if opt is not None:
                cur = opt[1]
            arg = _read_braced_arg(src, cur)
            if arg is None:
                out.append(src[pos : m.end()])
                pos = m.end()
                continue
            out.append(src[pos : m.start()])
            file_ref = arg[0].strip()
            if resolver is not None and file_ref:
                fname, is_img = resolver.resolve(file_ref)
                if fname:
                    out.append(_stash_block(_format_figure_markdown([(fname, is_img, file_ref)], "")))
            pos = arg[1]
        return "".join(out)

    text = _replace_standalone_includegraphics(text)

    # 4. Structure nested itemize / enumerate lists using markers
    if not is_caption:
        list_tok_re = re.compile(
            r"\\begin\{(itemize|enumerate)\}(?:\[[^\]]*\])?"
            r"|\\end\{(itemize|enumerate)\}"
            r"|\\item(?![A-Za-z@])"
        )
        list_stack: list[str] = []
        lout: list[str] = []
        lpos = 0
        ln = len(text)
        while lpos < ln:
            m = list_tok_re.search(text, lpos)
            if not m:
                lout.append(text[lpos:])
                break
            lout.append(text[lpos : m.start()])
            if m.group(1):  # \begin{itemize|enumerate}
                kind = "ol" if m.group(1) == "enumerate" else "ul"
                if not list_stack:
                    lout.append("\n\n")
                list_stack.append(kind)
                lpos = m.end()
            elif m.group(2):  # \end{itemize|enumerate}
                if list_stack:
                    list_stack.pop()
                if not list_stack:
                    lout.append("\n\n")
                else:
                    lout.append("\n")
                lpos = m.end()
            else:  # \item
                cur = m.end()
                opt_lbl = ""
                opt = _read_optional_arg(text, cur)
                if opt is not None:
                    opt_lbl = opt[0].strip()
                    cur = opt[1]
                depth = max(1, len(list_stack))
                kind = list_stack[-1] if list_stack else "ul"
                lbl_prefix = f"**{opt_lbl}** " if opt_lbl else ""
                # Trim trailing whitespace on previous chunk so adjacent \item lines don't create loose lists
                if lout:
                    lout[-1] = lout[-1].rstrip(" \t\n")
                lout.append(f"\nOJTEXITEM{depth}:{kind}X {lbl_prefix}")
                lpos = cur
        text = "".join(lout)

    # 5. Strip layout/boilerplate commands & containers
    text = re.sub(r"\\begin\{(?:center|quote|quotation|minipage)\}(?:\[[^\]]*\])?(?:\{[^{}]*\})?", "", text)
    text = re.sub(r"\\end\{(?:center|quote|quotation|minipage)\}", "", text)
    text = re.sub(r"\\(?:vspace|hspace)\*?\{[^{}]*\}", "", text)
    text = re.sub(r"\\label\{[^{}]*\}", "", text)
    text = re.sub(r"\\(?:centering|clearpage|newpage|medskip|bigskip|smallskip|hfill|vfill|noindent)\b", "", text)
    text = re.sub(r"\\par(?![A-Za-z@])", "\n\n", text)

    # 6. Links, URLs, footnotes, verbatim, and \texttt (BEFORE converting LaTeX quotes and dashes!)
    text = _replace_cmd_2args(
        text,
        ("href",),
        lambda _cmd, u, lbl: _stash_link(lbl, u),
    )
    text = _replace_cmd_1arg(
        text,
        ("url",),
        lambda _cmd, u: _stash_link(_unescape_latex_url(u), u),
    )
    text = _replace_cmd_1arg(
        text,
        ("footnote",),
        lambda _cmd, body: (
            f" *(참고: {_clean_latex_inline(_restore_math_in(body), resolver=resolver, fig_state=fig_state, is_caption=True)})*"
            if body.strip()
            else ""
        ),
    )

    # \verb|...|
    text = re.sub(r"\\verb\*?([^\s])(.*?)\1", lambda m: _stash_code(m.group(2)), text)

    # Handle single-quoted `\texttt{...}' and `\texttt x' cleanly before quote replacement
    # (prevents `` + ` collision that previously produced corrupted "X`')
    text = re.sub(
        r"(?<!`)`\\texttt\s+([A-Za-z0-9#._-])'",
        lambda m: _stash_code(m.group(1)),
        text,
    )
    # Replace `\texttt{...}' with stashed code span
    def _replace_single_quoted_texttt(src: str) -> str:
        pat = re.compile(r"(?<!`)`\\texttt(?![A-Za-z@])")
        out: list[str] = []
        pos = 0
        n = len(src)
        while pos < n:
            m = pat.search(src, pos)
            if not m:
                out.append(src[pos:])
                break
            arg = _read_braced_arg(src, m.end(), allow_ws=True)
            if arg is not None and arg[1] < n and src[arg[1]] == "'":
                out.append(src[pos : m.start()])
                out.append(_stash_code(arg[0]))
                pos = arg[1] + 1
            else:
                out.append(src[pos : m.end()])
                pos = m.end()
        return "".join(out)

    text = _replace_single_quoted_texttt(text)
    # Remaining \texttt{...} and unbraced \texttt x
    text = _replace_cmd_1arg(text, ("texttt", "ttfamily"), lambda _cmd, body: _stash_code(body))
    text = re.sub(r"\\texttt\s+([A-Za-z0-9])", lambda m: _stash_code(m.group(1)), text)

    # 7. LaTeX quotes (all Markdown backtick code spans are safely stashed in OJTEXCODE!)
    text = text.replace("``", '"').replace("''", '"')
    text = re.sub(r"`([^`\n']+)'", r"'\1'", text)

    # 8. Inline text formatting (balanced braces, multiple passes for nesting)
    for _ in range(3):
        prev = text
        text = _replace_cmd_1arg(text, ("textbf",), lambda _c, b: f"**{b}**")
        text = _replace_cmd_1arg(text, ("textit", "emph"), lambda _c, b: f"*{b}*")
        text = _replace_cmd_1arg(
            text,
            ("textsc", "textrm", "textsf", "underline", "mbox", "text"),
            lambda _c, b: b,
        )
        if text == prev:
            break

    # Convert inline LaTeX sectioning commands (e.g. \subsection*{Explanation...} inside BAPCtools statements)
    if not is_caption:
        text = re.sub(r"\\section\*?\{([^{}]*)\}", lambda m: f"\n\n### {m.group(1).strip()}\n\n", text)
        text = re.sub(r"\\subsection\*?\{([^{}]*)\}", lambda m: f"\n\n#### {m.group(1).strip()}\n\n", text)
        text = re.sub(r"\\subsubsection\*?\{([^{}]*)\}", lambda m: f"\n\n##### {m.group(1).strip()}\n\n", text)

    # 9. Escaped punctuation & special LaTeX symbols (outside math and code)
    text = re.sub(r"\\textcopyright(?:\{\})?", "©", text)
    text = re.sub(r"\\(?:texteuro|euro)(?:\{\})?", "€", text)
    if is_caption:
        text = re.sub(r"\\\\(?:\[[^\]]*\])?\s*", " · ", text)
    else:
        text = re.sub(r"\\\\(?:\[[^\]]*\])?", "\n", text)
    text = (
        text.replace(r"\_", "_")
        .replace(r"\#", "#")
        .replace(r"\%", "%")
        .replace(r"\&", "&")
        .replace(r"\$", "$")
        .replace(r"\{", "{")
        .replace(r"\}", "}")
        .replace(r"\,", " ")
        .replace(r"\ ", " ")
    )
    text = re.sub(r"(?<!\\)~", " ", text)
    text = text.replace("---", "—").replace("--", "–")

    # 10. Unwrap soft line breaks & strip indentation (prevents accidental 4-space <pre><code> blocks)
    if is_caption:
        cleaned = re.sub(r"\s+", " ", text).strip()
        cleaned = re.sub(r"(?:\s*·\s*){2,}", " · ", cleaned).strip(" ·")
    else:
        lines = text.splitlines()
        out_blocks: list[str] = []
        para_buf: list[str] = []
        in_list = False

        def _flush_para() -> None:
            if para_buf:
                out_blocks.append(" ".join(para_buf))
                para_buf.clear()

        for raw_ln in lines:
            ln = raw_ln.strip()
            if not ln:
                _flush_para()
                if in_list:
                    out_blocks.append("")
                    in_list = False
                continue

            m_item = re.match(r"^OJTEXITEM(\d+):(ul|ol)X\s*(.*)$", ln)
            if m_item:
                _flush_para()
                if not in_list and out_blocks and out_blocks[-1] != "":
                    out_blocks.append("")
                in_list = True
                depth = int(m_item.group(1))
                kind = m_item.group(2)
                bullet = "1. " if kind == "ol" else "- "
                indent = "    " * (depth - 1)
                para_buf.append(f"{indent}{bullet}{m_item.group(3)}".rstrip())
                continue

            if re.fullmatch(r"OJTEXBLK\d+X", ln):
                _flush_para()
                if in_list:
                    out_blocks.append("")
                    in_list = False
                if out_blocks and out_blocks[-1] != "":
                    out_blocks.append("")
                out_blocks.append(ln)
                out_blocks.append("")
                continue

            if ln.startswith("#"):
                _flush_para()
                if in_list:
                    out_blocks.append("")
                    in_list = False
                if out_blocks and out_blocks[-1] != "":
                    out_blocks.append("")
                out_blocks.append(ln)
                out_blocks.append("")
                continue

            if not para_buf and not in_list and out_blocks and out_blocks[-1] != "":
                out_blocks.append("")
            para_buf.append(ln)

        _flush_para()
        # Join list items with single newline and separate blocks with blank lines
        joined_lines: list[str] = []
        for blk in out_blocks:
            if blk == "":
                if joined_lines and joined_lines[-1] != "":
                    joined_lines.append("")
            else:
                joined_lines.append(blk)
        cleaned = "\n".join(joined_lines).strip()

    # 11. Restore stashed code spans, links, figure blocks, and math
    cleaned = re.sub(
        r"OJTEXCODE(\d+)X",
        lambda m: code_stash[int(m.group(1))] if int(m.group(1)) < len(code_stash) else m.group(0),
        cleaned,
    )
    cleaned = re.sub(
        r"OJTEXLINK(\d+)X",
        lambda m: link_stash[int(m.group(1))] if int(m.group(1)) < len(link_stash) else m.group(0),
        cleaned,
    )
    cleaned = re.sub(
        r"OJTEXBLK(\d+)X",
        lambda m: block_stash[int(m.group(1))] if int(m.group(1)) < len(block_stash) else m.group(0),
        cleaned,
    )
    cleaned = re.sub(
        r"OJTEXMATH(\d+)X",
        lambda m: math_stash[int(m.group(1))] if int(m.group(1)) < len(math_stash) else m.group(0),
        cleaned,
    )
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _parse_post_output_samples(
    tail: str,
    *,
    resolver: _StatementAssetResolver | None,
    fig_state: dict,
) -> str:
    """Convert BAPCtools post-Output \\nextsample / \\remainingsamples notes & figures into hint Markdown."""
    if not tail or not tail.strip():
        return ""
    marker_re = re.compile(r"\\(nextsample|remainingsamples)(?![A-Za-z@])")
    matches = list(marker_re.finditer(tail))
    if not matches:
        return _clean_latex_inline(tail, resolver=resolver, fig_state=fig_state)

    parts: list[str] = []
    leading = _clean_latex_inline(tail[: matches[0].start()], resolver=resolver, fig_state=fig_state)
    if leading:
        parts.append(leading)

    sample_idx = 0
    for idx, m in enumerate(matches):
        cmd = m.group(1)
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(tail)
        body = _clean_latex_inline(tail[start:end], resolver=resolver, fig_state=fig_state)
        if cmd == "nextsample":
            sample_idx += 1
            if body:
                parts.append(f"### 예제 {sample_idx} 설명\n\n{body}")
        else:
            if body:
                parts.append(body)

    return "\n\n".join(p for p in parts if p).strip()


def _parse_latex_statement(
    tex: str,
    *,
    raw_files: dict[str, bytes] | None = None,
    statement_path: str = "",
) -> tuple[str, str, str, str, str, dict[str, bytes]]:
    text = tex.replace("\r\n", "\n").replace("\r", "\n")
    text = _strip_latex_comments(text)

    inferred_title = ""
    m_title = re.search(r"\\problemname(?![A-Za-z@])", text)
    if m_title:
        arg = _read_braced_arg(text, m_title.end())
        if arg is not None:
            inferred_title = arg[0].strip()
            text = text[: m_title.start()] + text[arg[1] :]

    m_doc = re.search(r"\\begin\{document\}(.*?)\\end\{document\}", text, flags=re.DOTALL)
    if m_doc:
        text = m_doc.group(1)

    text = _expand_latex_macros(text)

    resolver = _StatementAssetResolver(raw_files, statement_path=statement_path)
    fig_state: dict = {"count": 0, "labels": {}}

    # Check if BAPCtools/ICPC block environments (\begin{Input}...\end{Input}, etc.) are used
    env_re = re.compile(
        r"\\begin\{(Input|Output|Notes?|Hints?|Interaction|Explanation|Constraints|Scoring|Samples?)\}"
        r"(.*?)\\end\{\1\}",
        flags=re.DOTALL | re.IGNORECASE,
    )
    env_matches = list(env_re.finditer(text))

    desc_parts: list[str] = []
    input_parts: list[str] = []
    output_parts: list[str] = []
    hint_parts: list[str] = []

    if env_matches:
        # Process text sequentially: before Input/Output -> description; after Output -> hint (sample notes/figures)
        seen_output = False
        cursor = 0
        for m in env_matches:
            between = text[cursor : m.start()]
            if between.strip():
                if seen_output:
                    hint_chunk = _parse_post_output_samples(between, resolver=resolver, fig_state=fig_state)
                    if hint_chunk:
                        hint_parts.append(hint_chunk)
                else:
                    desc_chunk = _clean_latex_inline(between, resolver=resolver, fig_state=fig_state)
                    if desc_chunk:
                        desc_parts.append(desc_chunk)

            env_name = m.group(1).strip().lower()
            body = _clean_latex_inline(m.group(2), resolver=resolver, fig_state=fig_state)
            if env_name == "input":
                if body:
                    input_parts.append(body)
            elif env_name == "output":
                seen_output = True
                if body:
                    output_parts.append(body)
            elif env_name in ("sample", "samples"):
                pass
            elif env_name in ("note", "notes", "hint", "hints", "explanation", "constraints", "scoring"):
                if body:
                    hint_parts.append(body)
            else:
                if body:
                    desc_parts.append(f"### {m.group(1).strip()}\n\n{body}")
            cursor = m.end()

        tail = text[cursor:]
        if tail.strip():
            if seen_output:
                hint_chunk = _parse_post_output_samples(tail, resolver=resolver, fig_state=fig_state)
                if hint_chunk:
                    hint_parts.append(hint_chunk)
            else:
                desc_chunk = _clean_latex_inline(tail, resolver=resolver, fig_state=fig_state)
                if desc_chunk:
                    desc_parts.append(desc_chunk)
    else:
        # Classic \section*{...} or standalone \Input / \Output format
        text = re.sub(r"^\\(Input|Output|Notes?)\s*$", r"\\section*{\1}", text, flags=re.MULTILINE)
        sec_re = re.compile(r"\\(?:sub)?section\*?\{([^{}]*)\}")
        matches = list(sec_re.finditer(text))
        if not matches:
            desc_clean = _clean_latex_inline(text, resolver=resolver, fig_state=fig_state)
            if desc_clean:
                desc_parts.append(desc_clean)
        else:
            intro = _clean_latex_inline(text[: matches[0].start()], resolver=resolver, fig_state=fig_state)
            if intro:
                desc_parts.append(intro)

            for idx, m in enumerate(matches):
                raw_heading = m.group(1).strip()
                name = raw_heading.lower()
                start = m.end()
                end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
                raw_body = text[start:end]
                if name in ("sample", "samples", "example", "examples", "sample input", "sample output", "예제"):
                    continue
                body = _clean_latex_inline(raw_body, resolver=resolver, fig_state=fig_state)
                if not body:
                    continue
                if name in ("input", "input specification", "input format", "입력"):
                    input_parts.append(body)
                elif name in ("output", "output specification", "output format", "출력"):
                    output_parts.append(body)
                elif name in (
                    "note",
                    "notes",
                    "hint",
                    "hints",
                    "explanation",
                    "explanation of samples",
                    "explanation of sample inputs",
                    "sample explanation",
                    "scoring",
                    "constraints",
                    "힌트",
                    "노트",
                    "참고",
                    "제한",
                ):
                    hint_parts.append(body)
                else:
                    desc_parts.append(f"### {raw_heading}\n\n{body}")

    def _resolve_refs(md_text: str) -> str:
        if not md_text or "\\ref{" not in md_text:
            return md_text
        labels = fig_state["labels"]
        return re.sub(
            r"\\ref\{([^{}]*)\}",
            lambda m: str(labels[m.group(1).strip()]) if m.group(1).strip() in labels else "",
            md_text,
        )

    description = _resolve_refs("\n\n".join(p for p in desc_parts if p))
    input_spec = _resolve_refs("\n\n".join(p for p in input_parts if p))
    output_spec = _resolve_refs("\n\n".join(p for p in output_parts if p))
    hint = _resolve_refs("\n\n".join(p for p in hint_parts if p))

    return inferred_title, description, input_spec, output_spec, hint, resolver.collected


class _HTMLToMarkdownParser(HTMLParser):
    _SKIP_TAGS = frozenset({"script", "style", "head"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if t == "h1":
            self.parts.append("\n\n# ")
        elif t == "h2":
            self.parts.append("\n\n## ")
        elif t in ("h3", "h4"):
            self.parts.append("\n\n### ")
        elif t in ("p", "div", "section"):
            self.parts.append("\n\n")
        elif t == "br":
            self.parts.append("\n")
        elif t == "li":
            self.parts.append("\n- ")
        elif t == "code":
            self.parts.append("`")
        elif t == "pre":
            self.parts.append("\n\n```\n")
        elif t in ("strong", "b"):
            self.parts.append("**")
        elif t in ("em", "i"):
            self.parts.append("*")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if t in ("h1", "h2", "h3", "h4", "p", "div", "section"):
            self.parts.append("\n\n")
        elif t == "code":
            self.parts.append("`")
        elif t == "pre":
            self.parts.append("\n```\n\n")
        elif t in ("strong", "b"):
            self.parts.append("**")
        elif t in ("em", "i"):
            self.parts.append("*")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)


def _parse_html_statement(raw_html: str) -> tuple[str, str, str, str, str]:
    parser = _HTMLToMarkdownParser()
    parser.feed(raw_html)
    parser.close()
    md_text = re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip()
    return _split_markdown_sections(md_text)


_PDF_SECTION_HEADING_RE = re.compile(
    r"^(Input|Output|Notes?|Hints?|Explanation(?: of Samples?)?|"
    r"Sample\s+(?:Input|Output)(?:\s+\d+)?(?:\s+Sample\s+(?:Input|Output)(?:\s+\d+)?)?|"
    r"입력|출력|힌트|노트|참고|예제(?:\s*입력|\s*출력)?(?:\s*\d+)?)$",
    re.IGNORECASE,
)


def _parse_plain_statement_text(raw_text: str) -> tuple[str, str, str, str, str]:
    """Split extracted plain/PDF statement text into (title, desc, input_spec, output_spec, hint)."""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n\n")
    lines = [ln.rstrip() for ln in text.splitlines()]

    # Trim common ICPC/BAPCtools PDF header lines at the very top (e.g., "Problem A", "Time limit: 2 seconds")
    inferred_title = ""
    start_idx = 0
    while start_idx < len(lines) and not lines[start_idx].strip():
        start_idx += 1
    if start_idx < len(lines) and re.match(r"^Problem\s+[A-Z0-9]+\b", lines[start_idx].strip()):
        start_idx += 1
        while start_idx < len(lines) and not lines[start_idx].strip():
            start_idx += 1
        if start_idx < len(lines) and len(lines[start_idx].strip()) <= 100:
            inferred_title = lines[start_idx].strip()
            start_idx += 1
        while start_idx < len(lines):
            s = lines[start_idx].strip()
            if not s or re.match(r"^(?:Time|Memory)\s+limit\s*:", s, re.IGNORECASE):
                start_idx += 1
                continue
            break

    sections: dict[str, list[str]] = {"desc": [], "input": [], "output": [], "hint": []}
    current = "desc"
    skip_samples = False

    for ln in lines[start_idx:]:
        stripped = ln.strip()
        m = _PDF_SECTION_HEADING_RE.match(stripped)
        if m:
            head = m.group(1).lower()
            if head.startswith(("sample", "예제")):
                skip_samples = True
                continue
            skip_samples = False
            if head in ("input", "입력"):
                current = "input"
            elif head in ("output", "출력"):
                current = "output"
            else:
                current = "hint"
            continue
        if skip_samples:
            continue
        # Drop common contest page footers like "NWERC 2025 Problem A: Arcade Crane" or lone page numbers
        if re.match(r"^\d+$", stripped) and len(stripped) <= 2:
            continue
        sections[current].append(ln)

    def _join_block(block_lines: list[str]) -> str:
        joined = "\n".join(block_lines).strip()
        return re.sub(r"\n{3,}", "\n\n", joined)

    return (
        inferred_title,
        _join_block(sections["desc"]),
        _join_block(sections["input"]),
        _join_block(sections["output"]),
        _join_block(sections["hint"]),
    )


def _extract_pdf_statement(pdf_bytes: bytes) -> tuple[str, str, str, str, str] | None:
    """Best-effort PDF text extraction using system `pdftotext` when no .md/.tex/.html/.txt statement exists."""
    pdftotext_bin = shutil.which("pdftotext")
    if not pdftotext_bin or not pdf_bytes:
        return None
    try:
        proc = subprocess.run(
            [pdftotext_bin, "-enc", "UTF-8", "-", "-"],
            input=pdf_bytes,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    extracted = proc.stdout.decode("utf-8", "replace").strip()
    if not extracted:
        return None
    parsed = _parse_plain_statement_text(extracted)
    if not any(parsed[1:]):
        return None
    return parsed


def _pick_preferred_statement(
    files: dict[str, bytes],
    exts: tuple[str, ...],
    *,
    require_statement_name: bool = False,
) -> tuple[str, bytes] | None:
    """Find the best statement file matching `exts` across statement/, problem_statement/, and problem root."""
    dir_candidates: list[str] = []
    root_candidates: list[str] = []

    for path in files:
        pl = path.lower()
        if not any(pl.endswith(ext) for ext in exts):
            continue
        name = pl.rsplit("/", 1)[-1]
        if any(pl.startswith(d) for d in _STATEMENT_DIRS):
            if require_statement_name and not any(name.startswith(pref) for pref in _STATEMENT_ROOT_PREFIXES):
                continue
            dir_candidates.append(path)
        elif "/" not in pl and any(pl.startswith(pref) for pref in _STATEMENT_ROOT_PREFIXES):
            root_candidates.append(path)

    # Filter out auxiliary files (solution.tex, problem-slide.tex, figure.pdf, etc.)
    def _is_aux(path: str) -> bool:
        name = path.rsplit("/", 1)[-1].lower()
        return any(name.startswith(pref) for pref in _STATEMENT_SKIP_PREFIXES)

    all_candidates = dir_candidates + root_candidates
    non_aux = [p for p in all_candidates if not _is_aux(p)]
    if require_statement_name:
        candidates = non_aux
    else:
        candidates = non_aux if non_aux else all_candidates
    if not candidates:
        return None

    def rank(path: str) -> tuple[int, int, int, str]:
        pl = path.lower()
        name = pl.rsplit("/", 1)[-1]
        if ".ko." in name or "/ko/" in pl:
            lang_rank = 0
        elif (name.startswith("problem.") or name.startswith("statement.")) and name.count(".") == 1 and "/en/" not in pl:
            lang_rank = 1
        elif ".en." in name or "/en/" in pl:
            lang_rank = 2
        else:
            lang_rank = 3

        if name.startswith("problem"):
            name_rank = 0
        elif name.startswith("statement"):
            name_rank = 1
        else:
            name_rank = 2

        if pl.startswith(("statement/", "problem_statement/")):
            loc_rank = 0
        elif "/" in pl:
            loc_rank = 1
        else:
            loc_rank = 2

        return (lang_rank, name_rank, loc_rank, path)

    candidates.sort(key=rank)
    best = candidates[0]
    return best, files[best]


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
    """Parse output_validators/ (legacy) or output_validator/ (ICPC 2023-07) into validator tuple."""
    val_entries: dict[str, bytes] = {}
    matched_dir = "output_validators/"
    for path, content in files.items():
        for vdir in _OUTPUT_VALIDATOR_DIRS:
            if path.startswith(vdir):
                rel = path[len(vdir) :]
                if rel and not rel.endswith("/"):
                    val_entries[rel] = content
                    matched_dir = vdir
                break

    if not val_entries:
        if wants_custom:
            raise PackageImportError(
                "스페셜 저지 파싱",
                "problem.yaml에 커스텀 채점(validation: custom)이 설정되어 있지만 "
                "output_validators/ (또는 output_validator/) 디렉토리에 validator 파일이 없습니다.",
            )
        return False, "python3", "", "", ""

    # Strip single validator subdirectory name (e.g., output_validators/my_checker/...)
    first_parts = {p.split("/", 1)[0] for p in val_entries if "/" in p}
    has_root_files = any("/" not in p for p in val_entries)
    if not has_root_files and len(first_parts) == 1:
        sub = next(iter(first_parts)) + "/"
        val_entries = {p[len(sub) :]: c for p, c in val_entries.items()}

    # Ignore documentation/build-artifact clutter if actual source/script files exist
    _SAFE_VAL_SEG_RE = re.compile(r"^[A-Za-z0-9._+-]+$")
    cleaned: dict[str, bytes] = {}
    total_size = 0
    for rel, content in sorted(val_entries.items()):
        name = rel.rsplit("/", 1)[-1]
        if name.lower().startswith("readme") or name in (".gitignore", "testdata.yaml") or name.endswith((".o", ".pyc")):
            continue
        segs = rel.split("/")
        if any(not s or s in (".", "..") or not _SAFE_VAL_SEG_RE.match(s) for s in segs):
            raise PackageImportError(
                "스페셜 저지 파싱",
                f"허용되지 않는 validator 파일명이 포함되어 있습니다: {rel}",
            )
        if b"\x00" in content:
            raise PackageImportError(
                "스페셜 저지 파싱",
                f"{matched_dir}{rel} 파일은 바이너리입니다. "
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
            quoted_srcs = " ".join(shlex.quote(s) for s in sorted(cpp_sources))
            auto_build = (
                "#!/bin/sh\nset -e\ncd \"$(dirname \"$0\")\"\n"
                f"if g++ -O2 -std=gnu++20 -Wall -pipe -static -o run -- {quoted_srcs} 2>/dev/null; then exit 0; fi\n"
                f"if g++ -O2 -std=gnu++20 -Wall -pipe -o run -- {quoted_srcs} 2>/dev/null; then exit 0; fi\n"
                f"if g++ -O2 -std=gnu++17 -Wall -pipe -static -o run -- {quoted_srcs} 2>/dev/null; then exit 0; fi\n"
                f"exec g++ -O2 -std=gnu++17 -Wall -pipe -o run -- {quoted_srcs}\n"
            )
            bundle.append({
                "filename": "build",
                "content_b64": base64.b64encode(auto_build.encode("utf-8")).decode("ascii"),
                "is_executable": True,
            })
        elif len(py_sources) == 1:
            q_py = shlex.quote(py_sources[0])
            auto_run = f"#!/bin/sh\ncd \"$(dirname \"$0\")\"\nexec python3 -- {q_py} \"$@\"\n"
            bundle.append({
                "filename": "run",
                "content_b64": base64.b64encode(auto_run.encode("utf-8")).decode("ascii"),
                "is_executable": True,
            })
        elif len(sh_sources) == 1:
            q_sh = shlex.quote(sh_sources[0])
            auto_run = f"#!/bin/sh\ncd \"$(dirname \"$0\")\"\nexec sh -- {q_sh} \"$@\"\n"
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


# --------------------------------------------------------------------------- ZIP reading & structure detection


def _normalize_zip_path(raw_filename: str) -> list[str] | None:
    path_norm = raw_filename.replace("\\", "/").lstrip("/")
    if path_norm.startswith("./"):
        path_norm = path_norm[2:]
    parts = [p for p in path_norm.split("/") if p]
    if not parts or "__MACOSX" in parts or parts[-1] == ".DS_Store":
        return None
    if any(p == ".." or "\x00" in p for p in parts):
        raise PackageImportError("패키지 검증", f"허용되지 않는 파일 경로가 포함되어 있습니다: {raw_filename}")
    return parts


_ZIP_READ_CHUNK = 64 * 1024


def read_zip_member_bounded(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    max_file_bytes: int,
    max_total_bytes: int | None = None,
    counters: dict[str, int] | None = None,
) -> bytes:
    """Decompress a ZIP entry in bounded chunks, enforcing actual decompressed byte limits (prevents ZIP bombs)."""
    if info.file_size > max_file_bytes:
        raise ValueError("file_limit")
    if max_total_bytes is not None and counters is not None:
        if counters["uncompressed"] + info.file_size > max_total_bytes:
            raise ValueError("total_limit")

    chunks: list[bytes] = []
    file_read = 0
    with zf.open(info, "r") as fp:
        while True:
            rem = max_file_bytes - file_read + 1
            if max_total_bytes is not None and counters is not None:
                rem = min(rem, max_total_bytes - counters["uncompressed"] + 1)
            chunk = fp.read(min(_ZIP_READ_CHUNK, max(1, rem)))
            if not chunk:
                break
            file_read += len(chunk)
            if file_read > max_file_bytes:
                raise ValueError("file_limit")
            if max_total_bytes is not None and counters is not None:
                counters["uncompressed"] += len(chunk)
                if counters["uncompressed"] > max_total_bytes:
                    raise ValueError("total_limit")
            chunks.append(chunk)
    return b"".join(chunks)


def _read_zip_files(
    raw_zip: bytes,
    *,
    max_upload_bytes: int,
    max_files: int,
    max_uncompressed_bytes: int,
    max_single_file_bytes: int | None = None,
    state: dict[str, int] | None = None,
) -> dict[str, bytes]:
    if not raw_zip:
        raise PackageImportError("패키지 검증", "업로드된 ZIP 파일이 비어 있습니다.")
    if len(raw_zip) > max_upload_bytes:
        raise PackageImportError(
            "패키지 검증",
            f"ZIP 파일 크기는 최대 {max_upload_bytes // (1024 * 1024)}MB 까지 허용됩니다.",
        )
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_zip))
    except zipfile.BadZipFile:
        raise PackageImportError("패키지 검증", "올바른 ZIP 압축 파일이 아닙니다.")

    per_file_limit = max_single_file_bytes if max_single_file_bytes is not None else config.MAX_TESTCASE_FILE_BYTES
    counters = state if state is not None else {"files": 0, "uncompressed": 0}
    raw_files: dict[str, bytes] = {}
    for info in zf.infolist():
        if info.is_dir():
            continue
        parts = _normalize_zip_path(info.filename)
        if not parts:
            continue

        counters["files"] += 1
        if counters["files"] > max_files:
            raise PackageImportError("패키지 검증", f"ZIP 내 파일 수는 최대 {max_files}개까지 허용됩니다.")
        is_nested_zip = parts[-1].lower().endswith(".zip")
        effective_file_limit = max_upload_bytes if (is_nested_zip and max_single_file_bytes is not None) else per_file_limit
        try:
            raw_files["/".join(parts)] = read_zip_member_bounded(
                zf,
                info,
                max_file_bytes=effective_file_limit,
                max_total_bytes=max_uncompressed_bytes,
                counters=counters,
            )
        except (zipfile.BadZipFile, RuntimeError):
            raise PackageImportError(
                "패키지 검증",
                f"손상되었거나 암호화된 ZIP 항목이 포함되어 있습니다: {info.filename}",
            ) from None
        except ValueError as e:
            if str(e) == "file_limit":
                raise PackageImportError(
                    "패키지 검증",
                    f"개별 파일({info.filename}) 크기가 제한({effective_file_limit // (1024 * 1024)}MB)을 초과합니다.",
                ) from None
            raise PackageImportError(
                "패키지 검증",
                f"압축 해제 총 크기가 제한({max_uncompressed_bytes // (1024 * 1024)}MB)을 초과합니다.",
            ) from None

    if not raw_files:
        raise PackageImportError("패키지 검증", "ZIP 파일 안에 유효한 파일이 없습니다.")
    return raw_files


def _strip_single_wrapper(
    raw_files: dict[str, bytes], *, preserve_dirs: set[str] | None = None
) -> tuple[dict[str, bytes], str]:
    """Strip a single wrapper root directory if present; return (stripped_files, wrapper_dir_name)."""
    keep = preserve_dirs or set()
    top_dirs = {p.split("/", 1)[0] for p in raw_files if "/" in p}
    has_root_file = any("/" not in p for p in raw_files)
    if not has_root_file and len(top_dirs) == 1:
        only_dir = next(iter(top_dirs))
        if only_dir not in keep:
            prefix = only_dir + "/"
            return {p[len(prefix) :]: c for p, c in raw_files.items()}, only_dir
    return raw_files, ""


def _strip_single_wrapper_paths(paths: list[str], *, preserve_dirs: set[str] | None = None) -> tuple[list[str], str]:
    keep = preserve_dirs or set()
    top_dirs = {p.split("/", 1)[0] for p in paths if "/" in p}
    has_root_file = any("/" not in p for p in paths)
    if not has_root_file and len(top_dirs) == 1:
        only_dir = next(iter(top_dirs))
        if only_dir not in keep:
            prefix = only_dir + "/"
            return [p[len(prefix) :] for p in paths], only_dir
    return paths, ""


def _is_contest_layout(paths: list[str]) -> bool:
    """Determine whether normalized ZIP file paths represent a multi-problem contest bundle."""
    if not paths:
        return False

    norm_paths, _ = _strip_single_wrapper_paths(paths, preserve_dirs=_STANDARD_TOP_DIRS)
    path_set = set(norm_paths)

    # Explicit single-problem root markers take precedence.
    if any(m in path_set for m in _PROBLEM_MARKER_FILES):
        return False

    # Explicit contest metadata files at root.
    if any(m in path_set for m in (*_PROBLEMS_YAML_NAMES, *_CONTEST_META_YAML_NAMES, *_CONTEST_META_INI_NAMES)):
        return True

    # Check subdirectories (at root or under `problems/`) containing problem markers.
    problem_dirs: set[str] = set()
    nested_zips: set[str] = set()
    for p in norm_paths:
        parts = p.split("/")
        if len(parts) == 1 and parts[0].lower().endswith(".zip"):
            nested_zips.add(parts[0])
        elif len(parts) == 2 and parts[0].lower() == "problems" and parts[1].lower().endswith(".zip"):
            nested_zips.add(p)
        elif len(parts) == 2 and parts[1] in _PROBLEM_MARKER_FILES:
            problem_dirs.add(parts[0])
        elif len(parts) == 3 and parts[0].lower() == "problems" and parts[2] in _PROBLEM_MARKER_FILES:
            problem_dirs.add(f"{parts[0]}/{parts[1]}")

    if len(problem_dirs) >= 2:
        return True
    if nested_zips:
        return True
    # Single problem nested inside `problems/<slug>/problem.yaml` (without root problem.yaml)
    if len(problem_dirs) == 1 and next(iter(problem_dirs)).lower().startswith("problems/"):
        return True
    return False


def is_contest_package_zip(raw_zip: bytes) -> bool:
    """Fast check (inspecting only ZIP central directory) for whether a ZIP is a contest bundle."""
    if not raw_zip:
        return False
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_zip))
    except zipfile.BadZipFile:
        return False

    paths: list[str] = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        try:
            parts = _normalize_zip_path(info.filename)
        except PackageImportError:
            return False
        if parts:
            paths.append("/".join(parts))
    return _is_contest_layout(paths)


# --------------------------------------------------------------------------- Shared single-problem file parser


def _parse_package_files(
    raw_files: dict[str, bytes],
    *,
    source_override: str = "",
    contest_source: str = "",
    inferred_source: str = "",
    problem_meta: dict | None = None,
    problem_key: str = "",
) -> ParsedPackage:
    """Parse an already-extracted single problem's file map into a ParsedPackage."""
    if not raw_files:
        raise PackageImportError("패키지 검증", "문제 패키지에 유효한 파일이 없습니다.")

    # Strip a single wrapper root directory if present (e.g., my_problem/problem.yaml)
    raw_files, _ = _strip_single_wrapper(raw_files, preserve_dirs=_STANDARD_TOP_DIRS)

    pmeta = problem_meta or {}
    label = str(pmeta.get("label") or pmeta.get("letter") or "").strip()
    rgb = str(pmeta.get("rgb") or pmeta.get("color") or "").strip()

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
    ojoj_meta = _parse_ojoj_meta(raw_files, yaml_meta)

    # 2. Problem statement (supports statement/, problem_statement/, statements/, and root problem.*)
    warnings: list[str] = []
    inferred_title = ""
    description = input_spec = output_spec = hint = ""
    statement_assets: dict[str, bytes] = {}
    statement_pdf = ""
    prefer_pdf = False

    split_sections = _load_split_markdown_sections(raw_files)
    md_pick = _pick_preferred_statement(raw_files, (".md", ".markdown"))
    tex_pick = _pick_preferred_statement(raw_files, (".tex",))
    html_pick = _pick_preferred_statement(raw_files, (".html", ".htm"))
    txt_pick = _pick_preferred_statement(raw_files, (".txt",))
    pdf_pick = _pick_preferred_statement(raw_files, (".pdf",), require_statement_name=True)

    split_note = ""
    if split_sections is not None:
        description = split_sections["description"]
        input_spec = split_sections["input"]
        output_spec = split_sections["output"]
        hint = split_sections["hint"]
        split_note = split_sections["note"]
        statement_assets = split_sections["assets"]
    elif md_pick is not None:
        md_resolver = _StatementAssetResolver(raw_files, statement_path=md_pick[0])
        md_text = _rewrite_markdown_local_images(md_pick[1].decode("utf-8", "replace"), md_resolver)
        inferred_title, description, input_spec, output_spec, hint = _split_markdown_sections(md_text)
        statement_assets = md_resolver.collected
    elif tex_pick is not None:
        inferred_title, description, input_spec, output_spec, hint, statement_assets = _parse_latex_statement(
            tex_pick[1].decode("utf-8", "replace"),
            raw_files=raw_files,
            statement_path=tex_pick[0],
        )
    elif html_pick is not None:
        inferred_title, description, input_spec, output_spec, hint = _parse_html_statement(
            html_pick[1].decode("utf-8", "replace")
        )
    elif txt_pick is not None:
        inferred_title, description, input_spec, output_spec, hint = _parse_plain_statement_text(
            txt_pick[1].decode("utf-8", "replace")
        )
    elif pdf_pick is not None:
        prefer_pdf = True
        extracted_pdf = _extract_pdf_statement(pdf_pick[1])
        if extracted_pdf is not None:
            inferred_title, description, input_spec, output_spec, hint = extracted_pdf
            warnings.append(
                f"본문이 PDF({pdf_pick[0]})로만 제공되어 PDF 뷰어로 기본 표시하며, 텍스트도 함께 추출했습니다."
            )
        else:
            warnings.append(f"본문이 PDF({pdf_pick[0]})로만 제공되어 PDF 뷰어로 표시합니다.")

    # Always preserve the original statement PDF as an asset when present in the package (verify PDF signature)
    if (
        pdf_pick is not None
        and pdf_pick[1]
        and pdf_pick[1].startswith(b"%PDF-")
        and len(pdf_pick[1]) <= assets.MAX_ASSET_BYTES
    ):
        cand_pdf_name = assets.sanitize_filename(Path(pdf_pick[0]).name) or "statement.pdf"
        if not cand_pdf_name.lower().endswith(".pdf"):
            cand_pdf_name = "statement.pdf"
        if cand_pdf_name in statement_assets and statement_assets[cand_pdf_name] != pdf_pick[1]:
            cand_pdf_name = "statement.pdf"
        statement_assets[cand_pdf_name] = pdf_pick[1]
        statement_pdf = cand_pdf_name
    elif pdf_pick is not None:
        prefer_pdf = False
        warnings.append(f"PDF 지문({pdf_pick[0]})이 올바른 PDF 형식(%PDF-)이 아니어서 제외했습니다.")

    # Resolve title: problem.yaml -> domjudge-problem.ini -> oj.yaml title -> problems.yaml -> statement title
    title = _extract_localized_text(yaml_meta.get("name"))
    if not title:
        title = (
            ini_meta.get("name")
            or str(ojoj_meta.get("title") or "").strip()
            or _extract_localized_text(pmeta.get("name"))
            or inferred_title
            or ""
        ).strip()
    if not title:
        raise PackageImportError(
            "메타데이터 파싱",
            "문제 제목(name)을 찾을 수 없습니다. problem.yaml 또는 domjudge-problem.ini에 name을 입력해 주세요.",
        )

    # Resolve source, license, source_url
    effective_source_override = source_override or str(ojoj_meta.get("source_text") or ojoj_meta.get("source") or "").strip()
    source, license_display, source_url = _resolve_source(
        source_override=effective_source_override,
        yaml_meta=yaml_meta,
        contest_source=contest_source,
        inferred_source=inferred_source,
        label=label,
    )

    ojoj_source_group_raw = ojoj_meta.get("source_group") or ojoj_meta.get("source_path")
    ojoj_source_group_path = _extract_ojoj_source_group(ojoj_source_group_raw)
    if not ojoj_source_group_path and source:
        ojoj_source_group_path = src_svc.parse_source_path(source)
    ojoj_source_code = str(ojoj_meta.get("source_code") or "").strip() or label or src_svc.extract_source_code(source)
    ojoj_author = _extract_ojoj_author(ojoj_meta.get("authors") or ojoj_meta.get("author"))
    ojoj_note = str(ojoj_meta.get("note") or split_note or "").replace("\r\n", "\n")
    ojoj_category = _extract_ojoj_category(ojoj_meta.get("category"))
    ojoj_is_public = _parse_ojoj_bool(ojoj_meta.get("is_public"))
    if ojoj_is_public is None and ojoj_meta.get("visibility") is not None:
        vis = str(ojoj_meta.get("visibility") or "").strip().lower()
        if vis in ("public", "공개"):
            ojoj_is_public = True
        elif vis in ("private", "비공개"):
            ojoj_is_public = False
    ojoj_is_preparing = _parse_ojoj_bool(ojoj_meta.get("is_preparing"))
    if ojoj_is_preparing is None and ojoj_meta.get("judge_status") is not None:
        js = str(ojoj_meta.get("judge_status") or "").strip().lower()
        if js in ("preparing", "채점 준비중", "준비중"):
            ojoj_is_preparing = True
        elif js in ("ready", "준비 완료", "정상"):
            ojoj_is_preparing = False
    ojoj_no_extra_time = _parse_ojoj_bool(ojoj_meta.get("no_extra_time"))
    ojoj_prefer_pdf = _parse_ojoj_bool(ojoj_meta.get("prefer_pdf"))
    ojoj_allowed_languages = _extract_ojoj_allowed_languages(ojoj_meta.get("allowed_languages"))

    # Resolve time & memory limits (with problems.yaml fallback)
    limits = yaml_meta.get("limits") if isinstance(yaml_meta.get("limits"), dict) else {}
    fallback_tl = pmeta.get("time_limit") or pmeta.get("timelimit")
    raw_tl = (
        ini_meta.get("timelimit")
        or limits.get("time_limit")
        or limits.get("timelimit")
        or yaml_meta.get("timelimit")
        or yaml_meta.get("time_limit")
        or fallback_tl
    )
    try:
        tl_sec = float(raw_tl) if raw_tl not in (None, "") else 1.0
    except (ValueError, TypeError):
        raise PackageImportError("메타데이터 파싱", f"시간 제한(timelimit) 값이 올바르지 않습니다: '{raw_tl}'")
    time_limit_ms = int(round(tl_sec * 1000))
    if not (10 <= time_limit_ms <= 60000):
        raise PackageImportError("메타데이터 파싱", f"시간 제한은 0.01초 ~ 60초 사이여야 합니다. (입력값: {tl_sec}초)")

    fallback_mem = pmeta.get("memory_limit") or pmeta.get("memory")
    raw_mem = (
        limits.get("memory")
        or limits.get("memory_limit")
        or ini_meta.get("memlimit")
        or ini_meta.get("memory_limit")
        or fallback_mem
    )
    try:
        memory_limit_mb = int(float(raw_mem)) if raw_mem not in (None, "") else 256
    except (ValueError, TypeError):
        raise PackageImportError("메타데이터 파싱", f"메모리 제한(memory) 값이 올바르지 않습니다: '{raw_mem}'")
    if not (16 <= memory_limit_mb <= 4096):
        raise PackageImportError("메타데이터 파싱", f"메모리 제한은 16MB ~ 4096MB 사이여야 합니다. (입력값: {memory_limit_mb}MB)")

    # Resolve validation mode & output_validators/
    validation_str = str(yaml_meta.get("validation") or "").strip().lower()
    validation_tokens = set(validation_str.split())
    type_raw = yaml_meta.get("type")
    if isinstance(type_raw, list):
        type_tokens = {str(t).strip().lower() for t in type_raw}
    else:
        type_tokens = set(str(type_raw or "").strip().lower().split())

    is_interactive = "interactive" in validation_tokens or "interactive" in type_tokens
    is_multipass = bool({"multi-pass", "multipass"} & (validation_tokens | type_tokens))
    raw_passes = (
        limits.get("validation_passes")
        or limits.get("pass_limit")
        or yaml_meta.get("validation_passes")
        or yaml_meta.get("pass_limit")
    )
    if raw_passes not in (None, ""):
        try:
            pass_limit = int(raw_passes)
        except (ValueError, TypeError):
            raise PackageImportError("메타데이터 파싱", f"패스 수 제한(validation_passes) 값이 올바르지 않습니다: '{raw_passes}'")
        if not (1 <= pass_limit <= 100):
            raise PackageImportError("메타데이터 파싱", f"패스 수 제한은 1 ~ 100 사이여야 합니다. (입력값: {pass_limit})")
        if is_multipass and pass_limit < 2:
            pass_limit = 2
    elif is_multipass:
        pass_limit = 2
    else:
        pass_limit = 1

    wants_custom = (
        ("custom" in validation_tokens)
        or bool(ini_meta.get("special_compare"))
        or is_interactive
        or (pass_limit > 1)
    )
    is_spj, val_lang, val_code, val_filename, val_files_json = _parse_output_validators(raw_files, wants_custom)

    # For interactive / multi-pass problems with data/sample/*.interaction, include sample preview in hint
    if is_interactive or pass_limit > 1:
        inter_files = sorted(
            (p for p in raw_files if p.startswith("data/sample/") and p.lower().endswith(".interaction")),
            key=_natural_key,
        )
        inter_blocks: list[str] = []
        for idx_i, ipath in enumerate(inter_files, 1):
            raw_inter = raw_files[ipath].decode("utf-8", "replace").replace("\r\n", "\n").strip()
            if not raw_inter:
                continue
            passes = [chunk.strip() for chunk in re.split(r"(?m)^---\s*$", raw_inter) if chunk.strip()]
            if not passes:
                continue
            kind_label = "인터랙티브" if is_interactive else "멀티패스"
            sec_lines = [f"### {kind_label} 예제 {idx_i} 진행 예시"]
            if is_interactive:
                for p_idx, chunk in enumerate(passes, 1):
                    if len(passes) > 1 or pass_limit > 1:
                        sec_lines.append(f"**Pass {p_idx}**")
                    transcript: list[str] = []
                    for ln in chunk.splitlines():
                        if ln.startswith("<"):
                            transcript.append(f"[채점기 → 제출] {ln[1:]}")
                        elif ln.startswith(">"):
                            transcript.append(f"[제출 → 채점기] {ln[1:]}")
                    if transcript:
                        sec_lines.append("```\n" + "\n".join(transcript) + "\n```")
            else:
                for p_idx, chunk in enumerate(passes, 1):
                    in_lines = [ln[1:] for ln in chunk.splitlines() if ln.startswith("<")]
                    out_lines = [ln[1:] for ln in chunk.splitlines() if ln.startswith(">")]
                    sec_lines.append(f"**Pass {p_idx}**")
                    if in_lines:
                        sec_lines.append("입력:\n```\n" + "\n".join(in_lines) + "\n```")
                    if out_lines:
                        sec_lines.append("출력:\n```\n" + "\n".join(out_lines) + "\n```")
            inter_blocks.append("\n\n".join(sec_lines))
        if inter_blocks:
            inter_md = "\n\n".join(inter_blocks)
            hint = f"{hint}\n\n{inter_md}".strip() if hint else inter_md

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
                parsed_tcs.append(
                    ParsedTestcase(name=f"{folder}{stem}", inp=ins[stem], out=outs[stem], is_sample=is_sample)
                )
            elif is_interactive and stem in ins:
                # Interactive problems may omit .ans files (the interactor reads .in and judges dynamically)
                parsed_tcs.append(
                    ParsedTestcase(name=f"{folder}{stem}", inp=ins[stem], out=b"", is_sample=is_sample)
                )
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
        is_interactive=is_interactive,
        pass_limit=pass_limit,
        no_extra_time=bool(ojoj_no_extra_time) if ojoj_no_extra_time is not None else False,
        validator_lang=val_lang,
        validator_code=val_code,
        validator_filename=val_filename,
        validator_files_json=val_files_json,
        testcases=parsed_tcs,
        assets=statement_assets,
        statement_pdf=statement_pdf,
        prefer_pdf=prefer_pdf,
        warnings=warnings,
        problem_key=problem_key,
        label=label,
        rgb=rgb,
        license=license_display,
        source_url=source_url,
        source_group_path=ojoj_source_group_path,
        source_code=ojoj_source_code,
        author=ojoj_author,
        note=ojoj_note,
        category=ojoj_category,
        is_public=ojoj_is_public,
        is_preparing=ojoj_is_preparing,
        allowed_languages=ojoj_allowed_languages,
        prefer_pdf_override=ojoj_prefer_pdf,
    )


# --------------------------------------------------------------------------- Single package parser


def parse_package_zip(raw_zip: bytes, *, source_override: str = "") -> ParsedPackage:
    """Validate and parse a single ICPC / DOMjudge Problem Package ZIP into a ParsedPackage."""
    raw_files = _read_zip_files(
        raw_zip,
        max_upload_bytes=config.MAX_ZIP_UPLOAD_BYTES,
        max_files=config.MAX_ZIP_FILES,
        max_uncompressed_bytes=config.MAX_ZIP_UNCOMPRESSED_BYTES,
    )
    return _parse_package_files(raw_files, source_override=source_override)


# --------------------------------------------------------------------------- Contest bundle parser


def _zip_has_problem_marker(raw_zip: bytes) -> bool:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_zip))
    except zipfile.BadZipFile:
        return False
    paths: list[str] = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        try:
            parts = _normalize_zip_path(info.filename)
        except PackageImportError:
            return False
        if parts:
            paths.append("/".join(parts))
    norm_paths, _ = _strip_single_wrapper_paths(paths, preserve_dirs=_STANDARD_TOP_DIRS)
    return any(p in _PROBLEM_MARKER_FILES for p in norm_paths)


def _discover_contest_candidates(
    raw_files: dict[str, bytes],
) -> tuple[dict[str, dict[str, bytes]], dict[str, bytes], dict[str, dict[str, bytes]]]:
    """Discover problem folders and nested problem ZIPs inside a normalized contest file map.

    Returns:
      - problem_dirs: key -> sub-files dict for directories that clearly contain problem markers
      - nested_zips: stem -> raw zip bytes for nested .zip files at root or under `problems/`
      - all_dirs: key -> sub-files dict for all candidate top-level / `problems/*` directories
        (used when `problems.yaml` explicitly names a directory even if it is missing problem.yaml)
    """
    all_dirs: dict[str, dict[str, bytes]] = {}
    nested_zips: dict[str, bytes] = {}

    for path, content in raw_files.items():
        parts = path.split("/")
        if len(parts) == 1:
            if parts[0].lower().endswith(".zip"):
                stem = parts[0][:-4]
                if stem:
                    nested_zips[stem] = content
            continue

        if parts[0].lower() == "problems":
            if len(parts) == 2 and parts[1].lower().endswith(".zip"):
                stem = parts[1][:-4]
                if stem and stem not in nested_zips:
                    nested_zips[stem] = content
            elif len(parts) >= 3:
                key = parts[1]
                rel = "/".join(parts[2:])
                all_dirs.setdefault(key, {})[rel] = content
        else:
            key = parts[0]
            rel = "/".join(parts[1:])
            all_dirs.setdefault(key, {})[rel] = content

    problem_dirs: dict[str, dict[str, bytes]] = {}
    for key, sub_files in all_dirs.items():
        stripped, _ = _strip_single_wrapper(sub_files, preserve_dirs=_STANDARD_TOP_DIRS)
        if any(m in stripped for m in _PROBLEM_MARKER_FILES):
            problem_dirs[key] = sub_files

    return problem_dirs, nested_zips, all_dirs


def _match_candidate_key(entry: dict, available_keys: list[str]) -> str | None:
    """Match a problems.yaml entry to one of the discovered directory/zip keys."""
    candidates_raw = [
        entry.get("id"),
        entry.get("short_name"),
        entry.get("shortname"),
        entry.get("directory"),
        entry.get("dir"),
        entry.get("archive"),
        entry.get("label"),
        entry.get("letter"),
    ]
    targets: list[str] = []
    for raw in candidates_raw:
        s = str(raw or "").strip()
        if not s:
            continue
        s_norm = s.replace("\\", "/").strip("/")
        if s_norm.lower().startswith("problems/"):
            s_norm = s_norm[len("problems/") :]
        if s_norm.lower().endswith(".zip"):
            s_norm = s_norm[:-4]
        if s_norm and s_norm not in targets:
            targets.append(s_norm)

    avail_set = set(available_keys)
    lower_map = {k.lower(): k for k in available_keys}
    for t in targets:
        if t in avail_set:
            return t
    for t in targets:
        if t.lower() in lower_map:
            return lower_map[t.lower()]
    # Fallback: match prefixed folder names like "A-arcadecrane" or "01_arcadecrane"
    for t in targets:
        tl = t.lower()
        matches = [
            k for k in available_keys
            if k.lower().endswith(f"-{tl}") or k.lower().endswith(f"_{tl}")
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def parse_contest_zip(
    raw_zip: bytes,
    *,
    source_override: str = "",
    filename: str = "",
    stop_on_error: bool = False,
) -> ParsedContestPackage:
    """Parse an ICPC / DOMjudge contest bundle ZIP containing multiple problems."""
    counters = {"files": 0, "uncompressed": 0}
    raw_files = _read_zip_files(
        raw_zip,
        max_upload_bytes=config.MAX_CONTEST_ZIP_UPLOAD_BYTES,
        max_files=config.MAX_CONTEST_ZIP_FILES,
        max_uncompressed_bytes=config.MAX_CONTEST_ZIP_UNCOMPRESSED_BYTES,
        max_single_file_bytes=config.MAX_TESTCASE_FILE_BYTES,
        state=counters,
    )

    # Strip outer single wrapper directory (e.g. nwerc2025/...) while remembering its name for source inference
    raw_files, outer_wrapper = _strip_single_wrapper(raw_files, preserve_dirs=_STANDARD_TOP_DIRS)
    # Handle double-wrapped contest archive (e.g. nwerc2025/problems/problems.yaml)
    if not any(m in raw_files for m in (*_PROBLEMS_YAML_NAMES, *_CONTEST_META_YAML_NAMES, *_CONTEST_META_INI_NAMES)):
        candidate_inner, inner_wrapper = _strip_single_wrapper(raw_files, preserve_dirs=_STANDARD_TOP_DIRS)
        if inner_wrapper and any(
            m in candidate_inner for m in (*_PROBLEMS_YAML_NAMES, *_CONTEST_META_YAML_NAMES, *_CONTEST_META_INI_NAMES)
        ):
            raw_files = candidate_inner
            if not _infer_source_from_name(outer_wrapper):
                outer_wrapper = inner_wrapper

    # Read contest metadata (contest.yaml / contest.ini / domjudge-contest.ini)
    contest_meta: dict = {}
    for ini_name in _CONTEST_META_INI_NAMES:
        if ini_name in raw_files:
            contest_meta.update(parse_domjudge_ini(raw_files[ini_name].decode("utf-8", "replace")))
            break
    for yaml_name in _CONTEST_META_YAML_NAMES:
        if yaml_name in raw_files:
            contest_meta.update(parse_contest_yaml(raw_files[yaml_name].decode("utf-8", "replace")))
            break

    contest_name = _extract_contest_name(contest_meta)
    inferred_source = _infer_source_from_name(outer_wrapper) or _infer_source_from_name(filename)

    # Read problems.yaml if present
    problems_list: list[dict] = []
    has_problems_yaml = False
    for py_name in _PROBLEMS_YAML_NAMES:
        if py_name in raw_files:
            problems_list = parse_problems_yaml(raw_files[py_name].decode("utf-8", "replace"))
            has_problems_yaml = True
            break

    problem_dirs, nested_zips, all_dirs = _discover_contest_candidates(raw_files)

    # Build ordered work list: (problem_key, label, problem_meta, kind, payload)
    # kind in ("dir", "zip", "missing")
    work_items: list[tuple[str, str, dict, str, object]] = []
    used_dir_keys: set[str] = set()
    used_zip_keys: set[str] = set()

    if has_problems_yaml:
        all_dir_keys = sorted(all_dirs.keys(), key=_natural_key)
        all_zip_keys = sorted(nested_zips.keys(), key=_natural_key)

        for entry in problems_list:
            entry_id = str(
                entry.get("id")
                or entry.get("short_name")
                or entry.get("shortname")
                or entry.get("label")
                or entry.get("letter")
                or ""
            ).strip()
            entry_label = str(entry.get("label") or entry.get("letter") or "").strip()

            avail_dirs = [k for k in all_dir_keys if k not in used_dir_keys]
            avail_zips = [k for k in all_zip_keys if k not in used_zip_keys]

            matched_dir = _match_candidate_key(entry, [k for k in avail_dirs if k in problem_dirs])
            if matched_dir is None:
                matched_zip = _match_candidate_key(entry, avail_zips)
            else:
                matched_zip = None

            if matched_dir is None and matched_zip is None:
                # Also match directories that exist under the exact ID even if missing problem.yaml
                matched_dir = _match_candidate_key(entry, avail_dirs)

            if matched_dir is not None:
                used_dir_keys.add(matched_dir)
                work_items.append((entry_id or matched_dir, entry_label, entry, "dir", all_dirs[matched_dir]))
            elif matched_zip is not None:
                used_zip_keys.add(matched_zip)
                work_items.append((entry_id or matched_zip, entry_label, entry, "zip", nested_zips[matched_zip]))
            else:
                work_items.append((entry_id or entry_label or "(unknown)", entry_label, entry, "missing", None))

    # Append any remaining discovered problem folders / nested zips not listed in problems.yaml (sorted naturally)
    extra_entries: list[tuple[str, str, object]] = []
    for key in problem_dirs:
        if key not in used_dir_keys:
            extra_entries.append((key, "dir", problem_dirs[key]))
    for key, zbytes in nested_zips.items():
        if key not in used_zip_keys:
            # If problems.yaml was provided, skip non-problem zips (like slides.zip)
            if has_problems_yaml and not _zip_has_problem_marker(zbytes):
                continue
            extra_entries.append((key, "zip", zbytes))

    extra_entries.sort(key=lambda item: _natural_key(item[0]))
    for key, kind, payload in extra_entries:
        work_items.append((key, "", {}, kind, payload))

    if not work_items:
        raise PackageImportError(
            "패키지 검증",
            "콘테스트 패키지에서 유효한 문제 디렉토리 또는 문제 ZIP 파일을 찾지 못했습니다.",
        )

    parsed_problems: list[ParsedPackage] = []
    failed_problems: list[ContestProblemFailure] = []
    contest_warnings: list[str] = []

    for prob_key, prob_label, pmeta, kind, payload in work_items:
        try:
            if kind == "missing":
                raise PackageImportError(
                    "패키지 검증",
                    f"problems.yaml에 정의된 문제 '{prob_key}'의 디렉토리 또는 ZIP 파일을 찾지 못했습니다.",
                )
            if kind == "zip":
                assert isinstance(payload, bytes)
                sub_files = _read_zip_files(
                    payload,
                    max_upload_bytes=config.MAX_CONTEST_ZIP_UPLOAD_BYTES,
                    max_files=config.MAX_CONTEST_ZIP_FILES,
                    max_uncompressed_bytes=config.MAX_CONTEST_ZIP_UNCOMPRESSED_BYTES,
                    state=counters,
                )
            else:
                assert isinstance(payload, dict)
                sub_files = payload

            pkg = _parse_package_files(
                sub_files,
                source_override=source_override,
                contest_source=contest_name,
                inferred_source=inferred_source,
                problem_meta=pmeta,
                problem_key=prob_key,
            )
            parsed_problems.append(pkg)
        except PackageImportError as e:
            if stop_on_error:
                raise
            failed_problems.append(
                ContestProblemFailure(
                    id=prob_key,
                    label=prob_label,
                    stage=e.stage,
                    message=e.message,
                )
            )

    return ParsedContestPackage(
        contest_name=contest_name or inferred_source,
        contest_meta=contest_meta,
        problems=parsed_problems,
        failed=failed_problems,
        warnings=contest_warnings,
    )


# --------------------------------------------------------------------------- Atomic DB & judgehost importers


def _import_parsed_package(
    conn: Session,
    pkg: ParsedPackage,
    *,
    category: str,
    is_public: bool,
    is_preparing: bool = False,
    problem_id: int | None = None,
    author: str = "",
    note: str = "",
    prefer_pdf: bool = False,
) -> dict:
    """Atomically insert a single ParsedPackage into DB, testcase store, and judgehost executable store."""
    allocated_pid: int | None = None
    try:
        with transaction(conn):
            pid = problem_id if problem_id is not None else next_problem_id(conn)
            if pid < 1:
                raise PackageImportError("DB 저장 및 DOMjudge 동기화", "문제 번호는 1 이상의 정수여야 합니다.")
            if conn.get(Problem, pid) is not None:
                raise PackageImportError("DB 저장 및 DOMjudge 동기화", f"{pid}번 문제가 이미 존재합니다.")
            allocated_pid = pid
            saved_asset_map: dict[str, str] = {}
            saved_name_map: dict[str, str] = {}
            for orig_name, asset_bytes in pkg.assets.items():
                saved_name = assets.save_asset(pid, orig_name, asset_bytes)
                saved_asset_map[orig_name] = f"/problems/{pid}/assets/{saved_name}"
                saved_name_map[orig_name] = saved_name

            def _bind_asset_urls(md_text: str) -> str:
                if not md_text or "{{OJ_ASSET:" not in md_text:
                    return md_text
                return _ASSET_PLACEHOLDER_RE.sub(
                    lambda m: saved_asset_map.get(m.group(1), m.group(0)),
                    md_text,
                )

            description = _bind_asset_urls(pkg.description)
            input_spec = _bind_asset_urls(pkg.input_spec)
            output_spec = _bind_asset_urls(pkg.output_spec)
            hint = _bind_asset_urls(pkg.hint)
            saved_pdf = saved_name_map.get(pkg.statement_pdf, "") if pkg.statement_pdf else ""
            if pkg.prefer_pdf_override is not None:
                use_pdf = 1 if (saved_pdf and pkg.prefer_pdf_override) else 0
            else:
                use_pdf = 1 if (saved_pdf and (prefer_pdf or pkg.prefer_pdf)) else 0

            effective_category = pkg.category if pkg.category in config.PROBLEM_CATEGORIES else category
            effective_public = pkg.is_public if pkg.is_public is not None else is_public
            effective_preparing = pkg.is_preparing if pkg.is_preparing is not None else is_preparing
            effective_author = (author or "").strip() or (pkg.author or "").strip()
            effective_note = (note or "").replace("\r\n", "\n") or (pkg.note or "").replace("\r\n", "\n")

            ts = now()
            source_group_id: int | None = None
            if pkg.source_group_path:
                sg = src_svc.get_or_create_path(conn, pkg.source_group_path, ts=ts)
                source_group_id = sg.id

            conn.add(
                Problem(
                    id=pid,
                    title=pkg.title,
                    source=pkg.source,
                    source_code=(pkg.source_code or "").strip(),
                    source_group_id=source_group_id,
                    author=effective_author,
                    description=description,
                    input_spec=input_spec,
                    output_spec=output_spec,
                    hint=hint,
                    note=effective_note,
                    time_limit_ms=pkg.time_limit_ms,
                    memory_limit_mb=pkg.memory_limit_mb,
                    is_public=1 if effective_public else 0,
                    is_preparing=1 if effective_preparing else 0,
                    category=effective_category,
                    is_special_judge=1 if pkg.is_special_judge else 0,
                    is_interactive=1 if pkg.is_interactive else 0,
                    pass_limit=pkg.pass_limit,
                    no_extra_time=1 if pkg.no_extra_time else 0,
                    validator_lang=pkg.validator_lang,
                    validator_code=pkg.validator_code,
                    validator_filename=pkg.validator_filename,
                    validator_files_json=pkg.validator_files_json,
                    statement_pdf=saved_pdf,
                    prefer_pdf=use_pdf,
                    allowed_languages=pkg.allowed_languages,
                    created_at=ts,
                    updated_at=ts,
                )
            )
            conn.flush()
            for tc in pkg.testcases:
                testcases.add_testcase(conn, pid, tc.inp, tc.out, is_sample=tc.is_sample)

            if pkg.is_special_judge:
                exec_id = (
                    executables.problem_run_id(pid)
                    if pkg.is_interactive
                    else executables.problem_compare_id(pid)
                )
                if executables.get_files(exec_id, conn=conn) is None or not executables.get_immutable_hash(
                    exec_id, conn=conn
                ):
                    raise PackageImportError(
                        "DB 저장 및 DOMjudge 동기화",
                        f"DOMjudge executable({exec_id}) 동기화 검증에 실패했습니다.",
                    )
    except PackageImportError:
        if allocated_pid is not None:
            testcases.delete_problem_files(allocated_pid)
            assets.delete_problem_assets(allocated_pid)
        raise
    except Exception as e:
        if allocated_pid is not None:
            testcases.delete_problem_files(allocated_pid)
            assets.delete_problem_assets(allocated_pid)
        raise PackageImportError("DB 저장 및 DOMjudge 동기화", f"저장 중 오류가 발생했습니다: {e}") from e

    sample_count = sum(1 for tc in pkg.testcases if tc.is_sample)
    secret_count = len(pkg.testcases) - sample_count
    return {
        "problem_id": allocated_pid,
        "title": pkg.title,
        "source": pkg.source,
        "license": pkg.license,
        "source_url": pkg.source_url,
        "category": category,
        "is_public": is_public,
        "is_preparing": is_preparing,
        "is_special_judge": pkg.is_special_judge,
        "is_interactive": pkg.is_interactive,
        "pass_limit": pkg.pass_limit,
        "has_pdf": bool(saved_pdf),
        "prefer_pdf": bool(use_pdf),
        "compare_script_id": (
            executables.problem_run_id(allocated_pid)
            if (pkg.is_special_judge and pkg.is_interactive)
            else (executables.problem_compare_id(allocated_pid) if pkg.is_special_judge else "compare")
        ),
        "sample_count": sample_count,
        "secret_count": secret_count,
        "warnings": list(pkg.warnings),
    }


def import_package(
    conn: Session,
    raw_zip: bytes,
    *,
    category: str = "OFFICIAL",
    is_public: bool = True,
    is_preparing: bool = False,
    problem_id: int | None = None,
    source_override: str = "",
    author_override: str = "",
    note_override: str = "",
    prefer_pdf: bool = False,
) -> dict:
    """Parse and atomically import a single ICPC/DOMjudge package into DB and judgehost executable store."""
    cat = (category or "OFFICIAL").strip().upper()
    if cat not in config.PROBLEM_CATEGORIES:
        raise PackageImportError("메타데이터 파싱", f"유효하지 않은 문제 구분입니다: '{category}'")

    pkg = parse_package_zip(raw_zip, source_override=source_override)
    return _import_parsed_package(
        conn,
        pkg,
        category=cat,
        is_public=is_public,
        is_preparing=is_preparing,
        problem_id=problem_id,
        author=author_override,
        note=note_override,
        prefer_pdf=prefer_pdf,
    )


def import_contest_package(
    conn: Session,
    raw_zip: bytes,
    *,
    category: str = "OFFICIAL",
    is_public: bool = True,
    is_preparing: bool = False,
    source_override: str = "",
    author_override: str = "",
    note_override: str = "",
    stop_on_error: bool = False,
    filename: str = "",
    prefer_pdf: bool = False,
) -> dict:
    """Parse and import all problems in an ICPC / DOMjudge contest bundle ZIP."""
    cat = (category or "OFFICIAL").strip().upper()
    if cat not in config.PROBLEM_CATEGORIES:
        raise PackageImportError("메타데이터 파싱", f"유효하지 않은 문제 구분입니다: '{category}'")

    contest = parse_contest_zip(
        raw_zip,
        source_override=source_override,
        filename=filename,
        stop_on_error=stop_on_error,
    )

    imported: list[dict] = []
    failed: list[dict] = [f.to_dict() for f in contest.failed]
    warnings: list[str] = list(contest.warnings)

    for pkg in contest.problems:
        try:
            res = _import_parsed_package(
                conn,
                pkg,
                category=cat,
                is_public=is_public,
                is_preparing=is_preparing,
                author=author_override,
                note=note_override,
                prefer_pdf=prefer_pdf,
            )
            res["id"] = pkg.problem_key
            res["label"] = pkg.label
            res["rgb"] = pkg.rgb
            imported.append(res)
            for w in res["warnings"]:
                prefix = f"[{pkg.label or pkg.problem_key or res['problem_id']}] "
                warnings.append(prefix + w)
        except PackageImportError as e:
            if stop_on_error:
                # Roll back previously imported problems in this batch for all-or-nothing behavior
                for prev in imported:
                    prev_pid = prev["problem_id"]
                    try:
                        with transaction(conn):
                            prev_prob = conn.get(Problem, prev_pid)
                            if prev_prob is not None:
                                conn.delete(prev_prob)
                    finally:
                        testcases.delete_problem_files(prev_pid)
                        assets.delete_problem_assets(prev_pid)
                raise
            failed.append(
                {
                    "id": pkg.problem_key,
                    "label": pkg.label,
                    "stage": e.stage,
                    "message": e.message,
                }
            )

    return {
        "contest_name": contest.contest_name,
        "imported": imported,
        "failed": failed,
        "warnings": warnings,
    }
