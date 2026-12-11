"""二字詞倒排索引原型：中文取相鄰兩字，英數取整個詞；查詢取交集後再用子字串確認。"""

import array
import math
import pickle
import re
import resource
import time
import tracemalloc
from collections import defaultdict
from pathlib import Path

MD = Path.home() / "claude-recall-data/md"
TOKEN = re.compile(r"[a-z0-9]+|[㐀-鿿豈-﫿]+")


def grams(text):
    out = set()
    for tok in TOKEN.findall(text.lower()):
        if tok[0].isascii():
            out.update(
                [tok] if len(tok) < 3 else (tok[i : i + 3] for i in range(len(tok) - 2))
            )
        elif len(tok) == 1:
            out.add(tok)
        else:
            out.update(tok[i : i + 2] for i in range(len(tok) - 1))
    return out


tracemalloc.start()
t = time.perf_counter()
docs = [
    part
    for p in sorted(MD.glob("*/*.md"))
    for part in p.read_text(encoding="utf-8").split("\n## ")
]
lower = [d.lower() for d in docs]
index = defaultdict(lambda: array.array("I"))
for i, d in enumerate(lower):
    for g in grams(d):
        index[g].append(i)
build = time.perf_counter() - t
mem = tracemalloc.get_traced_memory()[0] / 2**20
blob = pickle.dumps(dict(index), protocol=5)
print(
    f"docs {len(docs)}, terms {len(index)}, build {build:.1f}s, index file {len(blob) / 2**20:.1f}MB, python memory (index+text) {mem:.0f}MB"
)
N = len(docs)
avgdl = sum(map(len, lower)) / N


def search(q, bm25=False):
    q = q.lower()
    gs = grams(q)
    # 英文詞是前綴/子字串時倒排表找不到，退回只用中文部分或全掃
    lists = [index.get(g) for g in gs]
    if not gs or any(p is None for p in lists):
        cand = range(N)
    else:
        lists.sort(key=len)
        cand = set(lists[0])
        for plist in lists[1:]:
            cand &= set(plist)
    hits = [i for i in cand if q in lower[i]]
    if bm25:
        idf = math.log(1 + (N - len(hits) + 0.5) / (len(hits) + 0.5))
        hits.sort(
            key=lambda i: -idf
            * (tf := lower[i].count(q))
            * 2.2
            / (tf + 1.2 * (0.25 + 0.75 * len(lower[i]) / avgdl))
        )
    return hits


truth = {q: sum(q in d for d in lower) for q in ("ragflow", "知識庫", "壓縮", "rag")}
for q in truth:
    t = time.perf_counter()
    for _ in range(20):
        h = search(q)
    t1 = (time.perf_counter() - t) / 20 * 1000
    t = time.perf_counter()
    search(q, bm25=True)
    t2 = (time.perf_counter() - t) * 1000
    print(
        f"{q}: {len(h)}/{truth[q]} {'OK' if len(h) == truth[q] else 'MISMATCH'} {t1:.1f}ms, +BM25 rank {t2:.1f}ms"
    )
print(f"peak rss {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024}MB")
