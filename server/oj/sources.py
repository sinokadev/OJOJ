"""Source group hierarchy helpers and automatic string-to-group migration."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Problem, SourceGroup

_SLUG_INVALID_RE = re.compile(r"[^\w\s-]", re.UNICODE)
_SLUG_DASH_RE = re.compile(r"[-\s_]+")

# Trailing noise tags commonly appended to problem source strings
_TRAILING_LICENSE_RE = re.compile(r"\s*\(\s*CC\s+BY[^\)]*\)\s*$", re.IGNORECASE)
_TRAILING_PROB_LETTER_RE = re.compile(r"\s*\(\s*([A-Z]\d?)\s*\)\s*$")
_TRAILING_PAREN_RE = re.compile(r"\s*\([^)]*\)\s*$")

# Known contest patterns (matched against cleaned string)
_EXPLICIT_SEP_RE = re.compile(r"\s*(?:>|›|»)\s*")
_ICPC_WF_RE = re.compile(r"^(?:\d+(?:st|nd|rd|th)\s+)?ICPC\s+World\s+Finals(?:\s+(\d{4}))?", re.IGNORECASE)
_ICPC_WC_RE = re.compile(r"^(?:\d+(?:st|nd|rd|th)\s+)?ICPC\s+World\s+Championship(?:\s+(\d{4}))?", re.IGNORECASE)
_ORDINAL_PREFIX_RE = re.compile(r"^(\d+(?:st|nd|rd|th))\s+", re.IGNORECASE)
_REGIONAL_WITH_ACRONYM_RE = re.compile(
    r"^.+?\(([A-Z][A-Za-z0-9]{2,12})\)\s+(\d{4})\b",
)
_KNOWN_ICPC_REGIONALS = frozenset({
    "NWERC", "NCPC", "SWERC", "CERC", "SEERC", "NEERC", "NERC", "BAPC", "GCPC",
    "UKIEPC", "EUC", "NAC", "NAIPC", "ECNA", "GNYR", "SCUSA", "SER", "RMRC",
    "PACNW", "NCNA", "MCNA", "MCR", "MA", "LATAM", "ICPC", "APAC", "KAIST",
})
_YEAR_END_RE = re.compile(r"^(.+?)\s+(\d{4})$")
_OJOJ_PREFIX_RE = re.compile(r"^OJOJ\s+(.+)$", re.IGNORECASE)
_ICPC_YEAR_MID_RE = re.compile(r"^(?:The\s+)?ICPC\s+(\d{4})\s+(.+)$", re.IGNORECASE)
_THE_YEAR_ICPC_RE = re.compile(r"^(?:The\s+)?(\d{4})\s+(?:ACM-)?ICPC\s+(.+)$", re.IGNORECASE)
_ASIA_REGIONAL_SITE_RE = re.compile(r"^Asia\s+Regional\s*[-–]\s*([^-–]+?)(?:\s*[-–]\s*(.+))?$", re.IGNORECASE)
_ASIA_SITE_REGIONAL_RE = re.compile(r"^Asia\s+(.+?)\s+Regional(?:\s+Contest)?$", re.IGNORECASE)
_DRESS_REHEARSAL_SUFFIX_RE = re.compile(r"^(.+?)\s+(Dress\s+Rehearsal)$", re.IGNORECASE)


def slugify(name: str) -> str:
    text = unicodedata.normalize("NFKC", name or "").strip().lower()
    text = _SLUG_INVALID_RE.sub("", text)
    text = _SLUG_DASH_RE.sub("-", text).strip("-")
    return text or "group"


def unique_slug(session: Session, parent_id: int | None, name: str, *, exclude_id: int | None = None) -> str:
    base = slugify(name)
    conds = [SourceGroup.parent_id == parent_id] if parent_id is not None else [SourceGroup.parent_id.is_(None)]
    if exclude_id is not None:
        conds.append(SourceGroup.id != exclude_id)
    existing = set(session.scalars(select(SourceGroup.slug).where(*conds)))
    if base not in existing:
        return base
    idx = 2
    while f"{base}-{idx}" in existing:
        idx += 1
    return f"{base}-{idx}"


def extract_source_code(raw: str | None) -> str:
    """Extract a contest problem code like 'A' or 'B1' from a trailing '(A)' tag in source."""
    s = (raw or "").strip()
    if not s:
        return ""
    cleaned = _TRAILING_LICENSE_RE.sub("", s).strip()
    m = _TRAILING_PROB_LETTER_RE.search(cleaned)
    return m.group(1).strip() if m else ""


def parse_source_path(raw: str | None) -> list[str]:
    """Parse a flat string source into a hierarchical group path list.

    Examples:
      "ICPC > NCPC > 2025"
        -> ["ICPC", "NCPC", "2025"]
      "Northwestern Europe Regional Contest (NWERC) 2025 (A) (CC BY-SA)"
        -> ["ICPC", "NWERC", "2025"]
      "49th ICPC World Finals 2025 (A)"
        -> ["ICPC", "World Finals", "2025"]
      "49th ICPC World Championship (A)"
        -> ["ICPC", "World Championship", "49th"]
      "OJOJ 기본 예제"
        -> ["OJOJ", "기본 예제"]
      "OJOJ 오리지널 (Diamond 구현)"
        -> ["OJOJ", "오리지널"]
    """
    s = (raw or "").strip()
    if not s:
        return []

    # 1. Explicit hierarchy delimiter (e.g. "ICPC > NCPC > 2025")
    if _EXPLICIT_SEP_RE.search(s):
        parts = [p.strip() for p in _EXPLICIT_SEP_RE.split(s) if p.strip()]
        if parts:
            return parts

    # Strip trailing license / problem letter tags iteratively
    cleaned = s
    while True:
        prev = cleaned
        cleaned = _TRAILING_LICENSE_RE.sub("", cleaned).strip()
        cleaned = _TRAILING_PROB_LETTER_RE.sub("", cleaned).strip()
        if cleaned == prev:
            break

    if not cleaned:
        return []

    # 2. ICPC World Finals
    m = _ICPC_WF_RE.match(cleaned)
    if m:
        year = m.group(1)
        if year:
            return ["ICPC", "World Finals", year]
        ord_m = _ORDINAL_PREFIX_RE.match(cleaned)
        if ord_m:
            return ["ICPC", "World Finals", ord_m.group(1)]
        return ["ICPC", "World Finals"]

    # 3. ICPC World Championship
    m = _ICPC_WC_RE.match(cleaned)
    if m:
        year = m.group(1)
        if year:
            return ["ICPC", "World Championship", year]
        ord_m = _ORDINAL_PREFIX_RE.match(cleaned)
        if ord_m:
            return ["ICPC", "World Championship", ord_m.group(1)]
        return ["ICPC", "World Championship"]

    # 4. "... Regional Contest (ACRONYM) YYYY"
    m = _REGIONAL_WITH_ACRONYM_RE.match(cleaned)
    if m:
        acronym = m.group(1).upper()
        year = m.group(2)
        if acronym in _KNOWN_ICPC_REGIONALS or "regional" in cleaned.lower() or "icpc" in cleaned.lower():
            return ["ICPC", acronym, year]
        return [acronym, year]

    # 4.5. "ICPC YYYY ..." or "The YYYY (ACM-)ICPC ..."
    m = _ICPC_YEAR_MID_RE.match(cleaned) or _THE_YEAR_ICPC_RE.match(cleaned)
    if m:
        year = m.group(1)
        rest = _TRAILING_PAREN_RE.sub("", m.group(2)).strip()
        site_m = _ASIA_REGIONAL_SITE_RE.match(rest)
        if site_m:
            site = site_m.group(1).strip()
            stage = (site_m.group(2) or "").strip()
            path = ["ICPC", site, year]
            if stage:
                path.append(stage)
            return path
        site_m = _ASIA_SITE_REGIONAL_RE.match(rest)
        if site_m:
            return ["ICPC", site_m.group(1).strip(), year]
        dr_m = _DRESS_REHEARSAL_SUFFIX_RE.match(rest)
        if dr_m:
            return ["ICPC", dr_m.group(1).strip(), year, dr_m.group(2).strip()]
        return ["ICPC", rest, year] if rest else ["ICPC", year]

    # 5. "OJOJ ..."
    m = _OJOJ_PREFIX_RE.match(cleaned)
    if m:
        sub = _TRAILING_PAREN_RE.sub("", m.group(1)).strip()
        return ["OJOJ", sub] if sub else ["OJOJ"]

    # 6. Generic "Contest Name YYYY"
    no_paren = _TRAILING_PAREN_RE.sub("", cleaned).strip()
    m = _YEAR_END_RE.match(no_paren)
    if m:
        name = m.group(1).strip()
        year = m.group(2)
        if name.upper().startswith("ICPC "):
            rest = name[5:].strip()
            return ["ICPC", rest, year] if rest else ["ICPC", year]
        return [name, year]

    # 7. Fallback: single group node
    return [no_paren or cleaned]


def _find_child_by_name(session: Session, parent_id: int | None, name: str) -> SourceGroup | None:
    conds = [func.lower(SourceGroup.name) == name.lower()]
    if parent_id is None:
        conds.append(SourceGroup.parent_id.is_(None))
    else:
        conds.append(SourceGroup.parent_id == parent_id)
    return session.scalar(select(SourceGroup).where(*conds).limit(1))


def get_or_create_path(session: Session, path: list[str], *, ts: str | None = None) -> SourceGroup:
    """Ensure every node along `path` exists and return the leaf SourceGroup."""
    from .db import now

    if not path:
        raise ValueError("path must not be empty")
    stamp = ts or now()
    parent_id: int | None = None
    leaf: SourceGroup | None = None
    for part in path:
        name = part.strip()
        if not name:
            continue
        node = _find_child_by_name(session, parent_id, name)
        if node is None:
            node = SourceGroup(
                name=name,
                slug=unique_slug(session, parent_id, name),
                parent_id=parent_id,
                note="",
                sort_order=0,
                created_at=stamp,
                updated_at=stamp,
            )
            session.add(node)
            session.flush()
        parent_id = node.id
        leaf = node
    if leaf is None:
        raise ValueError("path must contain at least one non-empty segment")
    return leaf


def preview_source_migration(session: Session, *, overwrite: bool = False) -> list[dict]:
    """Return planned string-to-group migrations without mutating the database."""
    stmt = select(Problem).order_by(Problem.id)
    if not overwrite:
        stmt = stmt.where(Problem.source_group_id.is_(None))
    rows = list(session.scalars(stmt))
    plan: list[dict] = []
    for p in rows:
        raw = (p.source or "").strip()
        if not raw:
            continue
        path = parse_source_path(raw)
        if not path:
            continue
        plan.append({
            "problem_id": p.id,
            "title": p.title,
            "source": raw,
            "path": path,
            "path_label": " > ".join(path),
            "existing_group_id": p.source_group_id,
        })
    return plan


def auto_migrate_sources(session: Session, *, overwrite: bool = False) -> dict:
    """Migrate string-based `Problem.source` values into `SourceGroup` hierarchy."""
    from .db import now

    ts = now()
    before_groups = {
        g.id for g in session.scalars(select(SourceGroup))
    }
    plan = preview_source_migration(session, overwrite=overwrite)
    migrated = 0
    for item in plan:
        group = get_or_create_path(session, item["path"], ts=ts)
        p = session.get(Problem, item["problem_id"])
        if p is not None:
            if p.source_group_id != group.id:
                p.source_group_id = group.id
                migrated += 1
            elif overwrite:
                migrated += 1
            if not (p.source_code or "").strip():
                code = extract_source_code(p.source)
                if code:
                    p.source_code = code
    session.flush()
    after_groups = {
        g.id for g in session.scalars(select(SourceGroup))
    }
    created_groups = len(after_groups - before_groups)
    return {
        "planned": len(plan),
        "migrated": migrated,
        "created_groups": created_groups,
        "items": plan,
    }


def load_groups_map(session: Session) -> dict[int, SourceGroup]:
    groups = list(
        session.scalars(
            select(SourceGroup).order_by(SourceGroup.sort_order, func.lower(SourceGroup.name), SourceGroup.id)
        )
    )
    return {g.id: g for g in groups}


def get_breadcrumb(groups_by_id: dict[int, SourceGroup], group_id: int | None) -> list[SourceGroup]:
    if group_id is None:
        return []
    chain: list[SourceGroup] = []
    seen: set[int] = set()
    cur_id: int | None = group_id
    while cur_id is not None and cur_id not in seen:
        node = groups_by_id.get(cur_id)
        if node is None:
            break
        seen.add(cur_id)
        chain.append(node)
        cur_id = node.parent_id
    chain.reverse()
    return chain


def get_path_label(groups_by_id: dict[int, SourceGroup], group_id: int | None) -> str:
    return " > ".join(g.name for g in get_breadcrumb(groups_by_id, group_id))


def is_descendant(groups_by_id: dict[int, SourceGroup], candidate_id: int | None, target_id: int) -> bool:
    """Return True if candidate_id is target_id itself or a descendant of target_id."""
    cur_id = candidate_id
    seen: set[int] = set()
    while cur_id is not None and cur_id not in seen:
        if cur_id == target_id:
            return True
        seen.add(cur_id)
        node = groups_by_id.get(cur_id)
        cur_id = node.parent_id if node is not None else None
    return False


def list_flat_groups(session: Session, *, exclude_subtree_id: int | None = None) -> list[dict]:
    """Return all source groups in tree order with depth and full path label."""
    groups_by_id = load_groups_map(session)
    children_map: dict[int | None, list[SourceGroup]] = defaultdict(list)
    for g in groups_by_id.values():
        children_map[g.parent_id].append(g)

    out: list[dict] = []

    def walk(parent_id: int | None, depth: int, prefix: list[str]) -> None:
        for node in children_map.get(parent_id, ()):
            if exclude_subtree_id is not None and node.id == exclude_subtree_id:
                continue
            path = [*prefix, node.name]
            out.append({
                "id": node.id,
                "name": node.name,
                "parent_id": node.parent_id,
                "depth": depth,
                "path_label": " > ".join(path),
                "indent": "　" * depth,
            })
            walk(node.id, depth + 1, path)

    walk(None, 0, [])
    return out


def compute_recursive_counts(
    groups_by_id: dict[int, SourceGroup],
    direct_problem_counts: dict[int, int],
) -> tuple[dict[int, int], dict[int, int]]:
    """Return (total_problem_counts, direct_child_counts) for each group id."""
    children_map: dict[int | None, list[int]] = defaultdict(list)
    for gid, g in groups_by_id.items():
        children_map[g.parent_id].append(gid)

    child_counts: dict[int, int] = {gid: len(children_map.get(gid, ())) for gid in groups_by_id}
    totals: dict[int, int] = {}

    def dfs(gid: int, visiting: set[int]) -> int:
        if gid in totals:
            return totals[gid]
        if gid in visiting:
            return 0
        visiting.add(gid)
        total = direct_problem_counts.get(gid, 0)
        for cid in children_map.get(gid, ()):
            total += dfs(cid, visiting)
        visiting.remove(gid)
        totals[gid] = total
        return total

    for gid in groups_by_id:
        dfs(gid, set())

    return totals, child_counts
