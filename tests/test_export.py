"""整理與匯出：內容選擇、Markdown 排版、檔名、網頁的匯出表單與連線檢查。"""

import http.client
import unittest
from urllib.parse import quote, unquote, urlencode

from test_recall import server  # 先由 test_recall 設定暫存的來源與資料目錄
import bundle
import threading

PROJ = "-home-u-export"


def block(who, text, date="2026-10-05", time="12:00"):
    return {"who": who, "date": date, "time": time, "line": 1, "text": text, "tags": []}


def document(blocks, fmt="md", level="key", masked=True, picked=None, title="標題"):
    writer = bundle.Writer(fmt, level, masked)
    try:
        writer.add(title, "demo", blocks, picked)
        return b"".join(writer.chunks()).decode(), writer.filename()
    finally:
        writer.close()


CHAT = [
    block("Q", "第一題"),
    block("A", "先看看\n⚙ Bash ls\n中間說明\n⚙ Read a.py\n第一題的結論"),
    block("Q+", "插話"),
    block("A", "壓縮前的說明"),
    block("系統", "_（此處對話被壓縮摘要）_"),
    block("A", "⚙ Bash make\n壓縮後的結論\n⚙ Bash git status"),
    block("Q", "第三題"),
    block("A", "⚙ Bash only"),
]


class SelectTest(unittest.TestCase):
    def texts(self, *args):
        return [(b["who"], b["text"]) for b in bundle.select(CHAT, *args)]

    def test_key_keeps_every_prompt_and_last_answer(self):
        self.assertEqual(self.texts("key"), [
            ("Q", "第一題"), ("A", "第一題的結論"), ("Q+", "插話"), ("A", "壓縮後的結論"),
            ("Q", "第三題"), ("A", bundle.NO_ANSWER),
        ])

    def test_normal_drops_only_tools_and_full_drops_nothing(self):
        normal = self.texts("normal")
        self.assertIn(("A", "先看看\n\n中間說明\n\n第一題的結論"), normal)
        self.assertEqual(len(normal), 7)
        self.assertFalse(any(bundle.TOOL in text for _, text in normal))
        self.assertEqual(bundle.select(CHAT, "full"), CHAT)

    def test_picked_messages_only(self):
        self.assertEqual(self.texts("key", {0, 3}), [("Q", "第一題"), ("A", "壓縮前的說明")])


