"""匯出、搜尋索引、每月打包、深度搜尋、原始內容讀取的端對端測試。

用暫存目錄當作來源與資料目錄，不碰真實資料：
    python3 -m unittest discover -s tests
"""

import fcntl
import gzip
import json
import os
import resource
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CORE = Path(os.environ.get("RECALL_CORE", ROOT / "core" / "target" / "release" / "recall-core"))
WORK = Path(tempfile.mkdtemp(prefix="recall-test-"))
os.environ["CHAT_SRC"] = str(WORK / "src")
os.environ["CHAT_OUT"] = str(WORK / "data")
os.environ["CODEX_SRC"] = str(WORK / "codex" / "sessions")
os.environ["RECALL_MIRROR"] = str(WORK / "mirror")
os.environ.pop("CODEX_ALL", None)
os.environ.setdefault("RECALL_CORE", str(CORE))
sys.path.insert(0, str(ROOT))

import codex  # noqa: E402
import export_chats  # noqa: E402
import mirror  # noqa: E402
import notes_index  # noqa: E402
import raw_store  # noqa: E402
import redact  # noqa: E402
import server  # noqa: E402

PROJ = "-home-u-demo"
OLD = "aaaaaaaa-0000-0000-0000-000000000001"
NEW = "bbbbbbbb-0000-0000-0000-000000000002"
OLD_MONTH = "2026-10"
SUB = f"{PROJ}/{OLD}/subagents/agent-a1.jsonl"
HAS_CORE = CORE.is_file() and not os.environ.get("RECALL_NO_CORE")
CODEX_CWD = "/home/u/codex_demo"
CODEX_PROJ = "-home-u-codex-demo"
CX_MAIN, CX_SUB, CX_EXEC, CX_GUARD = (f"019f0000-0000-7000-8000-00000000000{i}" for i in range(1, 5))
CX_MONTH = "2026-09"
needs_core = unittest.skipUnless(HAS_CORE, "recall-core 未建置（cd core && cargo build --release）")


def record(kind, stamp, content, **extra):
    return {"type": kind, "timestamp": stamp, "message": {"content": content}, **extra}


