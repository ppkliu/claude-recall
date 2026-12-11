"""FTS5 trigram 各種設定的大小、速度與結果正確性。筆記唯讀掛載於 /md，輸出到 /out。"""

import sqlite3
import time
from pathlib import Path

MD = Path("/md")
MB = 1 << 20
rows = [
    (p.name[:7], p.relative_to(MD).as_posix(), part)
    for p in MD.glob("*/*.md")
    for part in p.read_text(encoding="utf-8").split("\n## ")
]
truth = {
    q: sum(q.lower() in r[2].lower() for r in rows)
    for q in ("ragflow", "知識庫", "壓縮")
}
print("truth", truth)
for name, opts in (
    ("trigram", ""),
    ("trigram_detail_column", ", detail=column"),
    ("trigram_detail_none", ", detail=none"),
    ("trigram_contentless", ", content=''"),
    ("trigram_contentless_none", ", content='', detail=none"),
):
    db = Path(f"/out/{name}.db")
    db.unlink(missing_ok=True)
    con = sqlite3.connect(db)
    con.execute(
        f"create virtual table m using fts5(month unindexed, file unindexed, body, tokenize='trigram'{opts})"
    )
    con.executemany("insert into m values (?,?,?)", rows)
    con.commit()
    con.execute("vacuum")
    res = []
    for q in truth:
        for how, sql, arg in (
            ("match", "select count(*) from m where m match ?", f'"{q}"'),
            ("like", "select count(*) from m where body like ?", f"%{q}%"),
        ):
            if how == "match" and len(q) < 3:
                continue
            try:
                t = time.perf_counter()
                n = con.execute(sql, (arg,)).fetchone()[0]
                res.append(
                    f"{q}/{how}={n}{'' if n == truth[q] else '(錯)'} {1000 * (time.perf_counter() - t):.1f}ms"
                )
            except sqlite3.Error:
                res.append(f"{q}/{how}=不支援")
    print(f"{name:26} {db.stat().st_size / MB:5.1f}MB  " + " | ".join(res))
