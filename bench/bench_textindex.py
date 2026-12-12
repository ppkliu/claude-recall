#!/usr/bin/env python3
"""評估「搜尋專用的文字庫」：過濾後文字 + 小區塊 zstd + 區塊 trigram 索引。

想法：備份（.tar.xz，Windows 可開）只負責保存；搜尋改讀另一份可隨時重建的文字庫。
文字庫只存深度搜尋真正比對的內容（排除系統附件、注入的說明、重複內容），
切成小區塊各自壓縮，並記下每個區塊含有哪些 trigram（3 個位元組）。
查詢時先用 trigram 找出「可能命中」的區塊，只解開那些區塊。

在 alpine 容器內執行（Python 3.14 起標準函式庫有 compression.zstd）：
    docker run --rm -v <archive 目錄>:/archive:ro -v <repo>:/repo:ro alpine:3 \
        sh -c "apk add -q python3 && python3 /repo/bench/bench_textindex.py 2026-11"
"""

import hashlib
import json
import lzma
import os
import sys
import tarfile
import time
from compression import zstd

sys.path.insert(0, os.environ.get("REPO", "/repo"))
import raw_store  # noqa: E402

ARCHIVE = os.environ.get("ARCHIVE", "/archive")
QUERIES = ["ragflow", "cognee", "記憶體", '"error"', "kb_outbox", "xz", "segfault", "壓縮檔"]
BLOCKS_KB = [int(x) for x in os.environ.get("BLOCKS_KB", "64,256,1024").split(",") if x]
MB = 1 << 20


def records(month):
    """與深度搜尋相同的過濾與去重，產生一行一筆的文字記錄。"""
    seen, out, raw_bytes, started = set(), [], 0, time.perf_counter()
    with tarfile.open(f"{ARCHIVE}/{month}.tar.xz", "r:xz") as tar:
        for info in tar:
            stream = tar.extractfile(info)
            for number, raw in enumerate(stream, 1):
                raw_bytes += len(raw)
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                for kind, text in raw_store.texts_of(record):
                    key = hashlib.sha1(text[:4000].encode("utf-8", "replace")).digest()
                    if key in seen and not os.environ.get("NO_DEDUPE"):
                        continue
                    seen.add(key)
                    head = json.dumps([info.name, number, record.get("timestamp", ""), kind], ensure_ascii=False)
                    out.append(f"{head}\t{json.dumps(text, ensure_ascii=False)}\n".encode())
    return out, raw_bytes, time.perf_counter() - started


def blocks_of(lines, size):
    blocks, cur = [], []
    total = 0
    for line in lines:
        cur.append(line)
        total += len(line)
        if total >= size:
            blocks.append(b"".join(cur))
            cur, total = [], 0
    if cur:
        blocks.append(b"".join(cur))
    return blocks


def trigrams(data):
    return {data[i : i + 3] for i in range(len(data) - 2)}


def main(month):
    lines, raw_bytes, parse_s = records(month)
    text = b"".join(lines)
    print(f"# {month}：原始 {raw_bytes / MB:.1f}MB → 過濾去重後文字 {len(text) / MB:.1f}MB（{len(lines)} 筆，解析 {parse_s:.1f}s）")
    # 壓縮格式比較（整份）
    for name, pack, unpack in (
        ("xz -6", lambda d: lzma.compress(d, preset=6), lzma.decompress),
        ("zstd -3", lambda d: zstd.compress(d, level=3), zstd.decompress),
        ("zstd -19", lambda d: zstd.compress(d, level=19), zstd.decompress),
    ):
        started = time.perf_counter()
        packed = pack(text)
        pack_s = time.perf_counter() - started
        started = time.perf_counter()
        unpack(packed)
        print(f"  整份 {name:8}：{len(packed) / MB:6.2f}MB，壓縮 {pack_s:5.1f}s，解壓 {time.perf_counter() - started:.3f}s")

    low_text = text.lower()
    needles = {q: raw_store.raw_form(q.lower()) for q in QUERIES}
    truth = {q: low_text.count(n) for q, n in needles.items()}
    for kb in BLOCKS_KB:
        blocks = blocks_of(lines, kb * 1024)
        packed = [zstd.compress(b, level=19) for b in blocks]
        started = time.perf_counter()
        for p in packed:
            zstd.decompress(p)
        unpack_all = time.perf_counter() - started
        pairs, union, cand, real = 0, set(), {q: 0 for q in QUERIES}, {q: 0 for q in QUERIES}
        started = time.perf_counter()
        for block in blocks:
            low = block.lower()
            grams = trigrams(low)
            pairs += len(grams)
            union |= grams
            for q, n in needles.items():
                if all(g in grams for g in trigrams(n)) if len(n) >= 3 else True:
                    cand[q] += 1
                if n in low:
                    real[q] += 1
        index_s = time.perf_counter() - started
        n = len(blocks)
        bitmap = len(union) * ((n + 7) // 8)  # 每個 trigram 一個「區塊位元圖」
        postings = pairs * (1 if n <= 256 else 2)  # 每筆（trigram, 區塊）以差值編碼約 1–2 位元組
        print(
            f"\n## 區塊 {kb}KB：{n} 塊，zstd -19 共 {sum(map(len, packed)) / MB:.2f}MB，全部解壓 {unpack_all:.3f}s（單執行緒）"
            f"\n  trigram：不同的 {len(union):,} 個，（trigram, 區塊）對 {pairs:,} 筆，建索引 {index_s:.1f}s"
            f"\n  索引大小估計：位元圖 {bitmap / MB:.1f}MB、差值編碼的 posting 約 {postings / MB:.1f}MB（另加 trigram 鍵）"
        )
        for q in QUERIES:
            print(f"  {q!r:12} 實際命中 {truth[q]:>6} 次，在 {real[q]:>4} 塊；索引篩出 {cand[q]:>4}/{n} 塊（要解壓 {cand[q] / n:5.1%}）")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "2026-11")
