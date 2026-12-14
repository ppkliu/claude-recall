"""整理與匯出：內容選擇、Markdown 排版、檔名、網頁的匯出表單與連線檢查。"""

import http.client
import io
import json
import re
import threading
import unittest
import zipfile
from urllib.parse import quote, unquote, urlencode

from test_recall import server  # 先由 test_recall 設定暫存的來源與資料目錄
import bundle
import raw_store

PROJ = "-home-u-export"


def block(who, text, date="2026-10-05", time="12:00"):
    return {"who": who, "date": date, "time": time, "line": 1, "text": text, "tags": []}


def document(blocks, fmt="md", level="key", masked=True, picked=None, title="標題"):
    writer = bundle.Writer(fmt, level, masked)
    try:
        writer.add(title, "demo", blocks, picked)
        name, _, chunks = writer.output()
        return b"".join(chunks).decode(), name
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


class SplitTest(unittest.TestCase):
    def test_split_keeps_every_line_and_closes_fences(self):
        text = "開頭\n```py\n" + "\n".join(f"line {i}" for i in range(300)) + "\n```\n結尾"
        pieces = bundle.split_body(text, 500)
        self.assertGreater(len(pieces), 3)
        for piece in pieces:
            self.assertLessEqual(len(piece), 500)
            self.assertEqual(piece.count("```") % 2, 0)
        lines = [row for piece in pieces for row in piece.split("\n") if not row.startswith("```")]
        self.assertEqual(lines, [row for row in text.split("\n") if not row.startswith("```")])
        self.assertEqual("".join(bundle.split_body("長" * 2000, 500)), "長" * 2000)
        self.assertEqual(bundle.split_body("短", 500), ["短"])

    def build(self, limit, count=30):
        writer = bundle.Writer("ai", "key", True, "主題", True, limit)
        self.addCleanup(writer.close)
        for number in range(2):
            rows = [block("Q" if i % 2 == 0 else "A", f"內容{number}-{i}。" + "字" * 400) for i in range(count)]
            writer.add(f"對話{number}", "demo", rows)
        return writer.output()

    def test_ai_export_splits_into_zip(self):
        name, kind, chunks = self.build(6000)
        self.assertEqual((name, kind), ("2026-10-05_主題.zip", "application/zip"))
        with zipfile.ZipFile(io.BytesIO(b"".join(chunks))) as packed:
            docs = [packed.read(n).decode() for n in packed.namelist()]
            self.assertIn(f"2026-10-05_主題_1of{len(docs)}.md", packed.namelist()[0])
        self.assertGreater(len(docs), 3)
        for number, doc in enumerate(docs, 1):
            self.assertLessEqual(len(doc), 6000)
            self.assertIn("請整理成摘要", doc)
            self.assertIn(f"第 {number} 份，共 {len(docs)} 份", doc)
            self.assertIn("\n## ", doc)
        self.assertEqual(sorted(re.findall(r"內容\d-\d+。", "".join(docs))), sorted(f"內容{n}-{i}。" for n in range(2) for i in range(30)))

    def test_small_ai_export_is_one_file(self):
        name, _, chunks = self.build(100_000, 4)
        text = b"".join(chunks).decode()
        self.assertEqual(name, "2026-10-05_主題.md")
        self.assertNotIn("第 1 份", text)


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
        self.assertIn("2026.11.02 09:01 A:\n答 e2", text)
        self.assertNotIn("問 e2", text)

    def test_pages_offer_export(self):
        self.assertIn(f'data-f="{self.rels[0]}"', self.request("GET", f"/?p={PROJ}")[1])
        page = self.request("GET", f"/v?f={quote(self.rels[0])}")[1]
        self.assertIn('id="exp1"', page)
        self.assertIn('class="pick" value="1"', page)

    def test_html_export_is_self_contained(self):
        status, text, headers = self.request("POST", "/export", {"f": "\n".join(self.rels), "fmt": "html"})
        self.assertEqual((status, headers["Content-Type"]), (200, "text/html; charset=utf-8"))
        self.assertIn('<a href="#s2">2026-11-02 較晚的</a>', text)
        self.assertIn('<h2 id="s2">2. 較晚的</h2>', text)
        self.assertTrue(text.rstrip().endswith("</body></html>"))
        for gone in ("<script", "<link", "src="):
            self.assertNotIn(gone, text)

    def test_whole_project_or_month(self):
        scope = {"p": PROJ, "m": "2026-11", "level": "key"}
        size = json.loads(self.request("GET", "/scope?" + urlencode(scope))[1])
        self.assertEqual((size["sessions"], size["messages"]), (2, 4))
        status, text, headers = self.request("POST", "/export", {**scope, "scope": "1"})
        self.assertEqual(status, 200)
        self.assertIn("2 段對話", text)
        self.assertIn("export 2026-11 對話整理", unquote(headers["Content-Disposition"]))
        empty = {**scope, "m": "2020-01"}
        self.assertEqual(json.loads(self.request("GET", "/scope?" + urlencode(empty))[1])["sessions"], 0)
        self.assertEqual(self.request("POST", "/export", {**empty, "scope": "1"})[0], 400)
        self.assertEqual(server.in_month([block("Q", "a", "2026-10-31"), block("A", "b", "2026-11-01")], "2026-11"), {1})

    def test_messages_show_date_and_time(self):
        link = quote(self.rels[0])
        page = self.request("GET", f"/v?f={link}")[1]
        self.assertIn('data-h="2026.11.02 09:01 A:"', page)
        self.assertIn("2026.11.02 09:01 A:\n答 e2", self.request("GET", f"/txt?f={link}")[1])
        self.assertEqual(server.heading(block("系統", "x", "", "")), "系統:")

    def test_sidebar_lists_conversation_titles(self):
        link = quote(self.rels[0])
        nav = self.request("GET", f"/v?f={link}&p={PROJ}")[1].split("<nav>")[1].split("</nav>")[0]
        self.assertIn(f'<a class="on" href="/v?f={link}&p={PROJ}" aria-label="較晚的" data-t="較晚的"', nav)
        self.assertRegex(nav, r'data-i="更新：\d{4}\.\d\d\.\d\d \d\d:\d\d\n開始：2026\.11\.02\n專案：export">')
        self.assertRegex(nav, r'aria-hidden="true">較</i><span>較晚的</span>')
        self.assertNotIn("<span>export", nav)
        self.assertEqual(nav.count('class="on"'), 1)

    def test_paths_and_export_share_one_section(self):
        page = self.request("GET", f"/v?f={quote(self.rels[0])}")[1]
        block = page.split('<details class="exp info"')[1].split("</details>")[0]
        self.assertIn("<summary>檔案路徑、匯出與相關訊息</summary>", block)
        for label in ("原始", "精簡", "備份"):
            self.assertIn(f"<b>{label}</b>", block)
        self.assertIn('<form id="exp1"', block)
        self.assertEqual(page.count("<details"), 1)

    def test_messages_can_be_folded(self):
        page = self.request("GET", f"/v?f={quote(self.rels[0])}")[1]
        self.assertIn('title="展開這一則">答 e2</div><div class="c"><pre hidden>', page)
        self.assertIn("全部展開", page)
        self.assertIn("全部摺疊", page)
        self.assertIn(f"FIRST={server.OPEN_FIRST},", page)
        self.assertNotIn("foldInit()</script>", self.request("GET", "/")[1])
        self.assertEqual(server.preview("## 標題\n\n⚙ Bash ls\n- **重點** `a_b`\n2 * 3"), "標題 重點 a_b 2 * 3")
        self.assertEqual(server.preview("⚙ Bash ls"), "⚙ Bash ls")
        self.assertEqual(server.preview(""), "")
        for rows, want in ((["好"], " one"), (["好", "", " "], " one"), (["好", "⚙ Bash ls"], " onet"), (["a", "b"], ""),
                           (["字" * 45], " one"), (["字" * 46], ""), (["⚙ a", "⚙ b"], " onet")):
            self.assertEqual(server.one_line(rows), want, rows)
        self.assertIn('<div class="b one" data-h=', page)
        self.assertEqual(len(server.preview("字" * 999)), server.PREVIEW + 1)

    def test_sidebar_limit_keeps_current(self):
        items = [{"rel": f"p/2026-01-01_{i}.md", "proj": "p", "title": f"<題>{i}", "mtime": 1e9 - i} for i in range(130)]
        nav = server.nav_html(items, current="p/2026-01-01_120-sub.md")
        self.assertEqual(nav.count("data-t="), server.NAV_MAX + 1)
        self.assertIn('class="on" href="/v?f=p/2026-01-01_120.md"', nav)
        self.assertIn("更多對話（共 130 段）", nav)
        self.assertNotIn("<題>", nav)
        for title, want in (("VSCode 設定", ">VS<"), ("[a] b", ">A<"), ("「繼續」", ">繼<"), ("---", ">?<")):
            self.assertIn(want, server.session_icon({"title": title, "proj": "p"}))
        day = 86400
        now = server.datetime(2026, 12, 14, 12).timestamp()
        self.assertEqual([server.age_label(now - n * day, now) for n in (0, 1, 6, 7, 20)], ["今天", "昨天", "過去 7 天", "2026.12", "2026.11"])

    def test_markdown_view_can_be_turned_off(self):
        page = f"/v?f={quote(self.rels[0])}"
        on, off = self.request("GET", page)[1], self.request("GET", page, Cookie="md=0")[1]
        self.assertIn('<pre hidden>答 e2</pre><div class="md"><p>答 e2</p></div>', on)
        self.assertIn(".md table{", on)
        self.assertIn("<pre>問 e2</pre>", on)  # 提問維持純文字
        self.assertIn("<pre>答 e2</pre>", off)
        self.assertNotIn('<div class="md">', off)

    def test_sync_button(self):
        source = server.SRC / PROJ / "syncsync-0000.jsonl"
        source.parent.mkdir(parents=True, exist_ok=True)
        row = {"type": "user", "timestamp": "2026-11-03T04:00:00Z", "message": {"content": "剛剛說的話"}}
        source.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        try:
            self.assertEqual(self.request("POST", "/sync", Origin="http://evil.example")[0], 403)
            self.assertEqual(self.request("GET", "/sync")[0], 404)
            status, body, _ = self.request("POST", "/sync")
            self.assertEqual(status, 200, body)
            self.assertGreaterEqual(json.loads(body)["changed"], 1)
            self.assertIn("剛剛說的話", self.request("GET", f"/?p={PROJ}")[1])
            self.assertEqual(json.loads(self.request("POST", "/sync")[1]), {"changed": 0})
            with server.SYNC:
                self.assertEqual(self.request("POST", "/sync")[0], 409)
        finally:
            source.unlink()
            for path in (*server.ROOT.glob("*/*_syncsync-0000.md"), *raw_store.TEXT.glob("*/syncsync-0000*")):
                path.unlink()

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
