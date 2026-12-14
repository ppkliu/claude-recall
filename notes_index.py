#!/usr/bin/env python3
"""精簡筆記的搜尋索引：SQLite FTS5 trigram（detail=none），可隨時從 md 重建。

- 一則訊息一列；月份、專案只當篩選條件
- 查詢一律用 LIKE：三個字元以上走 trigram 索引，兩個字的中文詞退回逐筆比對，結果都正確
- 相關度排序：只在命中的結果上用 Python 算 BM25，不需要 detail=full 的大索引；
  提問與每一輪的最終回答權重較高，工具呼叫的摘要較低

用法: notes_index.py sync | rebuild
"""

import math
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

DATA = Path(os.environ.get("CHAT_OUT", Path.home() / "claude-recall-data"))
MD = DATA / "md"
DB = DATA / "search.db"
ROLE = {"我": "Q", "我（中途插話）": "Q+", "我（回答提問）": "Q答", "AI": "A", "系統": "系統"}
HEAD = re.compile(r"^## (\S+)  (?:(\d{4}-\d\d-\d\d) (\d\d:\d\d))?(?:\s*<!-- L(\d+) -->)?\s*$")
PASTE = re.compile(r'<\\?/?pasted_content id="([^"]+)">\n?')
K1, B = 1.2, 0.75
TOOL = "⚙ "  # 工具呼叫摘要行的開頭
W_MAIN, W_MID, W_TOOL = 2.0, 1.0, 0.4  # 提問與最終回答、中間說明、工具呼叫摘要


def parse(path):
    """Markdown -> (標題, 區塊)。區塊含 who/date/time/line/text/tags。"""
    title, current, out = "", None, []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if current is None and not title and line.startswith("# "):
            title = PASTE.sub("", line[2:]).strip()
            continue
        match = HEAD.match(line)
        if match:
            current = {
                "who": ROLE.get(match[1], match[1]),
                "date": match[2] or "",
                "time": match[3] or "",
                "line": int(match[4]) if match[4] else 0,
                "lines": [],
            }
            out.append(current)
        elif current is not None:
            current["lines"].append(line)
    for block in out:
        text = "\n".join(block.pop("lines"))
        block["tags"] = list(dict.fromkeys(m[1] for m in PASTE.finditer(text)))
        block["text"] = PASTE.sub("", text).strip("\n")
    return title, out


def heading(block):
    """純文字與畫面上每則訊息的開頭：日期、時間、說話的人。"""
    return " ".join(filter(None, (block["date"].replace("-", "."), block["time"], block["who"]))) + ":"


def supported():
    """SQLite 3.34 以上才有 trigram。"""
    return sqlite3.sqlite_version_info >= (3, 34, 0)


def connect():
    con = sqlite3.connect(DB, timeout=15)
    con.execute("pragma journal_mode=wal")
    con.execute(
        "create virtual table if not exists msg using fts5("
        "file unindexed, proj unindexed, month unindexed, ts unindexed, who unindexed, line unindexed, "
        "body, tokenize='trigram', detail=none)"
    )
    con.execute(
        "create table if not exists doc(file text primary key, mtime real, title text, month text, rows int, chars int)"
    )
    return con


def ready():
    return supported() and DB.exists()


def sync(rebuild=False):
    """讓索引與 md 一致：只重做修改時間變了的檔案。回傳統計。"""
    started = time.perf_counter()
    con = connect()
    if rebuild:
        con.execute("delete from msg")
        con.execute("delete from doc")
    known = dict(con.execute("select file, mtime from doc"))
    pages = {p.relative_to(MD).as_posix(): p for p in MD.glob("*/*.md") if not p.stem.endswith("-sub")}
    changed = 0
    for rel, page in pages.items():
        mtime = page.stat().st_mtime
        if known.get(rel) == mtime:
            continue
        title, blocks = parse(page)
        rows = [
            (rel, page.parent.name, b["date"][:7] or page.name[:7], f"{b['date']} {b['time']}".strip(), b["who"], b["line"], b["text"])
            for b in blocks
            if b["text"].strip()
        ]
        con.execute("delete from msg where file = ?", (rel,))
        con.executemany("insert into msg values (?,?,?,?,?,?,?)", rows)
        con.execute(
            "insert or replace into doc values (?,?,?,?,?,?)",
            (rel, mtime, title, page.name[:7], len(rows), sum(len(r[6]) for r in rows)),
        )
        changed += 1
    gone = [rel for rel in known if rel not in pages]
    for rel in gone:  # md 不會被刪；這裡只處理手動搬走的情況
        con.execute("delete from msg where file = ?", (rel,))
        con.execute("delete from doc where file = ?", (rel,))
    con.commit()
    con.close()
    return {"changed": changed, "removed": len(gone), "seconds": round(time.perf_counter() - started, 2)}


def months():
    if not ready():
        return []
    con = connect()
    try:
        return [m for (m,) in con.execute("select distinct month from doc order by month desc") if m]
    finally:
        con.close()


