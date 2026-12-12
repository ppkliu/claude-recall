#!/usr/bin/env python3
"""原始備份：本月逐檔 .gz（熱）、舊月份每月一個 .tar.xz（冷）。

- 讀取：優先用仍在的原始 jsonl，其次 .gz，最後從 .tar.xz 串流取出，不整檔載入記憶體
- 打包：上個月以前的 .gz 合併成 raw/archive/<YYYY-MM>.tar.xz，逐檔比對 SHA-256 後才把 .gz 移到 bak/
- 深度搜尋：串流掃描原始紀錄，以 4MB 區塊在 C 層比對（bytes.find），只把命中的行交給 Python 解析，
  排除系統附件與注入的說明文字；多個月份平行、由近到遠，哪個月先完成先回傳。
  有 Rust 核心（bin/recall-core）時交給它（執行緒平行、無 GIL），否則用 2–3 個 Python 行程

用法: raw_store.py pack [YYYY-MM ...]   (不指定月份時，打包本月以前所有尚未封存的月份)
"""

import gzip
import hashlib
import json
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

SRC = Path(os.environ.get("CHAT_SRC", Path.home() / ".claude" / "projects"))
DATA = Path(os.environ.get("CHAT_OUT", Path.home() / "claude-recall-data"))
RAW = DATA / "raw"
ARCHIVE = RAW / "archive"
MANIFEST = ARCHIVE / "manifest.json"
BAK = DATA / "bak" / "raw"
MB = 1 << 20
XZ_PRESET = 6
NOISE = re.compile(
    r"<(system-reminder|ide_opened_file|ide_selection|task-notification)\b[^>]*>.*?</\1>",
    re.S,
)
TEXT_LIMIT = 6000
CHUNK = 4 * MB
DEEP_WORKERS = int(os.environ.get("DEEP_WORKERS", "3"))


# ---------- 位置與月份 ----------


def load_manifest():
    try:
        return json.loads(MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"members": {}}


def save_manifest(manifest):
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    tmp = MANIFEST.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(MANIFEST)


def stem_of(rel):
    name = Path(rel).name
    for suffix in (".gz", ".jsonl"):
        name = name.removesuffix(suffix)
    return name


def session_months():
    """(專案, 檔名主幹) -> 對話開始月份，取自精簡筆記的檔名日期。"""
    months = {}
    for page in (DATA / "md").glob("*/*.md"):
        stem = page.stem[11:].removesuffix("-sub")
        months[(page.parent.name, stem)] = page.name[:7]
    return months


def month_of(rel, months, fallback):
    key = (Path(rel).parts[0], stem_of(rel))
    if key in months:
        return months[key]
    return time.strftime("%Y-%m", time.localtime(fallback.stat().st_mtime))


def hot_files():
    """本月（尚未封存）的 .gz：raw/ 底下、archive/ 以外。"""
    for path in sorted(RAW.rglob("*.jsonl.gz")):
        if ARCHIVE not in path.parents:
            yield path.relative_to(RAW).as_posix().removesuffix(".gz"), path


def all_sessions():
    """所有已知的原始紀錄 rel 路徑（原始檔、.gz、封存）。"""
    rels = {p.relative_to(SRC).as_posix() for p in SRC.rglob("*.jsonl")} if SRC.exists() else set()
    rels.update(rel for rel, _ in hot_files())
    rels.update(load_manifest()["members"])
    return sorted(rels)


def locate(rel, manifest=None):
    """回傳 (種類, 主機上的位置說明)。種類：source / hot / archive / None。"""
    if (SRC / rel).exists():
        return "source", SRC / rel
    if (RAW / f"{rel}.gz").exists():
        return "hot", RAW / f"{rel}.gz"
    member = (manifest or load_manifest())["members"].get(rel)
    if member:
        return "archive", ARCHIVE / f"{member['month']}.tar.xz"
    return None, None


@contextmanager
def open_raw(rel, prefer_backup=False):
    """以串流開啟一段對話的原始紀錄，產生 (二進位串流, 來源說明)。"""
    manifest = load_manifest()
    order = ["hot", "archive", "source"] if prefer_backup else ["source", "hot", "archive"]
    for kind in order:
        if kind == "source" and (SRC / rel).exists():
            with (SRC / rel).open("rb") as stream:
                yield stream, "原始檔"
            return
        if kind == "hot" and (RAW / f"{rel}.gz").exists():
            with gzip.open(RAW / f"{rel}.gz") as stream:
                yield stream, "本月備份 .gz"
            return
        member = manifest["members"].get(rel)
        if kind == "archive" and member:
            path = ARCHIVE / f"{member['month']}.tar.xz"
            with tarfile.open(path, "r:xz") as tar:
                for info in tar:  # 逐一往下讀，找到就停，不必解開整個月份
                    if info.name == rel:
                        yield tar.extractfile(info), f"封存 {path.name}"
                        return
    raise FileNotFoundError(rel)