class MarkdownTest(unittest.TestCase):
    def test_body_cannot_break_the_outline(self):
        answer = "# 大標\n```sh\n# 註解 <b>\n```\n底線標題\n---\n<!-- 沒關閉\n行內 `<div>` 與 <div>\n已跳脫 \\<git>\n```py\n沒關閉"
        text, _ = document([block("Q", "# 這是指令註解\n第二行"), block("A", answer), block("Q", "後面")])
        for want in ("\n### 大標\n", "\n# 註解 <b>\n", "底線標題\n\n---", "\\<!-- 沒關閉", "`<div>` 與 \\<div>",
                     "已跳脫 \\<git>", "沒關閉\n```\n\n## 問", "\n\\# 這是指令註解  \n"):
            self.assertIn(want, text)

    def test_tool_lines_become_code(self):
        self.assertEqual(bundle.tool_line("⚙ Bash echo `x`"), "- ⚙ Bash `` echo `x` ``")
        self.assertEqual(bundle.tool_line("⚙ Stop"), "- ⚙ Stop")

    def test_secrets_are_masked_in_every_format(self):
        key = "sk-" + "a1B2c3D4" * 4
        rows = [block("Q", f"用 {key}"), block("A", "好")]
        for fmt in bundle.FORMATS:
            text, name = document(rows, fmt, title=f"金鑰 {key}")
            self.assertNotIn(key, text + name)
            self.assertIn("已遮蔽 2 處金鑰", text)
        self.assertIn(key, document(rows, masked=False)[0])
        self.assertIn("未遮蔽金鑰", document(rows, masked=False)[0])

    def test_filename_is_valid_on_windows(self):
        name = document(CHAT, title='部署: a/b\\c*?"<x>|' + "長" * 100 + ". ")[1]
        self.assertRegex(name, r'^2026-10-05_部署 a b c x 長+\.md$')
        self.assertLess(len(name), 80)


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = server.ROOT / PROJ
        folder.mkdir(parents=True, exist_ok=True)
        cls.rels = []
        for day, sid, title in (("2026-11-02", "e2", "較晚的"), ("2026-11-01", "e1", "較早的")):
            path = folder / f"{day}_{sid}.md"
            path.write_text(f"# {title}\n\n## 我  {day} 09:00  <!-- L1 -->\n\n問 {sid}\n\n## AI  {day} 09:01  <!-- L2 -->\n\n答 {sid}\n", encoding="utf-8")
            cls.rels.append(path.relative_to(server.ROOT).as_posix())
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        for path in (server.ROOT / PROJ).iterdir():
            path.unlink()
        (server.ROOT / PROJ).rmdir()

    def request(self, method, path, form=None, **headers):
        con = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=30)
        try:
            con.request(method, path, urlencode(form) if form else None, {k.replace("_", "-"): v for k, v in headers.items()})
            reply = con.getresponse()
            return reply.status, reply.read().decode(), dict(reply.headers)
        finally:
            con.close()

    def test_merges_sessions_by_time(self):
        status, text, headers = self.request("POST", "/export", {"f": "\r\n".join(self.rels), "title": "主題/整理"})
        self.assertEqual(status, 200)
        self.assertIn("1. 2026-11-01 較早的\n2. 2026-11-02 較晚的", text)
        self.assertLess(text.index("答 e1"), text.index("答 e2"))
        self.assertIn("2026-11-01_主題 整理.md", unquote(headers["Content-Disposition"]))

    def test_single_session_with_picked_message(self):
        status, text, _ = self.request("POST", "/export", {"f": self.rels[0], "pick": "1", "fmt": "txt"})
        self.assertEqual(status, 200)
        self.assertIn("A 09:01:\n答 e2", text)
        self.assertNotIn("問 e2", text)

    def test_pages_offer_export(self):
        self.assertIn(f'data-f="{self.rels[0]}"', self.request("GET", f"/?p={PROJ}")[1])
        page = self.request("GET", f"/v?f={quote(self.rels[0])}")[1]
        self.assertIn('id="exp1"', page)
        self.assertIn('class="pick" value="1"', page)

    def test_rejects_bad_requests(self):
        good = {"f": self.rels[0]}
        for form, want in (
            ({"f": "../../etc/passwd"}, 404), ({"f": f"{self.rels[0]}\n../x.md"}, 404), ({"level": "key"}, 404),
            ({**good, "pick": "1;2"}, 400), ({**good, "pick": "99"}, 400), ({"f": "x" * server.EXPORT_BODY}, 413),
        ):
            self.assertEqual(self.request("POST", "/export", form)[0], want, str(form)[:60])
        self.assertEqual(self.request("POST", "/export", good, Origin="http://evil.example")[0], 403)
        self.assertEqual(self.request("POST", "/export", good, Origin="null")[0], 403)
        self.assertEqual(self.request("POST", "/other", good)[0], 404)

    def test_rejects_foreign_host_names(self):
        for method, path, form in (("GET", "/", None), ("GET", "/healthz", None), ("POST", "/export", {"f": self.rels[0]})):
            self.assertEqual(self.request(method, path, form, Host="evil.example:8787")[0], 403)
        for host in ("localhost:8787", "LOCALHOST", "127.0.0.1", "[::1]:8787", "192.168.1.2"):
            self.assertTrue(server.host_ok(host), host)
        for host in ("", "localhost.evil.example", "127.0.0.1.evil.example", "[bad"):
            self.assertFalse(server.host_ok(host), host)
        server.ALLOWED_HOSTS.add("chat.example")
        try:
            self.assertTrue(server.host_ok("chat.example:443"))
        finally:
            server.ALLOWED_HOSTS.clear()


if __name__ == "__main__":
    unittest.main()
