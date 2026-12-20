"""Markdown rendering with permissive HTML (blocking <script> and JS vectors) and LaTeX math protection."""

from __future__ import annotations

import html
import re
import secrets
from html.parser import HTMLParser
from urllib.parse import urlsplit

import markdown as md

# $$...$$, \[...\], \(...\), $...$ (inline, no newline, not escaped)
MATH_RE = re.compile(
    r"(\$\$.+?\$\$|\\\[.+?\\\]|\\\(.+?\\\)|(?<![\\$])\$(?!\s)[^$\n]+?(?<![\\\s])\$)",
    re.DOTALL,
)
CODE_RE = re.compile(r"(```.*?```|`[^`\n]+`)", re.DOTALL)

# HTML5 void elements (must not push onto open tag stack)
VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
# Only <script> tags (and their inner content) are completely stripped
DROP_CONTENT_TAGS = frozenset({"script"})
RAW_TEXT_TAGS = frozenset({"style"})
URL_ATTRS = frozenset({"href", "src", "xlink:href", "action", "formaction", "poster", "data"})
SAFE_URL_SCHEMES = frozenset({"", "http", "https", "mailto", "tel"})
TAG_NAME_RE = re.compile(r"^[a-z][a-z0-9:-]*$")
ATTR_NAME_RE = re.compile(r"^[a-z_:][a-z0-9_.:-]*$")

STRIKE_RE = re.compile(r"(?<!~)~~(?!\s)(.+?)(?<!\s)~~(?!~)")
GH_ALERT_RE = re.compile(
    r"<blockquote>((?:(?!<blockquote>|</blockquote>).)*?)</blockquote>",
    re.DOTALL,
)
GH_ALERT_HEAD_RE = re.compile(
    r"<p>\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\](?:\s*<br\s*/?>\s*|\s*</p>\s*)",
    re.IGNORECASE,
)
GH_ALERT_TITLES = {
    "note": "Note",
    "tip": "Tip",
    "important": "Important",
    "warning": "Warning",
    "caution": "Caution",
}
TASK_ITEM_RE = re.compile(r"<li>(\s*(?:<p>)?)\[([ xX])\]\s+")
TABLE_WRAP_RE = re.compile(r"(<table\b[^>]*>.*?</table>)", re.DOTALL)


def _is_safe_url(url: str) -> bool:
    u = url.strip()
    if not u:
        return True
    if any(ord(c) < 32 for c in u):
        return False
    parsed = urlsplit(u)
    if not parsed.scheme and parsed.netloc:
        # Block protocol-relative URLs (e.g., //evil.example/...)
        return False
    scheme = parsed.scheme.lower()
    if scheme == "data":
        # Allow data:image/* (excluding svg+xml which can contain script)
        rest = u[5:].lstrip().lower()
        return rest.startswith(("image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp"))
    return scheme in SAFE_URL_SCHEMES


