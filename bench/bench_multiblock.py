#!/usr/bin/env python3
"""P1 評估：多區塊／多串流 .tar.xz 能否讓單一月份多核心解壓、直接跳到某段對話。

在 alpine 容器內執行（需要 xz 5.4 以上才有多執行緒解壓）：
    docker run --rm -v <archive 目錄>:/archive:ro -v <輸出目錄>:/out -v <本目錄>:/bench:ro alpine:3 \
        sh -c "apk add -q xz python3 && python3 /bench/bench_multiblock.py 2026-11"

比較三種格式（都是標準 .tar.xz，壓縮等級 6）：
  A 現行：單一串流單一區塊
  B 多區塊單一串流：xz -T4 --block-size=N，xz 5.4+ 可多執行緒解壓
  C 多串流（對話邊界）：在 tar 成員邊界把 tar 切成約 N MB 的段，每段各自壓成一個 xz 串流後串接；
    可自行平行解壓，也能依偏移只解開需要的那一段；但單一大對話無法切開
  D 多串流（換行處）：每約 N MB 在下一個換行處切段，大對話也會被切開；其餘同 C

「跳到某段對話」一律量「從檔案開頭到讀出該段對話的前 1MB」，對應原始內容頁的用法。
"""

import hashlib
import json
import lzma
import os
import resource
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MB = 1 << 20
ARCHIVE = Path(os.environ.get("ARCHIVE", "/archive"))
OUT = Path(os.environ.get("OUT", "/out"))
SIZES = [int(x) for x in os.environ.get("SIZES", "16,32,64").split(",")]
RUNS = int(os.environ.get("RUNS", "3"))


def timed(fn, runs=RUNS):
    """重複 runs 次取中位數（秒）。"""
    times = []
    for _ in range(runs):
        started = time.perf_counter()
        fn()
        times.append(time.perf_counter() - started)
    return sorted(times)[len(times) // 2]


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, **kw)


def child_rss_mb(cmd):
    """單獨執行一次外部指令，回傳它的最大 RSS（MB）。"""
    before = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    run(cmd, stdout=subprocess.DEVNULL)
    after = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return max(before, after) // 1024


def members_of(tar_path):
    """[(名稱, 標頭偏移, 資料偏移, 大小, sha256)]，依在 tar 內的順序。"""
    out = []
    with tarfile.open(tar_path) as tar:
        for info in tar:
            data = tar.extractfile(info).read() if info.isfile() else b""
            out.append((info.name, info.offset, info.offset_data, info.size, hashlib.sha256(data).hexdigest()))
    return out


def xz_decode(path, threads):
    run(["xz", "-dc", f"-T{threads}", str(path)], stdout=subprocess.DEVNULL)


def build_multistream(tar_path, members, target, dest, mode):
    """把 tar 切段，每段約 target MB，各自壓成一個 xz 串流後串接。回傳每段的位置表。

    mode="member"：只在成員邊界切；mode="line"：每約 target MB 在下一個換行後切。
    """
    data = tar_path.read_bytes()
    cuts, start = [0], 0
    if mode == "member":
        for _, header, _, _, _ in members[1:]:
            if header - start >= target * MB:
                cuts.append(header)
                start = header
    else:
        while (at := data.find(b"\n", start + target * MB)) >= 0 and at + 1 < len(data):
            cuts.append(at + 1)
            start = at + 1
    cuts.append(len(data))
    pieces = [data[a:b] for a, b in zip(cuts, cuts[1:])]
    with ThreadPoolExecutor(4) as pool:  # lzma 壓縮時會釋放 GIL
        packed = list(pool.map(lambda p: lzma.compress(p, preset=6), pieces))
    table, offset = [], 0
    with dest.open("wb") as handle:
        for (a, b), blob in zip(zip(cuts, cuts[1:]), packed):
            table.append({"raw_start": a, "raw_end": b, "offset": offset, "length": len(blob)})
            handle.write(blob)
            offset += len(blob)
    return table


def decode_multistream(path, table, threads):
    blob = path.read_bytes()
    with ThreadPoolExecutor(threads) as pool:
        list(pool.map(lambda t: len(lzma.decompress(blob[t["offset"] : t["offset"] + t["length"]])), table))


def read_member_multistream(path, table, member):
    """只解開成員所在的那一段（成員可能跨段時依序接上）。"""
    _, _, data_at, size, _ = member
    out = b""
    with path.open("rb") as handle:
        for t in table:
            if t["raw_end"] <= data_at or t["raw_start"] >= data_at + size:
                continue
            handle.seek(t["offset"])
            raw = lzma.decompress(handle.read(t["length"]))
            lo = max(data_at, t["raw_start"]) - t["raw_start"]
            hi = min(data_at + size, t["raw_end"]) - t["raw_start"]
            out += raw[lo:hi]
    return out


def read_head_multistream(path, table, member, n=MB):
    """只解開成員開頭所在的段，最多解到需要的長度就停。"""
    _, _, data_at, size, _ = member
    want, out = min(n, size), b""
    with path.open("rb") as handle:
        for t in table:
            if t["raw_end"] <= data_at + len(out):
                continue
            handle.seek(t["offset"])
            lo = data_at + len(out) - t["raw_start"]
            raw = lzma.LZMADecompressor().decompress(handle.read(t["length"]), max_length=lo + want - len(out))
            out += raw[lo:]
            if len(out) >= want:
                return out[:want]
    return out


