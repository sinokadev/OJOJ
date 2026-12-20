"""Markdown rendering with HTML sanitization and LaTeX math protection for KaTeX."""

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

ALLOWED_TAGS = frozenset({
    "p", "br", "hr",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "strong", "b", "em", "i", "u", "s", "del", "sup", "sub", "mark", "kbd",
    "code", "pre", "blockquote",
    "ul", "ol", "li",
    "table", "thead", "tbody", "tr", "th", "td",
    "details", "summary", "figure", "figcaption",
    "a", "img", "span", "div",
})
VOID_TAGS = frozenset({"br", "hr", "img"})
DROP_VOID_TAGS = frozenset({"embed", "input", "meta", "link"})
DROP_CONTENT_TAGS = frozenset({
    "script", "style", "iframe", "object", "svg", "math",
    "form", "textarea", "button", "select", "option",
})
LANG_CLASS_RE = re.compile(r"^language-[A-Za-z0-9_+-]{1,32}$")
SAFE_BLOCK_CLASSES = frozenset({
    "table-wrap",
    "markdown-alert",
    "markdown-alert-note",
    "markdown-alert-tip",
    "markdown-alert-important",
    "markdown-alert-warning",
    "markdown-alert-caution",
    "markdown-alert-title",
    "task-list-item",
    "task-box",
    "task-box-checked",
})
SAFE_LINK_SCHEMES = frozenset({"", "http", "https", "mailto"})
SAFE_IMG_SCHEMES = frozenset({"", "http", "https"})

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
TABLE_WRAP_RE = re.compile(r"(<table>.*?</table>)", re.DOTALL)


def _is_safe_url(url: str, allowed_schemes: frozenset[str]) -> bool:
    u = url.strip()
    if not u or any(ord(c) < 32 for c in u):
        return False
    parsed = urlsplit(u)
    if not parsed.scheme and parsed.netloc:
        # Block protocol-relative URLs (e.g., //evil.example/...)
        return False
    return parsed.scheme.lower() in allowed_schemes


class _HTMLSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self._drop_depth = 0
        self._open_stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in DROP_VOID_TAGS:
            return
        if self._drop_depth > 0:
            if t in DROP_CONTENT_TAGS:
                self._drop_depth += 1
            return
        if t in DROP_CONTENT_TAGS:
            self._drop_depth = 1
            return
        if t not in ALLOWED_TAGS:
            return

        clean_attrs: list[str] = []
        is_ext_link = False
        for k, v in attrs:
            if v is None:
                continue
            attr = k.lower()
            if t == "a" and attr == "href":
                if _is_safe_url(v, SAFE_LINK_SCHEMES):
                    clean_attrs.append(f'href="{html.escape(v.strip(), quote=True)}"')
                    if urlsplit(v.strip()).scheme.lower() in ("http", "https"):
                        is_ext_link = True
            elif t == "a" and attr == "title":
                clean_attrs.append(f'title="{html.escape(v, quote=True)}"')
            elif t == "img" and attr == "src":
                if _is_safe_url(v, SAFE_IMG_SCHEMES):
                    clean_attrs.append(f'src="{html.escape(v.strip(), quote=True)}"')
            elif t == "img" and attr in ("alt", "title"):
                clean_attrs.append(f'{attr}="{html.escape(v, quote=True)}"')
            elif t in ("code", "pre") and attr == "class":
                safe_classes = [c for c in v.split() if LANG_CLASS_RE.match(c)]
                if safe_classes:
                    clean_attrs.append(f'class="{" ".join(safe_classes)}"')
            elif t in ("div", "p", "span", "li") and attr == "class":
                safe_classes = [c for c in v.split() if c in SAFE_BLOCK_CLASSES]
                if safe_classes:
                    clean_attrs.append(f'class="{" ".join(safe_classes)}"')
            elif t == "details" and attr == "open":
                clean_attrs.append("open")
            elif t in ("th", "td") and attr == "align":
                if v.lower() in ("left", "center", "right"):
                    clean_attrs.append(f'align="{v.lower()}"')
            elif t in ("th", "td") and attr in ("colspan", "rowspan"):
                if v.isdigit():
                    clean_attrs.append(f'{attr}="{v}"')

        if is_ext_link:
            clean_attrs.append('rel="noopener noreferrer"')

        attr_str = (" " + " ".join(clean_attrs)) if clean_attrs else ""
        self.parts.append(f"<{t}{attr_str}>")
        if t not in VOID_TAGS:
            self._open_stack.append(t)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._drop_depth > 0:
            if t in DROP_CONTENT_TAGS:
                self._drop_depth -= 1
            return
        if t in ALLOWED_TAGS and t not in VOID_TAGS and t in self._open_stack:
            while self._open_stack:
                top = self._open_stack.pop()
                self.parts.append(f"</{top}>")
                if top == t:
                    break

    def handle_data(self, data: str) -> None:
        if self._drop_depth == 0:
            self.parts.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        if self._drop_depth == 0:
            self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._drop_depth == 0:
            self.parts.append(f"&#{name};")

    def get_html(self) -> str:
        while self._open_stack:
            self.parts.append(f"</{self._open_stack.pop()}>")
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
