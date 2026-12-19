"""Markdown rendering with HTML sanitization and LaTeX math protection for KaTeX."""

from __future__ import annotations

import html
import re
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
    "strong", "b", "em", "i", "u", "s", "del", "sup", "sub",
    "code", "pre", "blockquote",
    "ul", "ol", "li",
    "table", "thead", "tbody", "tr", "th", "td",
    "a", "img", "span", "div",
})
VOID_TAGS = frozenset({"br", "hr", "img"})
DROP_CONTENT_TAGS = frozenset({
    "script", "style", "iframe", "object", "embed", "svg", "math",
    "form", "input", "textarea", "button", "select", "option", "meta", "link",
})
LANG_CLASS_RE = re.compile(r"^language-[A-Za-z0-9_+-]{1,32}$")
SAFE_LINK_SCHEMES = frozenset({"", "http", "https", "mailto"})
SAFE_IMG_SCHEMES = frozenset({"", "http", "https"})


def _is_safe_url(url: str, allowed_schemes: frozenset[str]) -> bool:
    u = url.strip()
    if not u or any(ord(c) < 32 for c in u):
        return False
    parsed = urlsplit(u)
    return parsed.scheme.lower() in allowed_schemes


class _HTMLSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self._drop_depth = 0
        self._open_stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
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

    raw_html = md.markdown(protected, extensions=["fenced_code", "tables", "sane_lists", "nl2br"])
    safe_html = sanitize_html(raw_html)
    return re.sub(r"OJMATHPH(\d+)X", lambda m: stash[int(m.group(1))], safe_html)