def read_head_sequential(path, name, n=MB):
    with tarfile.open(path, "r:xz") as tar:
        for info in tar:
            if info.name == name:
                return tar.extractfile(info).read(n)
    raise KeyError(name)


def stream_memory(path):
    """xz 列出的解壓所需記憶體（單一解碼器）。"""
    text = run(["xz", "-lvv", str(path)], capture_output=True, text=True).stdout
    return next((line.split(":", 1)[1].strip() for line in text.splitlines() if "Memory needed" in line), "?")


def read_member_sequential(path, name):
    with tarfile.open(path, "r:xz") as tar:
        for info in tar:
            if info.name == name:
                return tar.extractfile(info).read()
    raise KeyError(name)


def verify(path, members):
    """用標準 tarfile 讀整個檔，逐一比對成員的 sha256。"""
    with tarfile.open(path, "r:xz") as tar:
        got = {i.name: hashlib.sha256(tar.extractfile(i).read()).hexdigest() for i in tar if i.isfile()}
    return got == {m[0]: m[4] for m in members}


def main(month):
    OUT.mkdir(parents=True, exist_ok=True)
    source = ARCHIVE / f"{month}.tar.xz"
    tar_path = OUT / f"{month}.tar"
    with tar_path.open("wb") as handle:
        run(["xz", "-dc", str(source)], stdout=handle)
    members = members_of(tar_path)
    raw_mb = tar_path.stat().st_size / MB
    last = members[-1]
    middle = members[len(members) // 2]
    biggest = max(members, key=lambda m: m[3])
    print(f"# 最大的對話 {biggest[3] / MB:.0f}MB")
    print(f"# {month}：tar {raw_mb:.1f}MB、{len(members)} 段對話；xz {run(['xz', '--version'], capture_output=True, text=True).stdout.split()[3]}")
    rows = []

    def record(fmt, path, decode, extra):
        size = path.stat().st_size / MB
        row = {"format": fmt, "size_mb": round(size, 2), "vs_a": None, **extra}
        for threads in (1, 2, 4):
            row[f"decode_t{threads}"] = round(timed(lambda: decode(threads)), 2)
        rows.append(row)
        return row

    record("A 單一串流（現行）", source, lambda t: xz_decode(source, t), {
        "compress_s": None,
        "seek_last_s": round(timed(lambda: read_head_sequential(source, last[0])), 2),
        "seek_middle_s": round(timed(lambda: read_head_sequential(source, middle[0])), 2),
        "seek_biggest_s": round(timed(lambda: read_head_sequential(source, biggest[0])), 2),
        "rss_t4_mb": child_rss_mb(["xz", "-dc", "-T4", str(source)]),
        "verified": True,
    })

    for size in SIZES:
        dest = OUT / f"{month}-B{size}.tar.xz"
        started = time.perf_counter()
        with dest.open("wb") as handle:
            run(["xz", "-6", "-T4", f"--block-size={size}MiB", "-c", str(tar_path)], stdout=handle)
        compress = time.perf_counter() - started
        record(f"B 多區塊 {size}MB", dest, lambda t, d=dest: xz_decode(d, t), {
            "compress_s": round(compress, 1),
            "seek_last_s": None,  # 需要自行解析區塊索引，見報告
            "seek_middle_s": None,
            "seek_biggest_s": None,
            "rss_t4_mb": child_rss_mb(["xz", "-dc", "-T4", str(dest)]),
            "verified": verify(dest, members),
        })

    for mode, label in (("member", "C 多串流・對話邊界"), ("line", "D 多串流・換行處")):
        for size in SIZES:
            dest = OUT / f"{month}-{label[0]}{size}.tar.xz"
            started = time.perf_counter()
            table = build_multistream(tar_path, members, size, dest, mode)
            compress = time.perf_counter() - started
            for m in (last, middle, biggest):
                assert read_member_multistream(dest, table, m) == read_member_sequential(source, m[0])
                assert read_head_multistream(dest, table, m) == read_head_sequential(source, m[0])
            biggest_seg = max(t["raw_end"] - t["raw_start"] for t in table) / MB
            record(f"{label} {size}MB（{len(table)} 段，最大 {biggest_seg:.0f}MB）", dest,
                   lambda t, d=dest, tb=table: decode_multistream(d, tb, t), {
                "compress_s": round(compress, 1),
                "seek_last_s": round(timed(lambda d=dest, tb=table: read_head_multistream(d, tb, last)), 2),
                "seek_middle_s": round(timed(lambda d=dest, tb=table: read_head_multistream(d, tb, middle)), 2),
                "seek_biggest_s": round(timed(lambda d=dest, tb=table: read_head_multistream(d, tb, biggest)), 2),
                "rss_t4_mb": None,
                "stream_memory": stream_memory(dest),
                "verified": verify(dest, members),
                "xz_t_ok": run(["xz", "-t", str(dest)]).returncode == 0,
            })

    base = rows[0]["size_mb"]
    for row in rows:
        row["vs_a"] = f"{(row['size_mb'] / base - 1) * 100:+.1f}%"
    tar_path.unlink()
    print(json.dumps(rows, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "2026-11")