# ---------- 每月打包 ----------


def digest(stream):
    sha, size = hashlib.sha256(), 0
    while chunk := stream.read(MB):
        sha.update(chunk)
        size += len(chunk)
    return sha.hexdigest(), size


def pack(month):
    """把指定月份的 .gz 打包成 <month>.tar.xz；驗證全部一致後才移走 .gz。"""
    months = session_months()
    manifest = load_manifest()
    target = ARCHIVE / f"{month}.tar.xz"
    if target.exists():
        return {"month": month, "skipped": "已封存；之後續用的對話保留為 .gz"}
    members = [(rel, path) for rel, path in hot_files() if month_of(rel, months, path) == month]
    if not members:
        return {"month": month, "skipped": "沒有可打包的檔案"}
    started = time.perf_counter()
    expected = {}
    for rel, path in members:
        with gzip.open(path) as stream:
            expected[rel] = digest(stream)
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    with tarfile.open(tmp, "w:xz", preset=XZ_PRESET) as tar:
        for rel, path in members:
            info = tarfile.TarInfo(rel)
            info.size = expected[rel][1]
            info.mtime = int(path.stat().st_mtime)
            with gzip.open(path) as stream:
                tar.addfile(info, stream)
    # 驗證：重新讀出每個檔案比對 SHA-256，缺一個或不一致都不算成功
    seen = {}
    with tarfile.open(tmp, "r:xz") as tar:
        for info in tar:
            seen[info.name] = digest(tar.extractfile(info))
    if seen != expected:
        bad = tmp.with_name(target.name + ".failed")
        tmp.replace(bad)
        raise RuntimeError(f"{month} 驗證失敗，原 .gz 未移動；失敗檔留在 {bad}")
    tmp.replace(target)
    for rel, path in members:
        manifest["members"][rel] = {
            "month": month,
            "sha256": expected[rel][0],
            "size": expected[rel][1],
            "mtime": path.stat().st_mtime,
        }
    save_manifest(manifest)
    gz_bytes = sum(path.stat().st_size for _, path in members)
    for rel, path in members:
        dest = BAK / f"{rel}.gz"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(path, dest)
    return {
        "month": month,
        "files": len(members),
        "raw_mb": round(sum(size for _, size in expected.values()) / MB, 1),
        "gz_mb": round(gz_bytes / MB, 1),
        "xz_mb": round(target.stat().st_size / MB, 1),
        "seconds": round(time.perf_counter() - started, 1),
        "verified": True,
    }


def due_months():
    months = session_months()
    current = time.strftime("%Y-%m")
    found = {month_of(rel, months, path) for rel, path in hot_files()}
    return sorted(m for m in found if m < current and not (ARCHIVE / f"{m}.tar.xz").exists())


# ---------- 原始紀錄轉成可讀文字 ----------


