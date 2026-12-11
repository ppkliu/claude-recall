"""Windows 可開啟的備份格式＋SQLite FTS5 評估。用法: bench2.py <mode>"""

import gzip
import hashlib
import json
import resource
import sqlite3
import sys
import tarfile
import time
import zipfile
from collections import defaultdict
from pathlib import Path

SRC, MD, OUT = Path("/src"), Path("/md"), Path("/out")
MB = 1 << 20
start = {p.stem[11:].removesuffix("-sub"): p.name[:7] for p in MD.glob("*/*.md")}
raws = sorted(SRC.rglob("*.jsonl"))
groups = defaultdict(list)
for p in raws:
    groups[
        start.get(p.stem) or time.strftime("%Y-%m", time.localtime(p.stat().st_mtime))
    ].append(p)


def name_in_archive(p):
    return p.relative_to(SRC).as_posix()


def size_of(paths):
    return sum(x.stat().st_size for x in paths)


def archive(mode):
    out = OUT / mode
    out.mkdir(parents=True, exist_ok=True)
    made = []
    for month, files in sorted(groups.items()):
        if mode == "gz_file":
            for p in files:
                t = out / (p.stem + ".jsonl.gz")
                with p.open("rb") as s, gzip.open(t, "wb", 6) as d:
                    while chunk := s.read(MB):
                        d.write(chunk)
                made.append(t)
        elif mode.startswith("zip_"):
            method = {
                "zip_deflate": zipfile.ZIP_DEFLATED,
                "zip_lzma": zipfile.ZIP_LZMA,
                "zip_bzip2": zipfile.ZIP_BZIP2,
            }[mode]
            t = out / f"{month}.zip"
            with zipfile.ZipFile(
                t, "w", method, compresslevel=9 if mode != "zip_lzma" else None
            ) as z:
                for p in files:
                    with (
                        p.open("rb") as s,
                        z.open(name_in_archive(p), "w", force_zip64=True) as d,
                    ):
                        while chunk := s.read(MB):
                            d.write(chunk)
            made.append(t)
        elif mode.startswith("tar_xz"):
            preset = int(mode[-1])
            t = out / f"{month}.tar.xz"
            with tarfile.open(t, "w:xz", preset=preset) as tar:
                for p in files:
                    tar.add(p, name_in_archive(p))
            made.append(t)
    return made


def read_one(mode, made):
    """從中間月份取出最大的一段對話，量「只解開一段」的時間。"""
    month = sorted(groups)[-2]
    target = max(groups[month], key=lambda p: p.stat().st_size)

    def digest(stream):
        h = hashlib.sha256()
        while chunk := stream.read(MB):
            h.update(chunk)
        return h.hexdigest()

    with target.open("rb") as f:
        want = digest(f)
    t = time.perf_counter()
    if mode == "gz_file":
        got = digest(gzip.open(OUT / mode / (target.stem + ".jsonl.gz")))
    elif mode.startswith("zip_"):
        got = digest(
            zipfile.ZipFile(OUT / mode / f"{month}.zip").open(name_in_archive(target))
        )
    else:
        with tarfile.open(OUT / mode / f"{month}.tar.xz") as tar:
            got = digest(tar.extractfile(name_in_archive(target)))
    assert got == want, "content mismatch"
    return {
        "month": month,
        "file_mb": round(target.stat().st_size / MB, 1),
        "ms": round((time.perf_counter() - t) * 1000),
    }


def fts():
    """筆記拆成訊息存進 SQLite，比較三種表格的大小與查詢時間。"""
    rows = []
    for p in MD.glob("*/*.md"):
        for i, part in enumerate(p.read_text(encoding="utf-8").split("\n## ")):
            rows.append((p.name[:7], p.relative_to(MD).as_posix(), i, part))
    text_mb = sum(len(r[3].encode()) for r in rows) / MB
    res = {
        "rows": len(rows),
        "text_mb": round(text_mb, 1),
        "sqlite": sqlite3.sqlite_version,
    }
    for kind, ddl in (
        ("plain", "create table m(month, file, seq, body)"),
        (
            "fts_trigram",
            "create virtual table m using fts5(month unindexed, file unindexed, seq unindexed, body, tokenize='trigram')",
        ),
        (
            "fts_unicode61",
            "create virtual table m using fts5(month unindexed, file unindexed, seq unindexed, body)",
        ),
    ):
        db = OUT / f"{kind}.db"
        db.unlink(missing_ok=True)
        con = sqlite3.connect(db)
        t = time.perf_counter()
        con.execute(ddl)
        con.executemany("insert into m values (?,?,?,?)", rows)
        con.commit()
        con.execute("vacuum")
        build = time.perf_counter() - t
        res[kind] = {
            "db_mb": round(db.stat().st_size / MB, 1),
            "build_s": round(build, 1),
        }
        for label, q in (
            ("en_ragflow", "ragflow"),
            ("cjk3_知識庫", "知識庫"),
            ("cjk2_壓縮", "壓縮"),
            ("none", "zzzqqq"),
        ):
            sqls = [("like", "select count(*) from m where body like ?", f"%{q}%")]
            if kind != "plain" and (kind == "fts_unicode61" or len(q) >= 3):
                sqls.append(
                    ("match", "select count(*) from m where m match ?", f'"{q}"')
                )
            for how, sql, arg in sqls:
                t = time.perf_counter()
                for _ in range(5):
                    n = con.execute(sql, (arg,)).fetchone()[0]
                res[kind][f"{label}_{how}"] = [
                    n,
                    round((time.perf_counter() - t) / 5 * 1000, 1),
                ]
        con.close()
    return res


mode = sys.argv[1]
t = time.perf_counter()
if mode == "fts":
    result = fts()
else:
    made = archive(mode)
    result = {
        "mb": round(size_of(made) / MB, 1),
        "files": len(made),
        "sec": round(time.perf_counter() - t, 1),
    }
    result["read_one"] = read_one(mode, made)
result["peak_rss_mb"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
print(json.dumps({mode: result}, ensure_ascii=False), flush=True)
