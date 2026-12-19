"""Markdown rendering that keeps LaTeX math intact for client-side KaTeX."""

from __future__ import annotations

import html
import re

import markdown as md

# $$...$$, \[...\], \(...\), $...$ (inline, no newline, not escaped)
MATH_RE = re.compile(
    r"(\$\$.+?\$\$|\\\[.+?\\\]|\\\(.+?\\\)|(?<![\\$])\$(?!\s)[^$\n]+?(?<![\\\s])\$)",
    re.DOTALL,
)
CODE_RE = re.compile(r"(```.*?```|`[^`\n]+`)", re.DOTALL)


def render_markdown(text: str) -> str:
    if not text:
        return ""
    stash: list[str] = []

    def protect_math(m: re.Match) -> str:
        stash.append(html.escape(m.group(0)))
        return f"OJMATHPH{len(stash) - 1}X"

    # Do not treat '$' inside code blocks/spans as math.
    parts = CODE_RE.split(text)
    for i in range(0, len(parts), 2):
        parts[i] = MATH_RE.sub(protect_math, parts[i])
    protected = "".join(parts)

    out = md.markdown(protected, extensions=["fenced_code", "tables", "sane_lists", "nl2br"])
    return re.sub(r"OJMATHPH(\d+)X", lambda m: stash[int(m.group(1))], out)