def blocks_of(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content if isinstance(content, list) else []


def texts_of(record):
    """一筆原始記錄 -> [(種類, 文字)]；系統附件、注入的說明文字不回傳。"""
    kind = record.get("type")
    extra = record.get("attachment") or {}
    if extra.get("type") == "queued_command" and (extra.get("origin") or {}).get("kind") == "human":
        return [("我（中途插話）", NOISE.sub("", b.get("text", "")).strip()) for b in blocks_of(extra.get("prompt"))]
    if kind not in ("user", "assistant") or record.get("isMeta"):
        return []
    out = []
    for block in blocks_of((record.get("message") or {}).get("content")):
        btype = block.get("type")
        if btype == "text":
            out.append(("我" if kind == "user" else "AI", NOISE.sub("", block.get("text", "")).strip()))
        elif btype == "tool_use":
            args = json.dumps(block.get("input") or {}, ensure_ascii=False, indent=1)
            out.append((f"⚙ {block.get('name')}", args))
        elif btype == "tool_result":
            body = block.get("content")
            text = body if isinstance(body, str) else "\n".join(b.get("text", "") for b in blocks_of(body))
            out.append(("輸出", NOISE.sub("", text).strip()))
        elif btype == "thinking" and block.get("thinking"):
            out.append(("思考", block["thinking"].strip()))
    return [(k, t) for k, t in out if t]


def local_ts(stamp):
    if not stamp:
        return ""
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def read_window(rel, line, before=20, after=60, prefer_backup=False):
    """讀出第 line 行前後的記錄，整理成可讀的項目。只串流到視窗結尾為止。"""
    start, end = max(1, line - before), line + after
    entries, started, skipped = [], time.perf_counter(), 0
    with open_raw(rel, prefer_backup) as (stream, label):
        for number, raw in enumerate(stream, 1):
            if number < start:
                continue
            if number > end:
                more = True
                break
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            items = texts_of(record)
            if not items:
                skipped += 1
            for kind, text in items:
                cut = len(text) > TEXT_LIMIT
                entries.append(
                    {
                        "line": number,
                        "ts": local_ts(record.get("timestamp", "")),
                        "kind": kind,
                        "text": text[:TEXT_LIMIT] + (f"\n…（截斷，共 {len(text)} 字）" if cut else ""),
                    }
                )
        else:
            more = False
    return {
        "source": label,
        "start": start,
        "end": end,
        "more": more,
        "skipped": skipped,
        "entries": entries,
        "ms": round((time.perf_counter() - started) * 1000),
    }


# ---------- 指定月份的深度搜尋 ----------


def snippet(text, needle, width=80):
    at = text.lower().find(needle)
    piece = text[max(0, at - width) : at + len(needle) + width * 2] if at >= 0 else text[: width * 3]
    return " ".join(piece.split())


def raw_form(needle):
    """查詢在原始 jsonl 裡的樣子：原始紀錄是 JSON，`"`、`\\`、換行等字元會被跳脫，
    所以要用跳脫後的字串比對原始位元組，否則查 `"error"`、`C:\\Users` 會漏。"""
    return json.dumps(needle, ensure_ascii=False)[1:-1].encode("utf-8")


def matching_lines(stream, needle, stats):
    """以區塊讀取並在 C 層找 needle（小寫 bytes），產生 (行號, 該行)。

    逐行用 Python 迴圈比對時，大部分時間花在迴圈本身；改成整塊 lower()+find()，
    只有命中的行才進 Python。不完整的最後一行留到下一塊，行號以 bytes.count 累計。
    """
    carry, base = b"", 0
    while True:
        chunk = stream.read(CHUNK)
        stats["bytes"] += len(chunk)
        if chunk:
            data = carry + chunk
            cut = data.rfind(b"\n") + 1
            if cut == 0:
                carry = data
                continue
            block, carry = data[:cut], data[cut:]
        else:
            if not carry:
                return
            block, carry = carry + b"\n", b""
        low = block.lower()
        pos = counted = lines = 0
        while (hit := low.find(needle, pos)) >= 0:
            start = low.rfind(b"\n", 0, hit) + 1
            end = low.find(b"\n", hit)
            lines += block.count(b"\n", counted, start)
            counted = start
            yield base + lines + 1, block[start : end + 1]
            pos = end + 1
        base += lines + block.count(b"\n", counted)
        if not chunk:
            return


def month_targets(proj=""):
    """月份 -> [(rel, 種類, 位置)]。"""
    months = session_months()
    manifest = load_manifest()
    found = {}
    for rel in all_sessions():
        if proj and not rel.startswith(proj + "/"):
            continue
        kind, path = locate(rel, manifest)
        if not kind:
            continue
        member = manifest["members"].get(rel)
        month = member["month"] if member and kind == "archive" else month_of(rel, months, path)
        found.setdefault(month, []).append((rel, kind, path))
    return found


def available_months(proj=""):
    return sorted(month_targets(proj), reverse=True)


def deep_search(month, query, proj="", limit=300):
    """掃描指定月份的原始紀錄；回傳去重後的命中與統計。"""
    needle = query.lower()
    raw_needle = raw_form(needle)
    started = time.perf_counter()
    targets = month_targets(proj).get(month, [])
    hits, seen, raw_lines, stats = [], set(), 0, {"bytes": 0}

    def scan(rel, stream):
        nonlocal raw_lines
        for number, raw in matching_lines(stream, raw_needle, stats):
            raw_lines += 1
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            for kind, text in texts_of(record):
                if needle not in text.lower():
                    continue
                key = hashlib.sha1(text[:4000].encode("utf-8", "replace")).digest()
                if key in seen:
                    continue
                seen.add(key)
                if len(hits) < limit:
                    hits.append(
                        {
                            "rel": rel,
                            "line": number,
                            "ts": local_ts(record.get("timestamp", "")),
                            "kind": kind,
                            "snippet": snippet(text, needle),
                        }
                    )

    archived = {}
    for rel, kind, path in targets:
        if kind == "archive":
            archived.setdefault(path, set()).add(rel)
            continue
        with open_raw(rel) as (stream, _):
            scan(rel, stream)
    for path, wanted in archived.items():  # 同一個月份封存檔只讀一次
        with tarfile.open(path, "r:xz") as tar:
            for info in tar:
                if info.name in wanted:
                    scan(info.name, tar.extractfile(info))
    return {
        "month": month,
        "hits": hits,
        "unique": len(seen),
        "raw_lines": raw_lines,
        "sessions": len(targets),
        "scanned_mb": round(stats["bytes"] / MB, 1),
        "seconds": round(time.perf_counter() - started, 2),
        "truncated": len(seen) > limit,
    }


def core_binary():
    """Rust 核心 recall-core 的位置；沒有或被停用（RECALL_NO_CORE=1）時回傳 None。"""
    if os.environ.get("RECALL_NO_CORE"):
        return None
    path = Path(os.environ.get("RECALL_CORE", Path(__file__).resolve().parent / "bin" / "recall-core"))
    return path if path.is_file() and os.access(path, os.X_OK) else None


def deep_search_months(months, query, proj="", workers=DEEP_WORKERS, limit=100, engine="auto"):
    """依「最近的月份先」搜尋，哪個月先完成就先產生 (月份, 結果)。

    engine：auto（有 Rust 核心就用，否則 Python）、rust、python。兩者結果格式相同。
    """
    binary = core_binary() if engine in ("auto", "rust") else None
    if engine == "rust" and not binary:
        raise FileNotFoundError("recall-core 不存在；設定 RECALL_CORE 或先建置 core/")
    if binary:
        yield from _core_months(binary, months, query, proj, workers, limit)
    else:
        yield from _python_months(months, query, proj, workers, limit)


def _core_months(binary, months, query, proj, workers, limit):
    """把各月份要掃的檔案交給 recall-core；它每完成一個月輸出一行 JSON。"""
    targets = month_targets(proj)
    request = {
        "query": query,
        "limit": limit,
        "workers": workers,
        "months": [
            {"month": m, "targets": [{"rel": r, "kind": k, "path": str(p)} for r, k, p in targets.get(m, [])]}
            for m in months
        ],
    }
    proc = subprocess.Popen(
        [str(binary), "deep"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        proc.stdin.write(json.dumps(request, ensure_ascii=False).encode("utf-8"))
        proc.stdin.close()
        for line in proc.stdout:
            result = json.loads(line)
            for hit in result["hits"]:
                hit["ts"] = local_ts(hit["ts"])
            yield result["month"], result
        error = proc.stderr.read().decode("utf-8", "replace").strip()
        if proc.wait() != 0:
            raise RuntimeError(f"recall-core 失敗：{error}")
    finally:  # 使用者離開頁面時（產生器被關閉）不留下背景行程
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
        proc.stderr.close()


def _python_months(months, query, proj, workers, limit):
    """沒有 Rust 核心時的備援：用行程而不是執行緒，因為逐行解析 JSON 時 GIL 不會釋放。
    每次搜尋才建立行程池（forkserver），閒置時不多占記憶體。
    """
    if workers <= 1 or len(months) <= 1:
        for month in months:
            yield month, deep_search(month, query, proj, limit)
        return
    context = multiprocessing.get_context("forkserver")
    pool = ProcessPoolExecutor(max_workers=min(workers, len(months)), mp_context=context)
    try:
        futures = {pool.submit(deep_search, month, query, proj, limit): month for month in months}
        for done in as_completed(futures):
            yield futures[done], done.result()
    finally:  # 使用者離開頁面時，還沒開始的月份不再掃描
        pool.shutdown(wait=False, cancel_futures=True)


def main(argv):
    if len(argv) < 2 or argv[1] != "pack":
        print(__doc__)
        return 2
    months = argv[2:] or due_months()
    if not months:
        print(f"{datetime.now().isoformat(timespec='seconds')} 沒有需要封存的月份")
    for month in months:
        result = pack(month)
        print(datetime.now().isoformat(timespec="seconds"), json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
