"""Unit tests for GFM Markdown rendering and HTML sanitization."""

from __future__ import annotations

import unittest

from oj.markdown_render import render_markdown


class MarkdownRenderTests(unittest.TestCase):
    def test_blockquotes_and_nested_blockquotes(self) -> None:
        html = render_markdown("> 인용문 첫 줄\n> 인용문 둘째 줄\n>\n>> 중첩 인용 $a > b$")
        self.assertIn("<blockquote>", html)
        self.assertIn("인용문 첫 줄", html)
        self.assertEqual(html.count("<blockquote>"), 2)
        self.assertIn("$a &gt; b$", html)

    def test_github_alerts(self) -> None:
        html = render_markdown("> [!NOTE]\n> 주의 사항입니다.\n\n> [!WARNING]\n> **경고** 내용")
        self.assertIn('class="markdown-alert markdown-alert-note"', html)
        self.assertIn('<p class="markdown-alert-title">Note</p>', html)
        self.assertIn("주의 사항입니다.", html)
        self.assertIn('class="markdown-alert markdown-alert-warning"', html)
        self.assertIn("<strong>경고</strong>", html)

    def test_strikethrough_ignores_code_and_math(self) -> None:
        html = render_markdown("~~삭제됨~~ `~~코드~~` $a ~~ b$")
        self.assertIn("<del>삭제됨</del>", html)
        self.assertIn("<code>~~코드~~</code>", html)
        self.assertIn("$a ~~ b$", html)

    def test_task_lists_and_table_wrap(self) -> None:
        html = render_markdown("- [x] 완료\n- [ ] 미완료\n\n| A | B |\n|---|---|\n| 1 | 2 |")
        self.assertIn('class="task-list-item"', html)
        self.assertIn('class="task-box task-box-checked"', html)
        self.assertIn('<div class="table-wrap"><table>', html)

    def test_sanitizer_blocks_script_and_allows_rich_html(self) -> None:
        html = render_markdown(
            '<script>alert(1)</script>'
            '<style>.box > span { color: red; }</style>'
            '<div class="box" style="text-align:center"><center><span>ok</span></center></div>'
            '<svg viewBox="0 0 10 10"><circle cx="5" cy="5" r="4" /></svg>'
            '<img src="javascript:alert(1)" onerror="alert(2)">'
            '<img src="/problems/1000/assets/fig.png" alt="fig" width="320">'
        )
        self.assertNotIn("<script>", html)
        self.assertNotIn("alert(1)", html)
        self.assertNotIn("onerror", html)
        self.assertIn("<style>.box > span { color: red; }</style>", html)
        self.assertIn('class="box"', html)
        self.assertIn('style="text-align:center"', html)
        self.assertIn("<center><span>ok</span></center>", html)
        self.assertIn("<svg", html)
        self.assertIn("<circle", html)
        self.assertIn('src="/problems/1000/assets/fig.png"', html)
        self.assertIn('width="320"', html)

    def test_html_comments_preserved_in_problem_statement(self) -> None:
        html = render_markdown(
            "<!-- 상단 주석 -->\n\n"
            "본문 <!-- 인라인 주석 --> 내용\n\n"
            "<!--\n여러 줄\n주석\n-->\n"
            "<script><!-- 스크립트 내부 주석은 제거 --></script>"
        )
        self.assertIn("<!-- 상단 주석 -->", html)
        self.assertIn("<!-- 인라인 주석 -->", html)
        self.assertIn("<!--\n여러 줄\n주석\n-->", html)
        self.assertNotIn("스크립트 내부 주석은 제거", html)


if __name__ == "__main__":
    unittest.main()
