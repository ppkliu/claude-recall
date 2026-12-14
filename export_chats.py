#!/usr/bin/env python3
"""把對話 jsonl 匯出成精簡 Markdown。只新增/更新，不刪除已匯出的檔案。

用法: export_chats.py [--raw] [--rebuild]
  --raw      另存 gzip 原始檔（已封存且沒有更新的對話略過）
  --rebuild  忽略時間戳，重新產生全部 Markdown 與搜尋索引
每則訊息的標題列帶有原始檔行號（<!-- L123 -->），網頁據此連到原始內容。
匯出後同步搜尋索引 search.db（SQLite 太舊時略過），並更新有變動的對話的搜尋文字庫 text/（需要 Rust 核心）。
來源有兩個：CHAT_SRC 與 Codex CLI 的紀錄（CODEX_SRC，見 codex.py；沒有就略過）。
環境變數 CHAT_SRC / CHAT_OUT / CODEX_SRC 可改來源與輸出位置（容器內使用）。
"""

import fcntl
import gzip
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

import codex
import notes_index
import raw_store
from raw_store import DATA as OUT
from raw_store import NOISE, load_manifest

LOG_LIMIT = 1 << 20  # export.log 超過 1MB 就輪替


def blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content or []


def clean(text):
    return NOISE.sub("", text).strip()


def local_time(stamp):
    if not stamp:
        return ""
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def convert(path):
    """回傳 (第一則時間, 標題, markdown 段落)。"""
    parts, title, first, asks, speaker, number = [], "", "", set(), "", 0

    def add(who, stamp, body):
        nonlocal speaker, first
        first = first or stamp
        if who != speaker:
            parts.append(f"\n## {who}  {local_time(stamp)}  <!-- L{number} -->\n")
            speaker = who
        parts.append(body)

    with path.open(encoding="utf-8", errors="replace") as handle:
        for number, line in enumerate(handle, 1):
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("type") in codex.TYPES:
                rec = codex.normalize(rec)
            kind, stamp = rec.get("type"), rec.get("timestamp", "")
            if kind in ("ai-title", "custom-title"):
                title = rec.get("customTitle") or rec.get("aiTitle") or title
                continue
            extra = rec.get("attachment") or {}
            if extra.get("type") == "queued_command":
                if (extra.get("origin") or {}).get("kind") == "human":
                    for block in blocks(extra.get("prompt")):
                        if text := clean(block.get("text", "")):
                            add("我（中途插話）", stamp, text)
                continue
            if kind not in ("user", "assistant") or rec.get("isMeta"):
                continue
            if rec.get("isCompactSummary"):
                add("系統", stamp, "_（此處對話被壓縮摘要）_")
                continue
            for block in blocks(rec.get("message", {}).get("content")):
                btype = block.get("type")
                if btype == "text":
                    if text := clean(block.get("text", "")):
                        add("我" if kind == "user" else "AI", stamp, text)
                elif btype == "image":
                    add("我" if kind == "user" else "AI", stamp, "_[圖片]_")
                elif btype == "tool_use":
                    args = block.get("input") or {}
                    if block.get("name") in ("AskUserQuestion", "request_user_input"):
                        asks.add(block.get("id"))
                    hint = next(
                        (str(args[k]) for k in
                         ("description", "file_path", "command", "pattern",
                          "query", "url", "cmd", "input") if args.get(k)),
                        "",
                    )
                    hint = " ".join(hint.split())[:160]
                    add("AI", stamp, f"⚙ {block.get('name')} {hint}".rstrip())
                elif btype == "tool_result" and block.get("tool_use_id") in asks:
                    answer = " ".join(
                        b.get("text", "") for b in blocks(block.get("content"))
                    )
                    add("我（回答提問）", stamp, answer.strip())
    return first, title, parts


def first_prompt(parts):
    """沒有標題的對話用第一句提問當標題。"""
    for head, body in zip(parts, parts[1:]):
        if head.startswith("\n## 我  "):
            return " ".join(body.split())[:60]
    return ""