def write_session(sid, rows, mtime=None, rel=None):
    path = WORK / "src" / (rel or f"{PROJ}/{sid}.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


def write_codex(sid, rows, source="vscode", day="2026/09/03", mtime=None, **meta):
    """寫一段 Codex 對話；rows 是 (記錄種類, 內容)。"""
    stamp = day.replace("/", "-") + "T04:00:0"
    head = {"id": sid, "session_id": sid, "cwd": CODEX_CWD, "source": source, "base_instructions": {"text": "x"}, **meta}
    records = [{"type": "session_meta", "payload": head}] + [{"type": t, "payload": p} for t, p in rows]
    path = WORK / "codex" / "sessions" / day / f"rollout-{day.replace('/', '-')}T04-00-00-{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"timestamp": f"{stamp}{min(i, 9)}Z", "ordinal": i, **r}, ensure_ascii=False) for i, r in enumerate(records)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    moment = mtime or time.mktime((*map(int, day.split("/")), 12, 0, 0, 0, 0, -1))
    os.utime(path, (moment, moment))
    return path


def message(role, *texts):
    kind = "output_text" if role == "assistant" else "input_text"
    return "response_item", {"type": "message", "role": role, "content": [{"type": kind, "text": t} for t in texts]}


def collect(months, query, **options):
    """深度搜尋的事件依 (段, 月份) 收集起來，並檢查輸出順序：Rust 依段、Python 依月份，各段的三個事件都在。"""
    events = list(raw_store.deep_events(months, query, **options))
    got = {(e["tier"], e["month"]): e for e in events}
    assert len(got) == len(events) == 3 * len(months), events
    return got


def run_export(*flags):
    old_argv = sys.argv
    sys.argv = ["export_chats.py", *flags]
    try:
        export_chats.main()
    finally:
        sys.argv = old_argv


@contextmanager
def running_server():
    """啟動測試伺服器，產生 get(路徑, cookie) -> 內文。"""
    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def get(path, cookie=""):
        request = urllib.request.Request(f"http://127.0.0.1:{httpd.server_port}{path}", headers={"Cookie": cookie})
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8")

    try:
        yield get
    finally:
        httpd.shutdown()
        httpd.server_close()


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
            record("user", "2026-10-05T04:04:00Z", "前情摘要 zebra-sum", isCompactSummary=True),
            record("assistant", "2026-10-05T04:05:00Z", [{"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "sleep 1", "timeout": 120000}}]),
        ]
        old_time = time.mktime((2026, 10, 5, 12, 0, 0, 0, 0, -1))
        cls.old_path = write_session(OLD, cls.old_rows, old_time)
        write_session(NEW, [record("user", now, "鏡像 測試 kb_outbox")])
        sub_rows = [
            record("user", "2026-10-05T04:01:10Z", "子代理任務 zebra-sub"),
            record("assistant", "2026-10-05T04:01:20Z", [{"type": "text", "text": "zebra-sub 查完了"}]),
        ]
        write_session(None, sub_rows, old_time, rel=SUB)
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
        self.assertEqual(notes_index.search("鏡像")["total_sessions"], 1)  # 兩個字：不走索引但結果正確
        # 舊版 SQLite 的 trigram 對兩個中文字的 LIKE 會回 0 筆，所以短查詢必須改用 instr
        self.assertTrue(notes_index.match_clause("鏡像")[0].startswith("instr"))
        self.assertEqual(notes_index.search("鏡像", sort="rank")["hits"], 1)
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
        found = raw_store.deep_search(OLD_MONTH, "ragflow")
        tiers = {(c["tier"], c["kind"]) for c in found["cands"]}
        self.assertIn(("C", "輸出"), tiers)
        self.assertIn(("B", "⚙ Bash"), tiers)
        self.assertIn(("A", "AI"), tiers)
        text = " ".join(c["snippet"] for c in found["cands"])
        self.assertIn("ragflow-secret-output", text)
        self.assertNotIn("注入說明", text)
        self.assertNotIn("系統提醒", text)
        self.assertGreaterEqual(found["raw_lines"], 4)

    def test_6_read_window_from_archive(self):
        window = raw_store.read_window(f"{PROJ}/{OLD}.jsonl", 6, before=1, after=1, prefer_backup=True)
        self.assertIn("ragflow-secret-output", " ".join(e["text"] for e in window["entries"]))
        self.assertEqual(window["skipped"], 0)

    def test_7_server_rejects_bad_raw_paths(self):
        self.assertFalse(server.raw_rel_ok("../etc/passwd.jsonl"))
        self.assertFalse(server.raw_rel_ok("/etc/x.jsonl"))
        self.assertTrue(server.raw_rel_ok(f"{PROJ}/{OLD}.jsonl"))
        self.assertIsNone(server.safe_file("../../etc/passwd"))

    @needs_core
    def test_8_rust_core_matches_python(self):
        months = raw_store.available_months()
        same_keys = ("hits", "unique", "sessions", "truncated")

        def run():
            # Python 用 1 個 worker 留在本行程，下面替換的 locate 才有效；Rust 的檔案清單由本行程交給它
            return {
                "python": collect(months, "ragflow", workers=1, engine="python"),
                "raw": collect(months, "ragflow", workers=2, engine="rust", store=False),
                "store": collect(months, "ragflow", workers=2, engine="rust"),
            }

        def same(got):
            for key, py in got["python"].items():
                raw, store = got["raw"][key], got["store"][key]
                self.assertEqual((raw["engine"], store["engine"]), ("rust", "rust"))
                for name in same_keys:
                    self.assertEqual(py[name], raw[name], f"{key} {name}")
                    self.assertEqual(py[name], store[name], f"{key} {name} (文字庫)")
                for name in ("raw_lines", "scanned_mb"):  # 讀原始紀錄時連掃描統計都相同
                    self.assertEqual(py[name], raw[name], f"{key} {name}")
            return got

        plain = same(run())
        self.assertTrue(plain["store"][("C", OLD_MONTH)]["hits"])
        self.assertGreater(plain["store"][("A", OLD_MONTH)]["store_sessions"], 0)
        self.assertEqual(plain["raw"][("A", OLD_MONTH)]["store_sessions"], 0)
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
            archived = same(run())
        finally:
            raw_store.locate = original
        for tier in raw_store.TIERS:
            self.assertEqual(
                {h["line"] for h in archived["raw"][(tier, OLD_MONTH)]["hits"]},
                {h["line"] for h in plain["raw"][(tier, OLD_MONTH)]["hits"]},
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
        month_idx = raw_store.available_months().index(OLD_MONTH)
        for tier in ("B", "C"):  # 工具呼叫、工具輸出各自排在自己段的標題之後
            order = raw_store.TIERS.index(tier) * 1000 + 1 + month_idx
            self.assertIn(f'<h3 id="tier-{tier}" style="order:{order - 1 - month_idx}">', body)
            self.assertIn(f'<section style="order:{order}">', body)
        self.assertIn("#tier-A{display:none}", body)  # 提問與回答已在索引列出，A 段沒有其他命中
        self.assertIn("</mark>-secret-output", body)  # 只有原始備份裡才有的工具輸出
        self.assertIn("深度搜尋完成", body)
        self.assertTrue(body.rstrip().endswith("</html>"))

    def test_10_deep_search_matches_json_escaped_text(self):
        # 原始紀錄裡 `"` 存成 `\\"`、`\\` 存成 `\\\\`：查詢要先跳脫再比對原始位元組
        engines = ["python"] + (["rust"] if HAS_CORE else [])
        for engine in engines:
            for query in ('"fatal-x"', "c:\\users\\demo", '"FATAL-X" 於 c:'):
                with self.subTest(engine=engine, query=query):
                    got = collect([OLD_MONTH], query, workers=1, engine=engine)
                    self.assertEqual(sum(e["unique"] for e in got.values()), 1)
                    self.assertEqual(got[("A", OLD_MONTH)]["hits"][0]["line"], 8)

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

    def test_12_tiers_kinds_and_newest_first(self):
        engines = ["python"] + (["rust"] if HAS_CORE else [])
        for engine in engines:
            with self.subTest(engine=engine):
                got = collect([OLD_MONTH], "zebra-sub", workers=1, engine=engine)  # 子代理的提問與回答都算 C
                self.assertEqual([got[(t, OLD_MONTH)]["unique"] for t in raw_store.TIERS], [0, 0, 2])
                self.assertEqual({h["rel"] for h in got[("C", OLD_MONTH)]["hits"]}, {SUB})
                # 索引不收子代理筆記，所以略過索引種類時，子代理的提問與回答仍要列出
                got = collect([OLD_MONTH], "zebra-sub", workers=1, engine=engine, skip=server.INDEXED_KINDS)
                self.assertEqual(got[("C", OLD_MONTH)]["unique"], 2)
                got = collect([OLD_MONTH], "zebra-sum", workers=1, engine=engine)
                self.assertEqual([h["kind"] for h in got[("A", OLD_MONTH)]["hits"]], ["摘要"])
                # 工具呼叫只比對參數值：參數名稱 timeout、command 不算命中，值 120000 算
                for query, count in (("timeout", 0), ("command", 0), ("120000", 1), ("sleep 1", 1)):
                    got = collect([OLD_MONTH], query, workers=1, engine=engine)
                    self.assertEqual(got[("B", OLD_MONTH)]["unique"], count, query)
                # 同一段裡由新到舊；skip 掉的種類不列出但仍佔去重
                got = collect([OLD_MONTH], "ragflow", workers=1, engine=engine)
                self.assertEqual([h["line"] for h in got[("A", OLD_MONTH)]["hits"]], [7, 2])
                got = collect([OLD_MONTH], "ragflow", workers=1, engine=engine, skip=("AI", "我"))
                self.assertEqual(got[("A", OLD_MONTH)]["unique"], 0)
                self.assertEqual(got[("C", OLD_MONTH)]["unique"], 1)

    @needs_core
    def test_13_text_store_fresh_and_window_matches_raw(self):
        self.assertEqual(raw_store.sync_text()["built"], 0)  # 匯出時已建好
        with open(raw_store.TEXT / ".lock", "w") as lock:  # 另一個建立正在進行時略過
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("skipped", raw_store.sync_text())
        for rel in raw_store.all_sessions():
            self.assertTrue(raw_store.text_fresh(rel), rel)
        rel = f"{PROJ}/{OLD}.jsonl"
        for line in (1, 6, 9, 11):
            store = raw_store.read_window(rel, line, before=3, after=3)
            raw = raw_store.read_window(rel, line, before=3, after=3, prefer_backup=True)
            self.assertEqual(store["source"], "文字庫")
            for key in ("start", "end", "more", "skipped", "entries"):
                self.assertEqual(store[key], raw[key], f"L{line} {key}")
        # 原始紀錄變動後文字庫過期，下次匯出重建
        new_rel = f"{PROJ}/{NEW}.jsonl"
        new_path = WORK / "src" / new_rel
        with new_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record("assistant", "2026-12-02T00:00:00Z", [{"type": "text", "text": "新回答"}]), ensure_ascii=False) + "\n")
        self.assertIsNone(raw_store.text_fresh(new_rel))
        self.assertNotEqual(raw_store.read_window(new_rel, 1)["source"], "文字庫")
        result = raw_store.sync_text()
        self.assertEqual((result["built"], result["failed"]), (1, []))
        self.assertEqual(raw_store.read_window(new_rel, 1)["source"], "文字庫")
        # 壞掉的文字庫當作沒有，回到原始紀錄
        store = raw_store.text_path(new_rel)
        store.write_bytes(store.read_bytes()[:-3])
        self.assertIsNone(raw_store.text_fresh(new_rel))
        self.assertEqual(raw_store.sync_text()["built"], 1)

    @needs_core
    def test_22_deep_search_with_few_file_descriptors(self):
        """對話數超過檔案描述元上限時仍要全部搜到：180 個文字庫、上限 32 個檔案。"""
        target = {"rel": f"{PROJ}/{OLD}.jsonl", "kind": "source", "path": str(self.old_path)}
        target["text"] = str(raw_store.text_path(target["rel"]))
        months = [{"month": str(i), "targets": [target]} for i in range(180)]
        result = subprocess.run(
            [str(CORE), "deep"],
            input=json.dumps({"query": "ragflow", "months": months}).encode(),
            capture_output=True,
            env=raw_store.core_env(),
            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32)),
        )
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(len(events), 3 * 180)
        self.assertEqual([e["errors"] for e in events if e["errors"]], [])
        self.assertEqual({e["store_sessions"] for e in events}, {1})
        self.assertEqual({e["unique"] for e in events if e["tier"] == "C"}, {1})

    def test_14_rank_prefers_prompts_and_final_answers(self):
        tf = notes_index.weighted_tf
        turn = "先查 zeta\n⚙ Bash 找 zeta\n中間 zeta\n⚙ Read x\n結論 zeta"
        self.assertAlmostEqual(tf("A", turn, "zeta"), 2.0 + 0.4 + 1.0 * 2)
        self.assertEqual(tf("Q", "問 zeta", "zeta"), 2.0)
        self.assertGreater(tf("A", "⚙ Bash x\n答案 zeta", "zeta"), tf("A", "中間 zeta\n⚙ Bash x", "zeta"))
        self.assertGreater(tf("A", "中間 zeta\n⚙ Bash x", "zeta"), tf("A", "⚙ Bash zeta", "zeta"))

    def test_15_deep_paging_and_project_filter(self):
        original = server.PAGE
        server.PAGE = 1
        try:
            with running_server() as get:
                first = get(f"/?q=zebra-sub&deep=1&m={OLD_MONTH}")
                self.assertIn(f'<option value="{PROJ}">', first)
                self.assertIn("&t=C&o=1", first)
                pages = [get(f"/?q=zebra-sub&p={PROJ}&deep=1&m={OLD_MONTH}&t=C&o={o}") for o in (0, 1, 2)]
                self.assertIn(f'<option value="{PROJ}" selected>', pages[0])
                self.assertIn("查完了", pages[0])  # 新的在前
                self.assertNotIn("&line=1&", pages[0])  # 提問在第 1 行（文字同時是對話標題，所以看行號）
                self.assertIn("&line=1&", pages[1])
                self.assertIn("較新的", pages[1])
                self.assertNotIn("較舊的", pages[1])
                self.assertIn("沒有更多結果", pages[2])
                other = get(f"/?q=zebra-sub&p=-nope&deep=1&m={OLD_MONTH}")
                self.assertNotIn("查完了", other)
        finally:
            server.PAGE = original

    def test_16_subagent_links_to_parent_and_raw(self):
        sub_md = server.md_for(SUB)
        self.assertTrue(sub_md.endswith("-sub.md"))
        self.assertEqual(server.raw_rel(sub_md), SUB)
        main_md = server.md_for(f"{PROJ}/{OLD}.jsonl")
        with running_server() as get:
            for path in (f"/v?f={sub_md}", f"/raw?r={SUB}&line=1", f"/raw?f={sub_md}&line=1"):
                body = get(path)
                self.assertIn(f'所屬主對話：<a href="/v?f={main_md}">', body, path)
            self.assertNotIn("所屬主對話", get(f"/v?f={main_md}"))
            with self.assertRaises(urllib.error.HTTPError):
                get("/v?f=../state.json")

    def test_17_redact_secrets_only(self):
        body = "a1B2c3D4" * 4
        for text in (
            "sk-" + body, "ghp_" + body, "hf_" + body, "ragflow-" + body, "AKIA" + "A1B2C3D4E5F6G7H8",
            "eyJ" + body + "." + body + "." + body, "Authorization: Bearer " + body,
            f"API_KEY={body}", f'{{"token": "{body}"}}', f'{{\\"password\\": \\"{body}\\"}}',
        ):
            masked = redact.redact(f"前 {text} 後")
            self.assertNotIn(body[:8], masked, text[:12])
            self.assertTrue(masked.startswith("前 ") and masked.endswith(" 後"), masked)
        self.assertEqual(redact.redact("postgres://kb:pa55word@db:5432/x"), "postgres://kb:••••@db:5432/x")
        self.assertEqual(redact.redact("PASSWORD=hunter22"), "PASSWORD=••••")
        self.assertNotIn("MIIB", redact.redact("-----BEGIN RSA PRIVATE KEY-----\nMIIB\n-----END RSA PRIVATE KEY-----"))
        self.assertNotIn(body[8:24], redact.redact("…" + body))  # 片段從金鑰中間切開
        for text in (
            "token = request.headers['x1']", "password: string", "max_tokens=4096", "API_KEY=\nMODEL=qwen3-27b-chat",
            "API_KEY=${RAGFLOW_KEY_2}", "ragflow-1-0-image-for-new-hosts-test", "task-sk-1", OLD, "http://localhost:8787/a@b",
            "postgres://${USER}:${PASS}@db", "…完成第 3 步",
        ):
            self.assertEqual(redact.redact(text), text)

    def test_18_server_masks_by_default_and_toggles(self):
        key = "sk-" + "a1B2c3D4" * 4
        rel = f"{PROJ}/cccccccc-0000-0000-0000-000000000003.jsonl"
        now = time.strftime("%Y-%m-%dT12:00:00Z", time.gmtime())
        write_session(None, [record("user", now, f"我的金鑰是 {key} zulu")], rel=rel)
        run_export()
        md = server.md_for(rel)
        paths = (f"/v?f={md}", f"/txt?f={md}", f"/raw?r={rel}&line=1", "/?q=zulu", "/?q=zulu&deep=1")
        middle = "a1B2c3D4" * 12
        self.assertNotIn(middle[:40], server.cut_shown(middle + " zulu"))
        self.assertEqual(server.cut_shown("一般文字 zulu"), "一般文字 zulu")
        with running_server() as get:
            for path in paths:
                masked, plain = get(path), get(path, cookie="a=1; mask=0")
                self.assertIn("zulu", masked, path)
                self.assertNotIn(key[:12], masked, path)
                self.assertIn(key, plain, path)
        self.assertIn(key, (server.ROOT / md).read_text(encoding="utf-8"))  # 檔案不動

    def test_91_verify_and_clean_bak(self):  # 依字母順序排在 test_3 打包之後
        result = raw_store.verify()
        self.assertEqual((result["bad"], result["checked"]), ([], 2))
        extra = raw_store.BAK / PROJ / "dddddddd.jsonl.gz"  # 沒有封存的檔案不能刪
        extra.write_bytes(b"not gzip")
        listed = raw_store.clean_bak()
        self.assertEqual((len(listed["safe"]), listed["keep"]), (2, [extra]))
        self.assertTrue(all(p.exists() for p in listed["safe"]))  # 預設只列出
        raw_store.clean_bak(delete=True)
        self.assertEqual([p for p in raw_store.BAK.rglob("*") if p.is_file()], [extra])
        archive = raw_store.ARCHIVE / f"{OLD_MONTH}.tar.xz"
        good = archive.read_bytes()
        try:
            archive.write_bytes(good[: len(good) // 2])
            self.assertTrue(raw_store.verify()["bad"])
            self.assertEqual(raw_store.main(["raw_store.py", "verify"]), 1)
            self.assertIn("封存檔驗證有", server.warnings(server.sync_state())[0])
        finally:
            archive.write_bytes(good)
        self.assertEqual(raw_store.main(["raw_store.py", "verify"]), 0)
        self.assertEqual(server.warnings(server.sync_state()), [])

    def test_20_stale_sync_warning_and_log_rotation(self):
        now = datetime.now().astimezone()
        state = {"md": (now - timedelta(hours=5)).isoformat(), "raw": (now - timedelta(hours=30)).isoformat()}
        self.assertEqual(server.warnings(state, now), ["精簡檔同步已 5 小時沒有更新"])
        log = export_chats.OUT / "export.log"
        log.write_text("x" * 50)
        self.assertFalse(export_chats.rotate_log(limit=100))
        self.assertTrue(export_chats.rotate_log(limit=10))
        self.assertFalse(log.exists())
        self.assertEqual((export_chats.OUT / "export.log.1").read_text(), "x" * 50)

    def test_24_title_falls_back_to_first_prompt(self):
        stamp = "2026-10-05T04:00:00Z"
        path = WORK / "untitled.jsonl"
        rows = [record("assistant", stamp, [{"type": "text", "text": "先說話"}]), record("user", stamp, "檢查\n omega  設定")]
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        _, title, parts = export_chats.convert(path)
        self.assertEqual((title, export_chats.first_prompt(parts)), ("", "檢查 omega 設定"))
        self.assertEqual(export_chats.first_prompt([]), "")

    def test_25_unwritable_data_directory_is_reported(self):
        with mock.patch.object(server.os, "access", return_value=False):
            self.assertIn("資料目錄無法寫入", server.warnings({})[0])
        self.assertEqual(server.warnings({}), [])

    def test_21_export_rules(self):
        stamp = "2026-10-05T04:00:00Z"
        paste = '看這個 <pasted_content id="p1">\n貼上內容\n</pasted_content id="p1">'
        rows = [
            record("user", stamp, "略過的說明", isMeta=True),
            record("user", stamp, paste),
            record("assistant", stamp, [
                {"type": "thinking", "thinking": "不匯出的思考"},
                {"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": {}},
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "ls\n -la", "description": ""}},
            ]),
            record("user", stamp, [
                {"type": "tool_result", "tool_use_id": "b1", "content": "不匯出的輸出"},
                {"type": "tool_result", "tool_use_id": "q1", "content": [{"type": "text", "text": "選 A"}]},
                {"type": "image"},
            ]),
            {"type": "attachment", "timestamp": stamp,
             "attachment": {"type": "queued_command", "origin": {"kind": "human"}, "prompt": "順便看一下"}},
            {"type": "custom-title", "customTitle": "自訂標題"},
        ]
        path = WORK / "rules.jsonl"
        path.write_text("壞掉的行\n" + "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        first, title, parts = export_chats.convert(path)
        text = "\n".join(parts)
        self.assertEqual((first, title), (stamp, "自訂標題"))
        for gone in ("略過的說明", "不匯出的思考", "不匯出的輸出"):
            self.assertNotIn(gone, text)
        page = WORK / "2026-10-05_rules.md"
        page.write_text("# 自訂標題\n" + text + "\n", encoding="utf-8")
        _, blocks = notes_index.parse(page)
        self.assertEqual([b["who"] for b in blocks], ["Q", "A", "Q答", "Q", "Q+"])
        self.assertEqual((blocks[0]["tags"], blocks[0]["line"]), (["p1"], 3))
        self.assertEqual(blocks[0]["text"], "看這個 貼上內容")
        self.assertIn("⚙ Bash ls -la", blocks[1]["text"])
        self.assertEqual(blocks[3]["text"], "_[圖片]_")

    def test_92_codex_sessions(self):  # 排在最後：會多出新的專案與月份
        ide = "# Context from my IDE setup:\n\n## Open tabs:\n- a.py\n\n## My request for Codex:\n幫我看 kappa 的問題\n"
        attached = "# Files mentioned by the user:\n\n## note.txt: /x/kappa.txt\n\n## My request for Codex:\n"  # 只附檔案、沒有寫提問
        patch = "*** Begin Patch\n*** Update File: kappa.py\n+x"
        write_codex(CX_MAIN, [
            message("developer", "kappa 系統指示"),
            message("user", "# AGENTS.md instructions for /x\nkappa 規則", "<environment_context>kappa</environment_context>"),
            message("user", ide),
            ("event_msg", {"type": "item_completed", "item": {"text": "kappa 重複的事件"}}),
            message("assistant", "我來看 kappa"),
            ("response_item", {"type": "function_call", "name": "exec_command", "call_id": "c1",
                               "arguments": json.dumps({"cmd": 'grep "kappa x" a\\b', "yield_time_ms": 1000})}),
            ("response_item", {"type": "function_call_output", "call_id": "c1", "output": "kappa 第 3 行"}),
            ("response_item", {"type": "custom_tool_call", "name": "apply_patch", "call_id": "c2", "input": patch}),
            ("response_item", {"type": "custom_tool_call_output", "call_id": "c2", "output": [
                {"type": "input_text", "text": "kappa 已套用"}, {"type": "input_image", "image_url": "data:kappa"}]}),
            ("response_item", {"type": "function_call", "name": "spawn_agent", "call_id": "c3",
                               "arguments": json.dumps({"task_name": "t", "message": "gAAAAABkappa"})}),
            ("response_item", {"type": "web_search_call", "action": {"type": "search", "query": "kappa 文件"}}),
            ("response_item", {"type": "reasoning", "summary": [], "encrypted_content": "kappa"}),
            ("compacted", {"message": "", "replacement_history": ["kappa"]}),
            message("assistant", "kappa 修好了"),
        ])
        write_codex(CX_SUB, [message("assistant", "子代理的 kappa 結論"), message("user", attached)],
                    source={"subagent": {"thread_spawn": {"parent_thread_id": CX_MAIN}}}, session_id=CX_MAIN,
                    parent_thread_id=CX_MAIN, subagent_history_start_ordinal=3, cwd="/elsewhere",
                    agent_nickname="Tesla", agent_path="/root/check_kappa")
        write_codex(CX_EXEC, [message("user", "kappa 批次")], source="exec")
        write_codex(CX_GUARD, [message("user", "kappa 審查")], source={"subagent": {"other": "guardian"}}, parent_thread_id=CX_MAIN)
        (WORK / "codex" / "session_index.jsonl").write_text(
            json.dumps({"id": CX_MAIN, "thread_name": "舊標題"}) + "\n" + json.dumps({"id": CX_MAIN, "thread_name": "檢查 kappa"}) + "\n"
        )
        run_export("--raw")
        main = f"{CODEX_PROJ}/codex-{CX_MAIN}.jsonl"
        sub = f"{CODEX_PROJ}/codex-{CX_MAIN}/subagents/codex-{CX_SUB}.jsonl"
        self.assertEqual({r for r in raw_store.all_sessions() if codex.is_codex(r)}, {main, sub})  # exec 與審查不收

        page = server.ROOT / server.md_for(main)
        title, blocks = notes_index.parse(page)
        text = page.read_text(encoding="utf-8")
        self.assertEqual((title, page.name), ("檢查 kappa", f"2026-09-03_codex-{CX_MAIN}.md"))
        self.assertEqual((blocks[0]["who"], blocks[0]["text"], blocks[0]["line"]), ("Q", "幫我看 kappa 的問題", 4))
        for gone in ("規則", "系統指示", "重複的事件", "gAAAA", "Open tabs"):
            self.assertNotIn(gone, text)
        self.assertIn('⚙ exec_command grep "kappa x" a\\b', text)
        self.assertIn("⚙ apply_patch *** Begin Patch *** Update File: kappa.py", text)
        sub_title, sub_blocks = notes_index.parse(server.ROOT / server.md_for(sub))
        self.assertEqual((sub_title, sub_blocks[0]["text"]), ("子代理 Tesla check_kappa", "子代理的 kappa 結論"))

        runs = {"python": {"engine": "python", "workers": 1}}
        if HAS_CORE:
            runs |= {"raw": {"engine": "rust", "store": False}, "store": {"engine": "rust"}}
        for query, counts in (("kappa", [3, 3, 4]), ('"kappa x" a\\b', [0, 1, 0]), ("gAAAAAB", [0, 0, 0]), ('"', [0, 1, 0])):
            got = {name: collect([CX_MONTH], query, **options) for name, options in runs.items()}
            for name, events in got.items():
                self.assertEqual([events[(t, CX_MONTH)]["unique"] for t in raw_store.TIERS], counts, (query, name))
                for tier in raw_store.TIERS:
                    self.assertEqual(events[(tier, CX_MONTH)]["hits"], got["python"][(tier, CX_MONTH)]["hits"], (query, name))

        self.assertIn("kappa.txt", sub_blocks[1]["text"])
        with running_server() as get:
            listing = get(f"/?p={CODEX_PROJ}")
            self.assertIn('<span class="tag">Codex</span>', listing)
            self.assertNotIn('<span class="tag">Codex</span>', get(f"/?p={PROJ}"))
            self.assertIn(f"rollout-2026-09-03T04-00-00-{CX_MAIN}.jsonl", get(f"/v?f={server.md_for(main)}"))
            self.assertIn("kappa 第 3 行", get(f"/raw?r={main}&line=7"))
            self.assertIn("所屬主對話", get(f"/raw?r={sub}&line=3"))

        # 同月份已經有封存檔也能另外打包
        self.assertIn(f"{CX_MONTH}-codex", raw_store.due_months())
        self.assertTrue(raw_store.pack(f"{CX_MONTH}-codex")["verified"])
        self.assertEqual(raw_store.verify()["bad"], [])
        for path in (WORK / "codex" / "sessions").rglob("*.jsonl"):  # 原始檔被清除後仍可從封存檔搜尋
            path.rename(path.with_suffix(".gone"))
        codex.sources()
        self.assertEqual(raw_store.locate(main)[0], "archive")
        self.assertEqual(raw_store.available_months(CODEX_PROJ), [CX_MONTH])
        got = collect([CX_MONTH], "kappa", proj=CODEX_PROJ, workers=1, engine="python")
        self.assertEqual([got[(t, CX_MONTH)]["unique"] for t in raw_store.TIERS], [3, 3, 4])
        with running_server() as get:
            self.assertIn("已被清除", get(f"/v?f={server.md_for(main)}"))

    def test_93_pack_continues_after_a_failed_month(self):
        bad, good = (raw_store.RAW / PROJ / f"eeeeeeee-{m}.jsonl.gz" for m in ("07", "08"))
        row = json.dumps(record("user", "2026-08-05T04:00:00Z", "lambda")).encode() + b"\n"
        for path, data, month in ((bad, gzip.compress(row)[:-6], 7), (good, gzip.compress(row), 8)):
            path.write_bytes(data)
            moment = time.mktime((2026, month, 5, 12, 0, 0, 0, 0, -1))
            os.utime(path, (moment, moment))
        self.assertEqual([m for m in raw_store.due_months() if m < "2026-09"], ["2026-07", "2026-08"])
        self.assertEqual(raw_store.main(["raw_store.py", "pack", "2026-07", "2026-08"]), 1)
        self.assertTrue(bad.exists())  # 失敗的月份原檔不動，其他月份照常打包
        self.assertFalse((raw_store.ARCHIVE / "2026-07.tar.xz").exists())
        self.assertTrue((raw_store.ARCHIVE / "2026-08.tar.xz").exists())
        self.assertFalse(good.exists())
        self.assertIn("封存失敗：2026-07", server.warnings(server.sync_state())[0])
        self.assertEqual(raw_store.main(["raw_store.py", "pack", "2026-08"]), 0)  # 沒重試到的失敗仍保留
        self.assertIn("封存失敗：2026-07", server.warnings(server.sync_state())[0])
        stat = bad.stat()
        bad.write_bytes(gzip.compress(row))
        os.utime(bad, (stat.st_mtime, stat.st_mtime))  # 月份由修改時間決定
        self.assertEqual(raw_store.main(["raw_store.py", "pack", "2026-07"]), 0)
        self.assertEqual(server.warnings(server.sync_state()), [])
        self.assertEqual(raw_store.verify(["2026-07", "2026-08"])["bad"], [])

    def test_23_deep_page_lists_files_once(self):
        with mock.patch.object(raw_store, "month_targets", wraps=raw_store.month_targets) as listed:
            body = "".join(server._deep_body("", "ragflow", "", ()))
        self.assertIn("深度搜尋完成", body)
        self.assertEqual(listed.call_count, 1)

    def test_94_second_copy(self):
        run = ["mirror.py"]
        self.assertEqual(mirror.main(run), 0)  # 沒有目的地：不做事，也不提示
        self.assertNotIn("mirror", server.sync_state())
        mirror.DEST.mkdir()
        self.assertEqual(mirror.main(run), 1)
        self.assertIn("同一顆磁碟", server.warnings(server.sync_state())[0])
        self.assertEqual(list(mirror.DEST.iterdir()), [])

        plain = mirror.sync
        with mock.patch.object(mirror, "sync", lambda: plain(allow_same_disk=True)):
            gz = raw_store.RAW / PROJ / "ffffffff-09.jsonl.gz"
            row = json.dumps(record("user", "2026-06-05T04:00:00Z", "sigma")).encode() + b"\n"
            moment = time.mktime((2026, 6, 5, 12, 0, 0, 0, 0, -1))
            gz.write_bytes(gzip.compress(row))
            os.utime(gz, (moment, moment))
            self.assertEqual(mirror.main(run), 0)
            self.assertEqual(server.warnings(server.sync_state()), [])
            for folder in mirror.FOLDERS:
                want = {p.relative_to(raw_store.DATA): p.read_bytes() for p in (raw_store.DATA / folder).rglob("*") if p.is_file()}
                got = {p.relative_to(mirror.DEST): p.read_bytes() for p in (mirror.DEST / folder).rglob("*") if p.is_file()}
                self.assertTrue(want)
                self.assertEqual(want, got)
            self.assertEqual(mirror.sync()["copied"], 0)

            # 來源壞掉：不蓋掉目的地好的那一份，頁首提示
            copy = mirror.DEST / gz.relative_to(raw_store.DATA)
            good = gz.read_bytes()
            gz.write_bytes(good[:-6])
            self.assertEqual(mirror.main(run), 1)
            self.assertEqual(copy.read_bytes(), good)
            self.assertIn("第二份備份有 1 個檔案失敗", server.warnings(server.sync_state())[0])
            gz.write_bytes(good)
            os.utime(gz, (moment, moment))
            self.assertEqual(mirror.main(run), 0)

            # 打包後：封存檔複製完成才刪掉目的地的 .gz；來源不見但沒有封存的檔案保留
            lost = raw_store.RAW / PROJ / "99999999-06.jsonl.gz"
            lost.write_bytes(good)
            mirror.sync()
            lost.unlink()
            self.assertTrue(raw_store.pack("2026-06")["verified"])
            self.assertEqual(mirror.sync()["removed"], 1)
            self.assertFalse(copy.exists())
            self.assertTrue((mirror.DEST / "raw/archive/2026-06.tar.xz").exists())
            self.assertTrue((mirror.DEST / lost.relative_to(raw_store.DATA)).exists())

            self.assertEqual(mirror.main([*run, "verify"]), 0)
            with open(mirror.DEST / "raw/archive/2026-06.tar.xz", "r+b") as stream:
                stream.write(b"x")
            self.assertEqual(mirror.main([*run, "verify"]), 1)
            self.assertIn("第二份備份驗證有 1 項不一致", server.warnings(server.sync_state())[0])


if __name__ == "__main__":
    unittest.main()