def snippet(text, needle, width=60):
    flat = " ".join(text.split())
    at = flat.lower().find(needle)
    if at < 0:
        return flat[: width * 3]
    return ("…" if at > width else "") + flat[max(0, at - width) : at + len(needle) + width * 2]


def match_clause(query):
    """3 個字元以上用 LIKE 走 trigram 索引；少於 3 個字元改用 instr 逐筆比對。

    舊版 SQLite（實測 3.37）的 trigram 遇到 2 個中文字的 LIKE 會錯誤地回傳 0 筆，
    instr 不經過 FTS5，任何版本結果都正確。
    """
    if len(query) < 3:
        return "instr(lower(body), ?) > 0", query.lower()
    if any(ch in query for ch in "%_\\"):
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return "body like ? escape '\\'", f"%{escaped}%"
    return "body like ?", f"%{query}%"


def weighted_tf(who, body, needle):
    """命中次數依所在位置加權。

    筆記把一輪裡連續的 AI 文字與工具呼叫放在同一則，所以最終回答就是最後一次工具呼叫之後的文字，
    不必在匯出時另外標記。
    """
    text = body.lower()
    if who != "A":
        return W_MAIN * text.count(needle)
    rows, tools, last = text.split("\n"), 0, -1
    for i, row in enumerate(rows):
        if row.startswith(TOOL):
            tools += row.count(needle)
            last = i
    final = "\n".join(rows[last + 1 :]).count(needle)
    return W_MAIN * final + W_TOOL * tools + W_MID * max(0, text.count(needle) - final - tools)


def search(query, month="", proj="", sort="time", limit=200):
    """回傳 {sessions, hits, ms}；sessions 依時間或 BM25 相關度排序，每段最多 3 則命中。

    依時間排序時只為畫面上要顯示的訊息讀取內文；相關度排序才需要每則命中的內文來算 BM25。
    """
    started = time.perf_counter()
    needle = query.lower()
    rank = sort == "rank"
    clause, pattern = match_clause(query)
    sql = f"select rowid, file, ts, who, line, {'body' if rank else 'null'} from msg where {clause}"
    args = [pattern]
    if month:
        sql += " and month = ?"
        args.append(month)
    if proj:
        sql += " and proj = ?"
        args.append(proj)
    con = connect()
    try:
        rows = con.execute(sql, args).fetchall()
        total_rows, total_chars = con.execute("select coalesce(sum(rows),0), coalesce(sum(chars),0) from doc").fetchone()
        docs = {f: (t, m) for f, t, m in con.execute("select file, title, mtime from doc")}
        # BM25：把整個查詢字串當成一個詞（中文沒有斷詞，單一關鍵字查詢已足夠）
        n_hit = len(rows)
        avgdl = total_chars / total_rows if total_rows else 1
        idf = math.log(1 + (total_rows - n_hit + 0.5) / (n_hit + 0.5)) if total_rows else 0
        sessions = {}
        for rowid, file, ts, who, line, body in rows:
            score = 0.0
            if rank:
                tf = weighted_tf(who, body, needle) or W_TOOL
                score = idf * tf * (K1 + 1) / (tf + K1 * (1 - B + B * len(body) / avgdl))
            entry = sessions.setdefault(file, {"file": file, "hits": [], "score": 0.0})
            entry["hits"].append({"rowid": rowid, "ts": ts, "who": who, "line": line, "score": score, "body": body})
        for entry in sessions.values():
            title, mtime = docs.get(entry["file"], (entry["file"], 0))
            entry.update(title=title, mtime=mtime, count=len(entry["hits"]))
            if rank:
                best = sorted(entry["hits"], key=lambda h: -h["score"])
                entry["score"] = sum(h["score"] for h in best[:3])
                entry["hits"] = best[:3]
            else:
                entry["hits"] = sorted(entry["hits"], key=lambda h: h["ts"], reverse=True)[:3]
        key = (lambda s: -s["score"]) if rank else (lambda s: -s["mtime"])
        ordered = sorted(sessions.values(), key=key)
        shown = ordered[:limit]
        if not rank:  # 只讀出要顯示的內文
            wanted = [h["rowid"] for s in shown for h in s["hits"]]
            bodies = {}
            for i in range(0, len(wanted), 500):
                chunk = wanted[i : i + 500]
                marks = ",".join("?" * len(chunk))
                bodies.update(con.execute(f"select rowid, body from msg where rowid in ({marks})", chunk))
            for s in shown:
                for h in s["hits"]:
                    h["body"] = bodies.get(h["rowid"], "")
    finally:
        con.close()
    for s in shown:
        s["hits"] = [{**h, "snippet": snippet(h.pop("body"), needle)} for h in s["hits"]]
    return {
        "sessions": shown,
        "total_sessions": len(ordered),
        "hits": n_hit,
        "ms": round((time.perf_counter() - started) * 1000, 1),
    }


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("sync", "rebuild"):
        print(__doc__)
        sys.exit(2)
    if not supported():
        print(f"SQLite {sqlite3.sqlite_version} 沒有 trigram（需要 3.34 以上），略過索引")
        sys.exit(0)
    print(sync(rebuild=sys.argv[1] == "rebuild"))
