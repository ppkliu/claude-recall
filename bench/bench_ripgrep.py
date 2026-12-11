"""ripgrep 搜尋封存檔：依序、單次呼叫（rg 內建平行）、6 個行程平行。

需要 ripgrep 與 xz：docker run --rm -v ~/claude-recall-data:/archive:ro python:3.12-alpine sh -c "apk add ripgrep xz; python3 bench_ripgrep.py"
"""

import glob
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

arch = sorted(glob.glob("/archive/raw/archive/*.tar.xz"), reverse=True)
hot = sorted(glob.glob("/archive/raw/*/*.jsonl.gz")) + sorted(
    glob.glob("/archive/raw/*/*/subagents/*.jsonl.gz")
)


def rg(paths):
    t = time.perf_counter()
    out = subprocess.run(
        ["rg", "-z", "-i", "-F", "-c", "ragflow", *paths],
        capture_output=True,
        text=True,
    ).stdout
    return sum(
        int(line.rsplit(":", 1)[-1]) for line in out.split() if line
    ), time.perf_counter() - t


n, t = rg(hot)
print(f"rg -z hot .gz ({len(hot)} files, Dec): {n} lines {t:.2f}s (rg 內建多執行緒)")
t0 = time.perf_counter()
res = [rg([a]) for a in arch]
print(
    f"rg -z archives sequential: {sum(r[0] for r in res)} lines {time.perf_counter() - t0:.2f}s | "
    + " ".join(f"{a[-14:-7]}:{r[1]:.1f}s" for a, r in zip(arch, res))
)
t0 = time.perf_counter()
res = rg(arch)
print(
    f"rg -z archives one call (rg parallel): {res[0]} lines {time.perf_counter() - t0:.2f}s"
)
with ThreadPoolExecutor(6) as ex:
    t0 = time.perf_counter()
    res = list(ex.map(lambda a: rg([a]), arch))
    print(
        f"rg -z archives 6 parallel procs: {sum(r[0] for r in res)} lines {time.perf_counter() - t0:.2f}s"
    )
