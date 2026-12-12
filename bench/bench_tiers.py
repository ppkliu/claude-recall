#!/usr/bin/env python3
"""分析對話紀錄裡各種內容的份量與搜尋價值，決定文字庫的分層與搜尋順序。

把每筆過濾後的文字分成：
  提問      使用者的提問與中途插話
  最終回答  每一輪（兩次提問之間）AI 最後一段文字
  中間說明  每一輪其他的 AI 文字
  壓縮摘要  上下文壓縮時產生的摘要
  思考      AI 的思考
  工具呼叫  工具名稱與參數
  工具輸出  工具回傳的內容
  子代理    子代理對話裡的所有文字

量測每種內容的大小、zstd 後大小，以及一組查詢在各種內容裡找到的命中與「對話」數。
「對話召回率」：只搜某幾層時，找得到的相關對話占「搜全部時找得到的對話」的比例。

    docker run --rm -v <archive 目錄>:/archive:ro -v <repo>:/repo:ro python:3.14-slim \
        python3 /repo/bench/bench_tiers.py
"""

import json
import os
import sys
import tarfile
import time
from collections import defaultdict
from compression import zstd
from pathlib import Path

sys.path.insert(0, os.environ.get("REPO", "/repo"))
from raw_store import NOISE, blocks_of  # noqa: E402

ARCHIVE = Path(os.environ.get("ARCHIVE", "/archive"))
KINDS = ["提問", "最終回答", "中間說明", "壓縮摘要", "思考", "工具呼叫", "工具輸出", "子代理"]
QUERIES = os.environ.get(
    "QUERIES",
    "ragflow,cognee,docmost,neo4j,embedding,記憶體,壓縮,部署,timeout,error,kb_outbox,oom,pgvector,截斷,權限",
).split(",")
MB = 1 << 20


def clean(text):
    return NOISE.sub("", text).strip()


def classify(stream, sub):
    """一段對話 -> [(種類, 文字)]。最終回答要等到下一次提問或對話結束才能確定。"""
    out, turn = [], []  # turn：本輪 AI 文字在 out 裡的位置

    def close_turn():
        if turn:
            out[turn[-1]] = ("最終回答", out[turn[-1]][1])
        turn.clear()

    for raw in stream:
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        kind = record.get("type")
        extra = record.get("attachment") or {}
        if extra.get("type") == "queued_command" and (extra.get("origin") or {}).get("kind") == "human":
            close_turn()
            out += [("提問", clean(b.get("text", ""))) for b in blocks_of(extra.get("prompt"))]
            continue
        if kind not in ("user", "assistant") or record.get("isMeta"):
            continue
        for block in blocks_of((record.get("message") or {}).get("content")):
            btype = block.get("type")
            if btype == "text":
                text = clean(block.get("text", ""))
                if not text:
                    continue
                if kind == "user" and record.get("isCompactSummary"):
                    out.append(("壓縮摘要", text))
                elif kind == "user":
                    close_turn()
                    out.append(("提問", text))
                else:
                    turn.append(len(out))
                    out.append(("中間說明", text))
            elif btype == "tool_use":
                out.append(("工具呼叫", json.dumps(block.get("input") or {}, ensure_ascii=False)))
            elif btype == "tool_result":
                body = block.get("content")
                text = body if isinstance(body, str) else "\n".join(b.get("text", "") for b in blocks_of(body))
                out.append(("工具輸出", clean(text)))
            elif btype == "thinking" and block.get("thinking"):
                out.append(("思考", block["thinking"].strip()))
    close_turn()
    if sub:
        out = [("子代理", text) for _, text in out]
    return [(k, t) for k, t in out if t]


def main():
    texts = defaultdict(list)  # 種類 -> [(rel, 文字)]
    started = time.perf_counter()
    for archive in sorted(ARCHIVE.glob("*.tar.xz")):
        with tarfile.open(archive, "r:xz") as tar:
            for info in tar:
                for kind, text in classify(tar.extractfile(info), "/subagents/" in info.name):
                    texts[kind].append((info.name.split("/subagents/")[0].removesuffix(".jsonl"), text))  # 子代理歸到主對話
    print(f"# 封存檔 {len(list(ARCHIVE.glob('*.tar.xz')))} 個月，解析 {time.perf_counter() - started:.1f}s")

    total = sum(len(t.encode()) for items in texts.values() for _, t in items)
    print("\n| 種類 | 筆數 | 文字 | 占比 | zstd -19 | 全部解壓 |\n|---|---|---|---|---|---|")
    blobs = {}
    for kind in KINDS:
        data = "\n".join(t for _, t in texts[kind]).encode()
        blobs[kind] = data.lower()
        packed = zstd.compress(data, level=19)
        t0 = time.perf_counter()
        zstd.decompress(packed)
        print(
            f"| {kind} | {len(texts[kind]):,} | {len(data) / MB:.2f}MB | {len(data) / total:.1%} "
            f"| {len(packed) / MB:.2f}MB | {(time.perf_counter() - t0) * 1000:.0f}ms |"
        )

    # 各種類的命中：命中筆數、命中的對話
    found = {q: {k: set() for k in KINDS} for q in QUERIES}
    hits = {q: {k: 0 for k in KINDS} for q in QUERIES}
    for kind in KINDS:
        for session, text in texts[kind]:
            low = text.lower()
            for q in QUERIES:
                if q in low:
                    hits[q][kind] += 1
                    found[q][kind].add(session)

    print("\n| 查詢 | " + " | ".join(KINDS) + " | 相關對話 |\n" + "|---" * (len(KINDS) + 2) + "|")
    for q in QUERIES:
        every = set().union(*found[q].values())
        cells = [f"{hits[q][k]}／{len(found[q][k])}" for k in KINDS]
        print(f"| {q} | " + " | ".join(cells) + f" | {len(every)} |")
    print("\n（格內為「命中筆數／命中的對話數」）")
    print("\n| 種類 | 每 MB 找到的對話數（各查詢平均） | 命中的對話中，只在這種內容出現的比例 |\n|---|---|---|")
    for kind in KINDS:
        mb = max(len(blobs[kind]) / MB, 1e-9)
        density = sum(len(found[q][kind]) for q in QUERIES) / len(QUERIES) / mb
        only, total_found = 0, 0
        for q in QUERIES:
            others = set().union(*(found[q][k] for k in KINDS if k != kind))
            only += len(found[q][kind] - others)
            total_found += len(found[q][kind])
        print(f"| {kind} | {density:.1f} | {only / max(total_found, 1):.0%} |")

    # 依序加入各層時的對話召回率
    orders = [["提問", "最終回答"], ["中間說明", "壓縮摘要"], ["思考", "工具呼叫"], ["工具輸出", "子代理"]]
    print("\n| 搜到第幾層 | 包含 | 文字量 | 平均對話召回率 | 最低 |\n|---|---|---|---|---|")
    used, size = [], 0
    for level, group in enumerate(orders, 1):
        used += group
        size += sum(len(blobs[k]) for k in group)
        rates = []
        for q in QUERIES:
            every = set().union(*found[q].values())
            if every:
                got = set().union(*(found[q][k] for k in used))
                rates.append(len(got) / len(every))
        print(
            f"| {level} | {'、'.join(used)} | {size / MB:.1f}MB（{size / total:.0%}） "
            f"| {sum(rates) / len(rates):.0%} | {min(rates):.0%} |"
        )


if __name__ == "__main__":
    main()
