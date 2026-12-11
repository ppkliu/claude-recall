"""平行深度搜尋評估：逐月依序、執行緒、行程三種做法的總時間、第一個結果時間、記憶體。

在容器內執行（只讀封存檔：CHAT_SRC 指向不存在的目錄）：
    python3 bench_parallel.py <查詢字串> <模式> [平行數]
模式：seq | thread | process | indexed（先用筆記索引找候選對話，優先掃描）
"""

import resource
import sys
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed

sys.path.insert(0, "/app")
import raw_store  # noqa: E402

MONTHS = [
    "2026-12",
    "2026-11",
    "2026-10",
    "2026-09",
    "2026-08",
    "2026-07",
]  # 先搜尋最近


def one(month, query):
    started = time.perf_counter()
    result = raw_store.deep_search(month, query, limit=50)
    return month, result["unique"], time.perf_counter() - started


def main():
    query, mode = sys.argv[1], sys.argv[2]
    workers = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    started = time.perf_counter()
    first, rows = None, []
    if mode == "seq":
        for month in MONTHS:
            rows.append(one(month, query))
            first = first or time.perf_counter() - started
    else:
        pool = ThreadPoolExecutor if mode == "thread" else ProcessPoolExecutor
        with pool(max_workers=workers) as ex:
            futures = [ex.submit(one, m, query) for m in MONTHS]
            for done in as_completed(futures):
                rows.append(done.result())
                first = first or time.perf_counter() - started
    total = time.perf_counter() - started
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    child = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024
    order = " ".join(f"{m[5:]}:{n}({t:.1f}s)" for m, n, t in rows)
    print(
        f"{mode:8} x{workers}: total {total:5.2f}s first {first:4.2f}s rss {rss}MB child-max {child}MB | {order}"
    )


if __name__ == "__main__":
    main()
