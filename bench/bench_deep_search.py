"""指定月份深度搜尋：串流解壓、逐行比對，記錄命中的對話與片段。"""

import gzip
import resource
import sys
import tarfile
import time
from pathlib import Path

md = Path.home() / "claude-recall-data/md"
raw = Path.home() / "claude-recall-data/raw"
month, q = sys.argv[1], sys.argv[2].encode()
sids = {p.stem[11:].removesuffix("-sub") for p in md.glob(f"*/{month}-*.md")}
files = [p for p in raw.rglob("*.jsonl.gz") if p.name[:-9] in sids]


def scan(stream, name, hits):
    n = 0
    for line in stream:
        i = line.lower().find(q)
        if i >= 0:
            n += 1
            if len(hits) < 5:
                hits.append(
                    (
                        name[:12],
                        line[max(0, i - 40) : i + 60].decode("utf-8", "replace"),
                    )
                )
    return n


t = time.perf_counter()
hits = []
total = 0
for p in files:
    with gzip.open(p) as f:
        total += scan(f, p.name, hits)
gz_t = time.perf_counter() - t
tx = Path(sys.argv[3]) if len(sys.argv) > 3 else None
if tx:
    t = time.perf_counter()
    thits = []
    ttotal = 0
    with tarfile.open(tx, "r:xz") as tar:
        for m in tar:
            if m.isfile():
                ttotal += scan(tar.extractfile(m), m.name.split("/")[-1], thits)
    xz_t = time.perf_counter() - t
print(
    f"month {month}: {len(files)} gz files, {sum(p.stat().st_size for p in files) / 2**20:.0f}MB gz"
)
print(f"python gzip stream: {total} matching lines {gz_t:.1f}s")
if tx:
    print(f"python tar.xz stream: {ttotal} matching lines {xz_t:.1f}s")
print(f"peak rss {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024}MB")
for h in hits[:3]:
    print("  sample:", h[0], "|", h[1].replace("\n", " ")[:100])
