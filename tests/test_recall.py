"""匯出、搜尋索引、每月打包、深度搜尋、原始內容讀取的端對端測試。

用暫存目錄當作來源與資料目錄，不碰真實資料：
    python3 -m unittest discover -s tests
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = Path(os.environ.get("RECALL_CORE", ROOT / "core" / "target" / "release" / "recall-core"))
WORK = Path(tempfile.mkdtemp(prefix="recall-test-"))
os.environ["CHAT_SRC"] = str(WORK / "src")
os.environ["CHAT_OUT"] = str(WORK / "data")
os.environ.setdefault("RECALL_CORE", str(CORE))
sys.path.insert(0, str(ROOT))

import export_chats  # noqa: E402
import notes_index  # noqa: E402
import raw_store  # noqa: E402
import server  # noqa: E402

PROJ = "-home-u-demo"
OLD = "aaaaaaaa-0000-0000-0000-000000000001"
NEW = "bbbbbbbb-0000-0000-0000-000000000002"
OLD_MONTH = "2026-10"


def record(kind, stamp, content, **extra):
    return {"type": kind, "timestamp": stamp, "message": {"content": content}, **extra}


def write_session(sid, rows, mtime=None):
    path = WORK / "src" / PROJ / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


def run_export(*flags):
    old_argv = sys.argv
    sys.argv = ["export_chats.py", *flags]
    try:
        export_chats.main()
    finally:
        sys.argv = old_argv


class RecallTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        now = time.strftime("%Y-%m-%dT12:00:00Z", time.gmtime())
        cls.old_rows = [
            {"type": "ai-title", "aiTitle": "部署 RAGFlow"},
            record("user", "2026-10-05T04:00:00Z", "請部署 RAGFlow 知識庫"),
            {"type": "attachment", "timestamp": "2026-10-05T04:00:01Z", "attachment": {"type": "nested_memory", "content": "ragflow 注入說明"}},
            record("user", "2026-10-05T04:00:02Z", "<system-reminder>ragflow 系統提醒</system-reminder>真正的問題"),
            record("assistant", "2026-10-05T04:01:00Z", [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ragflow-cli status"}}]),
            record("user", "2026-10-05T04:01:05Z", [{"type": "tool_result", "tool_use_id": "t1", "content": "ERROR: ragflow-secret-output 100%"}]),
            record("assistant", "2026-10-05T04:02:00Z", [{"type": "text", "text": "完成，RAGFlow 已啟動"}]),
            record("assistant", "2026-10-05T04:03:00Z", [{"type": "text", "text": '日誌出現 "fatal-x" 於 C:\\Users\\demo'}]),
        ]
        old_time = time.mktime((2026, 10, 5, 12, 0, 0, 0, 0, -1))
        cls.old_path = write_session(OLD, cls.old_rows, old_time)
        write_session(NEW, [record("user", now, "壓縮 測試 kb_outbox")])
        run_export("--raw")

    def test_1_export_writes_line_markers(self):
        page = next((WORK / "data" / "md" / PROJ).glob(f"*_{OLD}.md"))
        self.assertTrue(page.name.startswith("2026-10-05"))
        title, blocks = notes_index.parse(page)
        self.assertEqual(title, "部署 RAGFlow")
        self.assertEqual(blocks[0]["line"], 2)
        self.assertNotIn("系統提醒", page.read_text(encoding="utf-8"))

    def test_2_index_search_filters_and_sorts(self):
        self.assertTrue(notes_index.ready())
        hits = notes_index.search("ragflow")
        self.assertEqual([s["file"].split("_", 1)[1] for s in hits["sessions"]], [f"{OLD}.md"])
        self.assertEqual(notes_index.search("ragflow", month="2026-01")["hits"], 0)
        self.assertEqual(notes_index.search("壓縮")["total_sessions"], 1)  # 兩個字：不走索引但結果正確
        # 舊版 SQLite 的 trigram 對兩個中文字的 LIKE 會回 0 筆，所以短查詢必須改用 instr
        self.assertTrue(notes_index.match_clause("壓縮")[0].startswith("instr"))
        self.assertEqual(notes_index.search("壓縮", sort="rank")["hits"], 1)
        self.assertEqual(notes_index.search("kb_outbox")["total_sessions"], 1)  # 底線要跳脫
        self.assertEqual(notes_index.search("kb%outbox")["total_sessions"], 0)
        self.assertGreater(notes_index.search("ragflow", sort="rank")["sessions"][0]["score"], 0)

    def test_3_pack_verifies_and_moves_gz(self):
        rel = f"{PROJ}/{OLD}.jsonl"
        self.assertEqual(raw_store.due_months(), [OLD_MONTH])
        result = raw_store.pack(OLD_MONTH)
        self.assertTrue(result["verified"])
        self.assertFalse((raw_store.RAW / f"{rel}.gz").exists())
        self.assertTrue((raw_store.BAK / f"{rel}.gz").exists())
        self.assertIn(rel, raw_store.load_manifest()["members"])
        with raw_store.open_raw(rel, prefer_backup=True) as (stream, label):
            self.assertEqual(stream.read(), self.old_path.read_bytes())
            self.assertIn("封存", label)
        self.assertIn("skipped", raw_store.pack(OLD_MONTH))

    def test_4_archived_session_not_recopied_until_changed(self):
        rel = f"{PROJ}/{OLD}.jsonl"
        run_export("--raw")
        self.assertFalse((raw_store.RAW / f"{rel}.gz").exists())
        with self.old_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record("user", "2026-12-01T00:00:00Z", "續用"), ensure_ascii=False) + "\n")
        run_export("--raw")
        self.assertTrue((raw_store.RAW / f"{rel}.gz").exists())
        self.assertIn("skipped", raw_store.pack(OLD_MONTH))  # 已封存月份的續用對話留在本月 .gz

    def test_5_deep_search_skips_noise(self):
        result = raw_store.deep_search(OLD_MONTH, "ragflow")
        kinds = {h["kind"] for h in result["hits"]}
        self.assertIn("輸出", kinds)
        self.assertIn("⚙ Bash", kinds)
        text = " ".join(h["snippet"] for h in result["hits"])
        self.assertIn("ragflow-secret-output", text)
        self.assertNotIn("注入說明", text)
        self.assertNotIn("系統提醒", text)
        self.assertGreater(result["raw_lines"], result["unique"] - 1)

    def test_6_read_window_from_archive(self):
        window = raw_store.read_window(f"{PROJ}/{OLD}.jsonl", 6, before=1, after=1, prefer_backup=True)
        self.assertIn("ragflow-secret-output", " ".join(e["text"] for e in window["entries"]))
        self.assertEqual(window["skipped"], 0)

    def test_7_server_rejects_bad_raw_paths(self):
        self.assertFalse(server.raw_rel_ok("../etc/passwd.jsonl"))
        self.assertFalse(server.raw_rel_ok("/etc/x.jsonl"))
        self.assertTrue(server.raw_rel_ok(f"{PROJ}/{OLD}.jsonl"))
        self.assertIsNone(server.safe_file("../../etc/passwd"))

    @unittest.skipUnless(
        CORE.is_file() and not os.environ.get("RECALL_NO_CORE"), "recall-core 未建置（cd core && cargo build --release）"
    )
    def test_8_rust_core_matches_python(self):
        months = raw_store.available_months()

        def both():
            got = {}
            # Python 用 1 個 worker 留在本行程，下面替換的 locate 才有效；Rust 的檔案清單由本行程交給它
            for engine, workers in (("python", 1), ("rust", 2)):
                got[engine] = dict(raw_store.deep_search_months(months, "ragflow", workers=workers, engine=engine))
            return got

        def same(got):
            for month in months:
                py, rs = got["python"][month], got["rust"][month]
                self.assertEqual(rs["engine"], "rust")
                for key in ("hits", "unique", "raw_lines", "sessions", "scanned_mb", "truncated"):
                    self.assertEqual(py[key], rs[key], f"{month} {key}")

        plain = both()
        same(plain)
        self.assertTrue(plain["rust"][OLD_MONTH]["hits"])
        # 強制從封存檔讀，驗證 tar.xz 的成員與行號
        original = raw_store.locate

        def archive_first(rel, manifest=None):
            manifest = manifest or raw_store.load_manifest()
            member = manifest["members"].get(rel)
            if member:
                return "archive", raw_store.ARCHIVE / f"{member['month']}.tar.xz"
            return original(rel, manifest)

        raw_store.locate = archive_first
        try:
            archived = both()
        finally:
            raw_store.locate = original
        same(archived)
        self.assertEqual(
            {h["line"] for h in archived["rust"][OLD_MONTH]["hits"]},
            {h["line"] for h in plain["rust"][OLD_MONTH]["hits"]},
        )

    def test_9_deep_search_streams_index_first(self):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{httpd.server_port}/?q=ragflow&deep=1"
            with urllib.request.urlopen(url, timeout=30) as response:
                self.assertIsNone(response.headers.get("Content-Length"))
                body = response.read().decode("utf-8")
        finally:
            httpd.shutdown()
            httpd.server_close()
        index_at, deep_at = body.index("<h3>精簡筆記（索引）"), body.index("<h3>深度搜尋")
        self.assertLess(index_at, deep_at)
        self.assertIn(f"<section style=\"order:{raw_store.available_months().index(OLD_MONTH)}\">", body)
        self.assertIn("</mark>-secret-output", body)  # 只有原始備份裡才有的工具輸出
        self.assertIn("深度搜尋完成", body)
        self.assertTrue(body.rstrip().endswith("</html>"))

    def test_10_deep_search_matches_json_escaped_text(self):
        # 原始紀錄裡 `"` 存成 `\\"`、`\\` 存成 `\\\\`：查詢要先跳脫再比對原始位元組
        engines = ["python"] + (["rust"] if CORE.is_file() and not os.environ.get("RECALL_NO_CORE") else [])
        for engine in engines:
            for query in ('"fatal-x"', "c:\\users\\demo", '"FATAL-X" 於 c:'):
                with self.subTest(engine=engine, query=query):
                    result = dict(raw_store.deep_search_months([OLD_MONTH], query, workers=1, engine=engine))
                    self.assertEqual(result[OLD_MONTH]["unique"], 1)
                    self.assertEqual(result[OLD_MONTH]["hits"][0]["line"], 8)

    def test_11_deep_search_queues_when_slots_are_busy(self):
        original = server.DEEP_SLOTS
        server.DEEP_SLOTS = threading.BoundedSemaphore(1)
        try:
            server.DEEP_SLOTS.acquire()  # 模擬已有一個深度搜尋在進行
            parts = server.deep_stream("", "ragflow", OLD_MONTH)
            self.assertIn("排隊中", next(parts))
            threading.Timer(0.2, server.DEEP_SLOTS.release).start()
            body = "".join(parts)
            self.assertIn("深度搜尋完成", body)
            self.assertTrue(server.DEEP_SLOTS.acquire(blocking=False))  # 完成後有歸還
            server.DEEP_SLOTS.release()
            # 中途離開頁面（關閉產生器）也要歸還
            parts = server.deep_stream("", "ragflow", OLD_MONTH)
            next(parts)
            parts.close()
            self.assertTrue(server.DEEP_SLOTS.acquire(blocking=False))
        finally:
            server.DEEP_SLOTS = original


if __name__ == "__main__":
    unittest.main()
