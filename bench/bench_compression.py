"""分段壓縮評估：在 python:3.14-alpine 內執行，來源唯讀掛載。"""

import gzip
import json
import resource
import time
from collections import defaultdict
from compression import zstd
from pathlib import Path

SRC, MD = Path("/src"), Path("/md")
MB = 1 << 20
out = {}


def month_of(path):
    return time.strftime("%Y-%m", time.localtime(path.stat().st_mtime))


# session -> 月份：以精簡檔檔名日期（對話開始日）為準
start = {}
for p in MD.glob("*/*.md"):
    sid = p.stem[11:].removesuffix("-sub")
    start[sid] = p.name[:7]
raws = sorted(SRC.rglob("*.jsonl"))
groups = defaultdict(list)
for p in raws:
    groups[start.get(p.stem) or month_of(p)].append(p)
total = sum(p.stat().st_size for p in raws)
out["raw_files"], out["raw_mb"] = len(raws), round(total / MB, 1)
out["months"] = {
    m: [len(v), round(sum(p.stat().st_size for p in v) / MB, 1)]
    for m, v in sorted(groups.items())
}
sizes = sorted(p.stat().st_size for p in raws)
out["file_size_kb"] = {
    "median": sizes[len(sizes) // 2] // 1024,
    "p90": sizes[int(len(sizes) * 0.9)] // 1024,
    "max": sizes[-1] // 1024,
    "under_64kb": sum(s < 65536 for s in sizes),
}


def run(name, fn):
    t = time.perf_counter()
    size = 0
    for p in raws:
        size += len(fn(p, p.read_bytes()))
    out[name] = {"mb": round(size / MB, 1), "sec": round(time.perf_counter() - t, 1)}
    print(name, out[name], flush=True)


run("gzip6", lambda p, b: gzip.compress(b, 6))
for lv in (3, 9, 15, 19):
    run(f"zstd{lv}", lambda p, b, lv=lv: zstd.compress(b, lv))

# 月字典：每月取樣（每行一個樣本，最多 8MB）訓練 112KB 字典
dicts, t = {}, time.perf_counter()
for m, files in groups.items():
    samples, budget = [], 8 * MB
    for p in files:
        for line in p.read_bytes().splitlines()[:400]:
            if budget <= 0:
                break
            samples.append(line[:16384])
            budget -= len(samples[-1])
    dicts[m] = zstd.train_dict(samples, 112 * 1024)
out["dict_train_sec"] = round(time.perf_counter() - t, 1)
month = {p: m for m, v in groups.items() for p in v}
run("zstd19_dict", lambda p, b: zstd.compress(b, 19, zstd_dict=dicts[month[p]]))
# 字典對小檔的效果
small = [p for p in raws if p.stat().st_size < 65536]
a = sum(len(zstd.compress(p.read_bytes(), 19)) for p in small)
b = sum(
    len(zstd.compress(p.read_bytes(), 19, zstd_dict=dicts[month[p]])) for p in small
)
out["small_files"] = {
    "n": len(small),
    "kb_raw": sum(p.stat().st_size for p in small) // 1024,
    "kb_zstd19": a // 1024,
    "kb_zstd19_dict": b // 1024,
}

# 單檔解壓時間（最大檔）
big = max(raws, key=lambda p: p.stat().st_size)
data = big.read_bytes()
for name, blob, dec in (
    ("gzip", gzip.compress(data, 6), gzip.decompress),
    ("zstd19", zstd.compress(data, 19), zstd.decompress),
):
    t = time.perf_counter()
    [dec(blob) for _ in range(5)]
    out[f"decompress_largest_{name}_ms"] = round((time.perf_counter() - t) / 5 * 1000)
out["largest_mb"] = round(len(data) / MB, 1)

# 每日增量：最近 24 小時有變動的原始檔
recent = [p for p in raws if time.time() - p.stat().st_mtime < 86400]
rb = [p.read_bytes() for p in recent]
inc = {}
for name, fn in (
    ("gzip6", lambda b: gzip.compress(b, 6)),
    ("zstd9", lambda b: zstd.compress(b, 9)),
    ("zstd19", lambda b: zstd.compress(b, 19)),
):
    t = time.perf_counter()
    [fn(b) for b in rb]
    inc[name] = round(time.perf_counter() - t, 1)
out["daily_increment"] = {
    "files": len(recent),
    "mb": round(sum(map(len, rb)) / MB, 1),
    "sec": inc,
}

# 筆記：依月份合併成一個 zst，比較「解開月份再搜尋」與「直接掃描純文字」
mdg = defaultdict(list)
for p in MD.glob("*/*.md"):
    mdg[p.name[:7]].append(p)
bundles, plain = {}, {}
for m, files in mdg.items():
    text = "\n".join(p.read_text(encoding="utf-8") for p in files).encode()
    plain[m] = text
    bundles[m] = zstd.compress(text, 19)
out["md_months"] = {
    m: [round(len(plain[m]) / MB, 2), round(len(bundles[m]) / MB, 2)]
    for m in sorted(plain)
}
out["md_total_mb"] = [
    round(sum(map(len, plain.values())) / MB, 1),
    round(sum(map(len, bundles.values())) / MB, 1),
]


def scan(text, q):
    return sum(q in line.lower() for line in text.lower().splitlines())


def timed(fn, n=5):
    t = time.perf_counter()
    [fn() for _ in range(n)]
    return round((time.perf_counter() - t) / n * 1000, 1)


q = "ragflow"
files = list(MD.glob("*/*.md"))
latest = max(bundles)
out["search_ms"] = {
    "plain_all_files": timed(
        lambda: [scan(p.read_text(encoding="utf-8"), q) for p in files]
    ),
    "zst_all_months": timed(
        lambda: [scan(zstd.decompress(b).decode(), q) for b in bundles.values()]
    ),
    "zst_one_month": timed(lambda: scan(zstd.decompress(bundles[latest]).decode(), q)),
    "decompress_all_months_only": timed(
        lambda: [zstd.decompress(b) for b in bundles.values()]
    ),
}
out["peak_rss_mb"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)
print(json.dumps(out, ensure_ascii=False, indent=1))
