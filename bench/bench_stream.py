"""串流壓縮記憶體測試：python:3.14-alpine，--memory 128m，來源唯讀掛載於 /src。"""

import resource
import shutil
import time
from compression import zstd
from pathlib import Path

big = max(Path("/src").rglob("*.jsonl"), key=lambda p: p.stat().st_size)
for lv in (9,):
    t = time.perf_counter()
    with big.open("rb") as s, zstd.open(f"/tmp/o{lv}.zst", "wb", level=lv) as d:
        shutil.copyfileobj(s, d, 1 << 20)
    print(
        f"level {lv}: {Path(f'/tmp/o{lv}.zst').stat().st_size / 2**20:.1f}MB {time.perf_counter() - t:.1f}s"
    )
t = time.perf_counter()
n = 0
with zstd.open("/tmp/o9.zst", "rb") as f:
    for line in f:
        n += b"ragflow" in line.lower()
print(
    f"stream-search {big.stat().st_size / 2**20:.0f}MB: {time.perf_counter() - t:.2f}s hits={n}"
)
print("peak rss MB", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)