def codex_title(path):
    """Codex 的紀錄裡沒有標題：子代理用代理名稱，主對話用 Codex 的標題清單。"""
    found = codex.info(path)
    name = f"子代理 {found['name']}".rstrip() if found["root"] else codex.title(found["id"])
    return name


def stale(source, target):
    return not target.exists() or target.stat().st_mtime < source.stat().st_mtime


def same_mtime(source, target):
    """輸出檔沿用來源的修改時間，瀏覽器才能依「最後對話時間」排序。"""
    stamp = source.stat().st_mtime
    os.utime(target, (stamp, stamp))


def rotate_log(limit=LOG_LIMIT):
    """記錄檔太大時改名為 export.log.1（只留一份舊的）。正在執行的排程仍寫到改名後的檔案，下次才開新檔。"""
    log = OUT / "export.log"
    if log.exists() and log.stat().st_size > limit:
        log.replace(OUT / "export.log.1")
        return True
    return False


def main():
    """同時只有一個在執行：排程與網頁的「同步」撞在一起時，後到的等前一個完成。"""
    OUT.mkdir(parents=True, exist_ok=True)
    with open(OUT / "export.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run()


def run():
    rotate_log()
    raw = "--raw" in sys.argv
    rebuild = "--rebuild" in sys.argv
    written = 0
    archived = load_manifest()["members"]
    for name, source in sorted(raw_store.source_files().items()):
        rel = Path(name)
        if raw:
            copy = OUT / "raw" / f"{rel}.gz"
            member = archived.get(rel.as_posix())
            fresh = member and member["mtime"] >= source.stat().st_mtime
            if not copy.exists() and fresh:
                pass  # 已封存在 .tar.xz 且之後沒有更新
            elif stale(source, copy):
                copy.parent.mkdir(parents=True, exist_ok=True)
                with source.open("rb") as src, gzip.open(copy, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                same_mtime(source, copy)
        sub = "-sub" if "subagents" in rel.parts else ""
        folder = OUT / "md" / rel.parts[0]
        old = next(folder.glob(f"*_{rel.stem}{sub}.md"), None)
        if old and not rebuild and not stale(source, old):
            continue
        first, title, parts = convert(source)
        if not parts:
            continue
        if codex.is_codex(name):
            title = codex_title(source)
        when = local_time(first)[:10] or "unknown"
        target = folder / f"{when}_{rel.stem}{sub}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        head = f"# {title or first_prompt(parts) or rel.stem}\n\nsession: {rel.stem}\n"
        tmp = target.with_suffix(".tmp")  # 完成才換上，瀏覽中的頁面不會讀到寫一半的檔案
        tmp.write_text(head + "\n".join(parts) + "\n", encoding="utf-8")
        same_mtime(source, tmp)
        tmp.replace(target)
        written += 1
    # 索引由已匯出的檔案重建，來源被清掉的舊對話仍會保留在清單中
    rows = []
    for page in (OUT / "md").rglob("*.md"):
        if page.stem.endswith("-sub"):
            continue
        with page.open(encoding="utf-8") as handle:
            title = handle.readline().lstrip("# ").strip()
        rel = page.relative_to(OUT).as_posix()
        rows.append(f"- {page.name[:10]} [{title}]({rel})")
    (OUT / "INDEX.md").write_text(
        "\n".join(sorted(rows, reverse=True)) + "\n", encoding="utf-8"
    )
    # 記下同步時間，網頁顯示「精簡檔/備份最後同步」用
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    raw_store.update_state(md=now, **({"raw": now} if raw else {}))
    index = notes_index.sync(rebuild=rebuild) if notes_index.supported() else "SQLite 太舊，略過"
    try:  # 文字庫是衍生資料，失敗不影響匯出；下次匯出會再補
        text = raw_store.sync_text()
    except (OSError, RuntimeError) as error:
        text = {"error": str(error)}
    print(f"{now} 更新 {written} 個檔案，共 {len(rows)} 段對話 -> {OUT}；索引 {index}；文字庫 {text}")


if __name__ == "__main__":
    main()