class _HTMLSanitizer(HTMLParser):
    """Allow general HTML for problem statements while blocking <script> and inline JS handlers."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self._drop_depth = 0
        self._raw_depth = 0
        self._open_stack: list[str] = []

    def _emit_start(self, tag: str, attrs: list[tuple[str, str | None]], self_closing: bool) -> None:
        t = tag.lower()
        if self._drop_depth > 0:
            if t in DROP_CONTENT_TAGS and not self_closing:
                self._drop_depth += 1
            return
        if t in DROP_CONTENT_TAGS:
            if not self_closing:
                self._drop_depth = 1
            return
        if not TAG_NAME_RE.match(t):
            return

        clean_attrs: list[str] = []
        has_rel = False
        is_ext_link = False
        for k, v in attrs:
            attr = k.lower()
            if not ATTR_NAME_RE.match(attr):
                continue
            # Strip inline event handlers (onclick, onerror, onload, ...) and srcdoc
            if attr.startswith("on") or attr == "srcdoc":
                continue
            if v is None:
                clean_attrs.append(attr)
                continue
            if attr in URL_ATTRS:
                if not _is_safe_url(v):
                    continue
                v_clean = v.strip()
                clean_attrs.append(f'{attr}="{html.escape(v_clean, quote=True)}"')
                if t == "a" and attr == "href" and urlsplit(v_clean).scheme.lower() in ("http", "https"):
                    is_ext_link = True
                continue
            if attr == "rel":
                has_rel = True
            clean_attrs.append(f'{attr}="{html.escape(v, quote=True)}"')

        if is_ext_link and not has_rel:
            clean_attrs.append('rel="noopener noreferrer"')

        attr_str = (" " + " ".join(clean_attrs)) if clean_attrs else ""
        if self_closing and t not in VOID_TAGS:
            self.parts.append(f"<{t}{attr_str} />")
            return
        self.parts.append(f"<{t}{attr_str}>")
        if t not in VOID_TAGS:
            self._open_stack.append(t)
            if t in RAW_TEXT_TAGS:
                self._raw_depth += 1

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._emit_start(tag, attrs, self_closing=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._emit_start(tag, attrs, self_closing=True)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._drop_depth > 0:
            if t in DROP_CONTENT_TAGS:
                self._drop_depth -= 1
            return
        if t in VOID_TAGS or not TAG_NAME_RE.match(t):
            return
        if t in self._open_stack:
            while self._open_stack:
                top = self._open_stack.pop()
                if top in RAW_TEXT_TAGS and self._raw_depth > 0:
                    self._raw_depth -= 1
                self.parts.append(f"</{top}>")
                if top == t:
                    break

    def handle_data(self, data: str) -> None:
        if self._drop_depth > 0:
            return
        if self._raw_depth > 0:
            self.parts.append(data)
        else:
            self.parts.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        if self._drop_depth == 0:
            self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._drop_depth == 0:
            self.parts.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        if self._drop_depth == 0:
            safe_comment = data.replace("-->", "--&gt;")
            self.parts.append(f"<!--{safe_comment}-->")

    def get_html(self) -> str:
        while self._open_stack:
            top = self._open_stack.pop()
            if top in RAW_TEXT_TAGS and self._raw_depth > 0:
                self._raw_depth -= 1
            self.parts.append(f"</{top}>")
        return "".join(self.parts)


def sanitize_html(raw_html: str) -> str:
    parser = _HTMLSanitizer()
    parser.feed(raw_html)
    parser.close()
    return parser.get_html()


def _transform_github_alerts(html_text: str) -> str:
    def _repl(m: re.Match) -> str:
        inner = m.group(1).strip()
        heads = list(GH_ALERT_HEAD_RE.finditer(inner))
        if not heads or heads[0].start() != 0:
            return m.group(0)
        blocks: list[str] = []
        for idx, hm in enumerate(heads):
            kind = hm.group(1).lower()
            title = GH_ALERT_TITLES.get(kind, kind.capitalize())
            end = heads[idx + 1].start() if idx + 1 < len(heads) else len(inner)
            body = inner[hm.end() : end].strip()
            if body and not body.startswith(("<p>", "<ul>", "<ol>", "<pre>", "<blockquote>", "<div", "<table", "<h")):
                body = f"<p>{body}"
            blocks.append(
                f'<div class="markdown-alert markdown-alert-{kind}">'
                f'<p class="markdown-alert-title">{title}</p>'
                f"{body}</div>"
            )
        return "\n".join(blocks)

    return GH_ALERT_RE.sub(_repl, html_text)


def _transform_task_lists(html_text: str) -> str:
    def _repl(m: re.Match) -> str:
        lead = m.group(1)
        checked = m.group(2).lower() == "x"
        cls = "task-box task-box-checked" if checked else "task-box"
        glyph = "&#9745;" if checked else "&#9744;"
        return f'<li class="task-list-item">{lead}<span class="{cls}">{glyph}</span> '

    return TASK_ITEM_RE.sub(_repl, html_text)


def render_markdown(text: str) -> str:
    if not text:
        return ""
    nonce = secrets.token_hex(6)
    ph_prefix = f"OJMATHPH{nonce}I"
    stash: list[str] = []

    def protect_math(m: re.Match) -> str:
        stash.append(html.escape(m.group(0)))
        return f"{ph_prefix}{len(stash) - 1}X"

    # Do not treat '$' or '~~' inside code blocks/spans as math or strikethrough.
    parts = CODE_RE.split(text)
    for i in range(0, len(parts), 2):
        seg = MATH_RE.sub(protect_math, parts[i])
        seg = STRIKE_RE.sub(r"<del>\1</del>", seg)
        parts[i] = seg
    protected = "".join(parts)

    raw_html = md.markdown(protected, extensions=["fenced_code", "tables", "sane_lists", "nl2br"])
    safe_html = sanitize_html(raw_html)
    safe_html = _transform_github_alerts(safe_html)
    safe_html = _transform_task_lists(safe_html)
    safe_html = TABLE_WRAP_RE.sub(r'<div class="table-wrap">\1</div>', safe_html)

    def _restore_math(m: re.Match) -> str:
        idx = int(m.group(1))
        return stash[idx] if 0 <= idx < len(stash) else m.group(0)

    return re.sub(rf"{ph_prefix}(\d+)X", _restore_math, safe_html)
