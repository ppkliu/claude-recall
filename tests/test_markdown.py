"""Markdown 轉 HTML：常見寫法、安全、極端輸入。"""

import re
import time
import unittest

import test_recall  # noqa: F401  先設定暫存目錄與匯入路徑
from mdhtml import highlight, message, render


class RenderTest(unittest.TestCase):
    def check(self, source, *wants):
        got = render(source)
        for want in wants:
            self.assertIn(want, got)
        return got

    def test_blocks(self):
        self.check("# 標題 #\n內文\n第二行", "<h1>標題</h1>", "<p>內文<br>\n第二行</p>")
        self.check("```py\na < b\n\n# 註解\n```\n後面", "<code>a &lt; b\n\n# 註解</code>", "<p>後面</p>")
        self.check("> 引用\n> - 項目", "<blockquote><p>引用</p><ul><li>項目</li></ul></blockquote>")
        self.check("---", "<hr>")
        self.check("```\n沒關閉", "<code>沒關閉</code>")

    def test_lists(self):
        self.check("- a\n  - b\n- [x] c\n- [ ] d", "<li>a<ul><li>b</li>", "<li>☑ c</li>", "<li>☐ d</li>")
        self.check("3. 三\n4. 四", '<ol start="3">')
        self.check("1. 步驟\n   ```sh\n   ls\n   ```\n2. 下一步", "<code>ls</code>", "<li>下一步</li>")
        self.check("說明\n    - 縮排的清單", "<ul>\n<li>縮排的清單</li>\n</ul>")

    def test_table(self):
        got = self.check("| a | b |\n|---|--:|\n| `x` | 1\\|2 |\n| 少一格 |", "<th>a</th>", '<td class="right">1|2</td>')
        self.assertEqual(got.count("<tr>"), 3)
        self.assertEqual(got.count("<td"), 4)

    def test_inline(self):
        self.check("**粗**字 *斜* ~~刪~~ `a*b*` snake_case_name *.md", "<strong>粗</strong>字 <em>斜</em> <del>刪</del>",
                   "<code>a*b*</code>", "snake_case_name *.md")
        self.check("這是**「重點」**文字", "<strong>「重點」</strong>文字")
        self.check("見 https://example.com/a_b。下一句", '<a href="https://example.com/a_b"', "</a>。下一句")

    def test_content_cannot_inject_html_or_links(self):
        for source in ("<script>x</script>", "`<script>`", "```<script>\n<script>\n```", "|<script>|b|\n|-|-|\n|<script>|c|",
                       "[<script>](http://a)", "# <script>", "\0" + "0\0<script>"):
            self.assertNotIn("<script", render(source))
        for url in ("javascript:alert(1)", "JaVaScRiPt:x", "data:text/html,x", "bak/a.md", "//evil"):
            self.assertNotIn("<a ", render(f"[x]({url})"))
        got = render('[x](http://a/"onmouseover="x) ![圖](http://t/x.png)')
        self.assertNotIn('"onmouseover', got)
        self.assertNotIn("<img", got)

    def test_hostile_input_is_fast(self):
        for source in ("*a " * 30000, "`a``b" * 10000, "[" * 30000, "[a](" * 20000, ">" * 5000, "|" * 20000 + "\n" + "|-" * 20000,
                       "\n".join(" " * (2 * i) + "- x" for i in range(400)), "- " * 20000 + "x", "~~a " * 9000):
            started = time.perf_counter()
            render(source)
            self.assertLess(time.perf_counter() - started, 3, source[:20])

    def test_message_and_highlight(self):
        got = message("先看\n⚙ Bash ls <x>\n**好**")
        self.assertEqual(got, '<p>先看</p>\n<div class="t">⚙ Bash ls &lt;x&gt;</div>\n<p><strong>好</strong></p>')
        marked = highlight(render("strong **strong** [s](http://strong)"), re.compile("strong"))
        self.assertIn("<strong><mark>strong</mark></strong>", marked)
        self.assertIn('href="http://strong"', marked)


if __name__ == "__main__":
    unittest.main()
