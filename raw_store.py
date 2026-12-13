#!/usr/bin/env python3
"""原始備份：本月逐檔 .gz（熱）、舊月份每月一個 .tar.xz（冷）。

- 讀取：優先用仍在的原始 jsonl，其次 .gz，最後從 .tar.xz 串流取出，不整檔載入記憶體
- 打包：上個月以前的 .gz 合併成 raw/archive/<YYYY-MM>.tar.xz，逐檔比對 SHA-256 後才把 .gz 移到 bak/
- 深度搜尋：串流掃描原始紀錄，以 4MB 區塊在 C 層比對（bytes.find），只把命中的行交給 Python 解析，
  排除系統附件與注入的說明文字；多個月份平行、由近到遠，哪個月先完成先回傳。
  有 Rust 核心（bin/recall-core）時交給它（執行緒平行、無 GIL），否則用 2–3 個 Python 行程

- 文字庫：text/<對話>.rtx，只存過濾後的文字（約原始的 13%），分 A／B／C 三段、zstd 壓縮，由 Rust 核心建立與讀取；
  深度搜尋與原始內容頁優先讀它，比原始紀錄舊時退回掃描原始紀錄

用法: raw_store.py pack [YYYY-MM ...]   (不指定月份時，打包本月以前所有尚未封存的月份)
      raw_store.py text [--rebuild]     (建立或更新文字庫；--rebuild 全部重建)
      raw_store.py verify [YYYY-MM ...] (重新驗證封存檔的 SHA-256，結果寫進 state.json；有問題時網頁頂端會提示)
      raw_store.py clean-bak [--yes]    (列出 bak/raw/ 裡已有一致封存的 .gz；加 --yes 才刪除)
"""

import fcntl
import gzip
import hashlib
import json
import lzma
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import zlib
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import codex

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
TEXT = DATA / "text"  # 搜尋文字庫（可從備份重建）
TEXT_LEVEL = int(os.environ.get("RECALL_TEXT_LEVEL", "19"))
TEXT_WORKERS = int(os.environ.get("RECALL_TEXT_WORKERS", "1"))  # 每個 worker 約 40MB（zstd -19），容器上限 192MB
TEXT_MAGIC = b"RCTXEND1"
TEXT_VERSION = 1
# 搜尋與顯示的先後：A 高價值（提問、回答、思考、摘要）、B 工具呼叫、C 工具輸出與子代理
TIERS = ("A", "B", "C")
TIER_NAMES = {"A": "提問、回答、思考與摘要", "B": "工具呼叫", "C": "工具輸出與子代理"}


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


def source_files():
    """目前還在的原始檔：rel -> 路徑（兩種來源合併）。"""
    files = {p.relative_to(SRC).as_posix(): p for p in SRC.rglob("*.jsonl")} if SRC.exists() else {}
    return {**files, **codex.sources()}


def source_path(rel):
    """rel 的原始檔；不存在時回傳 None。"""
    if codex.is_codex(rel):
        return codex.source_path(rel)
    path = SRC / rel
    return path if path.exists() else None


def all_sessions():
    """所有已知的原始紀錄 rel 路徑（原始檔、.gz、封存）。"""
    rels = set(source_files())
    rels.update(rel for rel, _ in hot_files())
    rels.update(load_manifest()["members"])
    return sorted(rels)


def locate(rel, manifest=None):
    """回傳 (種類, 主機上的位置說明)。種類：source / hot / archive / None。"""
    if source := source_path(rel):
        return "source", source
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
        if kind == "source" and (source := source_path(rel)):
            with source.open("rb") as stream:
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


def archive_of(rel, months, path):
    """這段對話屬於哪個封存檔。Codex 的另外打包成 <月份>-codex，才不會因為該月份已封存而無法加入。"""
    month = month_of(rel, months, path)
    return f"{month}-codex" if codex.is_codex(rel) else month


def pack(month):
    """把指定月份（或 <月份>-codex）的 .gz 打包成 <month>.tar.xz；驗證全部一致後才移走 .gz。"""
    months = session_months()
    manifest = load_manifest()
    target = ARCHIVE / f"{month}.tar.xz"
    if target.exists():
        return {"month": month, "skipped": "已封存；之後續用的對話保留為 .gz"}
    members = [(rel, path) for rel, path in hot_files() if archive_of(rel, months, path) == month]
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


def archive_digests(month):
    """讀完整個封存檔，回傳每個成員的 (SHA-256, 大小)。"""
    found = {}
    with tarfile.open(ARCHIVE / f"{month}.tar.xz", "r:xz") as tar:
        for info in tar:
            if info.isfile():
                found[info.name] = digest(tar.extractfile(info))
    return found


def verify(months=()):
    """重新讀出封存檔，逐檔比對 manifest 的 SHA-256。"""
    started = time.perf_counter()
    members = load_manifest()["members"]
    months = list(months) or sorted({m["month"] for m in members.values()})
    checked, bad = 0, []
    for month in months:
        expected = {rel: (m["sha256"], m["size"]) for rel, m in members.items() if m["month"] == month}
        if not expected:
            bad.append(f"{month}：對照表裡沒有這個月份")
            continue
        try:
            found = archive_digests(month)
        except (OSError, EOFError, tarfile.TarError, lzma.LZMAError) as error:
            bad.append(f"{month}.tar.xz：無法讀取（{error}）")
            continue
        checked += len(expected)
        bad.extend(f"{month}：{rel}" for rel in sorted(expected) if found.get(rel) != expected[rel])
    return {"months": months, "checked": checked, "bad": bad, "seconds": round(time.perf_counter() - started, 1)}


def read_state():
    try:
        return json.loads((DATA / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def update_state(**values):
    """更新 state.json 的部分欄位（網頁顯示同步時間、打包與封存驗證結果用）。"""
    path = DATA / "state.json"
    state = {**read_state(), **values}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def clean_bak(delete=False):
    """bak/raw/ 裡的 .gz：內容與封存檔一致的才算可刪；delete=False 時只列出。"""
    members, archives = load_manifest()["members"], {}
    safe, keep = [], []
    for path in sorted(BAK.rglob("*.jsonl.gz")):
        rel = path.relative_to(BAK).as_posix().removesuffix(".gz")
        member = members.get(rel)
        try:
            if member and member["month"] not in archives:
                archives[member["month"]] = archive_digests(member["month"])
            with gzip.open(path) as stream:
                same = bool(member) and archives[member["month"]].get(rel) == digest(stream)
        except (OSError, EOFError, tarfile.TarError, lzma.LZMAError, zlib.error):
            same = False
        (safe if same else keep).append(path)
    size = sum(path.stat().st_size for path in safe)
    if delete:
        for path in safe:
            path.unlink()
        for folder in sorted((p for p in BAK.rglob("*") if p.is_dir()), reverse=True):
            if not any(folder.iterdir()):
                folder.rmdir()
    return {"safe": safe, "keep": keep, "mb": round(size / MB, 1), "deleted": delete}


def due_months():
    months = session_months()
    current = time.strftime("%Y-%m")
    found = {archive_of(rel, months, path) for rel, path in hot_files()}
    return sorted(m for m in found if m[:7] < current and not (ARCHIVE / f"{m}.tar.xz").exists())


def pack_all(months):
    """逐月打包；一個月份失敗不影響其他月份。失敗的月份記在 state.json，網頁頁首會提示，下次成功後消失。"""
    failed = {}
    for month in months:
        try:
            result = pack(month)
        except (OSError, EOFError, RuntimeError, tarfile.TarError, lzma.LZMAError, zlib.error) as error:
            result = {"month": month, "error": f"{type(error).__name__}：{error}"}
            failed[month] = result["error"]
        print(datetime.now().isoformat(timespec="seconds"), json.dumps(result, ensure_ascii=False), flush=True)
    before = (read_state().get("pack") or {}).get("failed") or {}
    kept = {m: e for m, e in before.items() if m not in months}
    if months:
        update_state(
            pack={"time": datetime.now().astimezone().isoformat(timespec="seconds"), "failed": {**kept, **failed}}
        )
    return failed


# ---------- 原始紀錄轉成可讀文字 ----------


def blocks_of(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content if isinstance(content, list) else []


def texts_of(record):
    """一筆原始記錄 -> [(種類, 文字)]；系統附件、注入的說明文字不回傳。"""
    if record.get("type") in codex.TYPES:
        record = codex.normalize(record)
    kind = record.get("type")
    extra = record.get("attachment") or {}
    if extra.get("type") == "queued_command" and (extra.get("origin") or {}).get("kind") == "human":
        items = [("我（中途插話）", NOISE.sub("", b.get("text", "")).strip()) for b in blocks_of(extra.get("prompt"))]
        return [(k, t) for k, t in items if t]
    if kind not in ("user", "assistant") or record.get("isMeta"):
        return []
    out = []
    speaker = "AI" if kind == "assistant" else "摘要" if record.get("isCompactSummary") else "我"
    for block in blocks_of((record.get("message") or {}).get("content")):
        btype = block.get("type")
        if btype == "text":
            out.append((speaker, NOISE.sub("", block.get("text", "")).strip()))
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


def _limit(text):
    cut = len(text) > TEXT_LIMIT
    return text[:TEXT_LIMIT] + (f"\n…（截斷，共 {len(text)} 字）" if cut else "")


def read_window(rel, line, before=20, after=60, prefer_backup=False):
    """讀出第 line 行前後的記錄，整理成可讀的項目。

    有最新的文字庫時由 Rust 核心從文字庫讀（只解開附近的 frame）；否則串流原始紀錄到視窗結尾為止。
    prefer_backup（「從封存檔開啟」）一律讀備份。
    """
    started = time.perf_counter()
    binary = None if prefer_backup else core_binary()
    store = text_fresh(rel) if binary else None
    if store:
        request = {"path": str(store), "line": line, "before": before, "after": after}
        result = subprocess.run([str(binary), "window"], input=json.dumps(request).encode(), capture_output=True, env=core_env())
        if result.returncode == 0:
            window = json.loads(result.stdout)
            for entry in window["entries"]:
                entry["ts"] = local_ts(entry["ts"])
                entry["text"] = _limit(entry["text"])
            window.update(source="文字庫", ms=round((time.perf_counter() - started) * 1000))
            return window
    start, end = max(1, line - before), line + after
    entries, skipped = [], 0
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
                entries.append(
                    {"line": number, "ts": local_ts(record.get("timestamp", "")), "kind": kind, "text": _limit(text)}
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
    """用來篩選原始 jsonl 的字串。引號、反斜線、換行等字元在 JSON 裡會被跳脫，而且工具參數可能是
    JSON 裡再包一層 JSON（跳脫兩次），所以只取查詢裡不含這些字元的最長一段；解析後再比對完整的查詢。
    整個查詢都是這類字元時，用跳脫後的樣子（跳脫兩次的內容也包含它）。"""
    plain = max(re.split(r'["\\\x00-\x1f\x7f]', needle), key=len)
    if plain:
        return plain.encode("utf-8")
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
        month = member["month"][:7] if member and kind == "archive" else month_of(rel, months, path)
        found.setdefault(month, []).append((rel, kind, path))
    return found


def available_months(proj="", targets=None):
    return sorted(month_targets(proj) if targets is None else targets, reverse=True)


def tier_of(kind, rel):
    """子代理對話整段算 C；否則依種類：工具呼叫 B、工具輸出 C、其餘 A。與 Rust 相同。"""
    if "/subagents/" in rel or kind == "輸出":
        return "C"
    return "B" if kind.startswith("⚙ ") else "A"


def _values(value, out):
    if isinstance(value, dict):
        for item in value.values():
            _values(item, out)
    elif isinstance(value, list):
        for item in value:
            _values(item, out)
    elif isinstance(value, str):
        out.append(value)
    else:
        out.append(json.dumps(value))


def match_form(kind, text):
    """比對用的文字：工具呼叫只比對參數值（避免 `"timeout": 120000` 這類參數名稱的假命中）。"""
    if kind.startswith("⚙ "):
        try:
            parts = []
            _values(json.loads(text), parts)
            return " ".join(parts)
        except ValueError:
            pass
    return text


def candidates_of(rel, number, record, needle):
    """一筆原始記錄裡命中的文字，附上段、序號、去重鍵。"""
    out = []
    for seq, (kind, text) in enumerate(texts_of(record)):
        form = match_form(kind, text)
        if needle in form.lower():
            out.append(
                {
                    "tier": tier_of(kind, rel),
                    "rel": rel,
                    "line": number,
                    "seq": seq,
                    "ts": record.get("timestamp", ""),
                    "kind": kind,
                    "snippet": snippet(form, needle),
                    "key": hashlib.sha1(text[:4000].encode("utf-8", "replace")).digest(),
                }
            )
    return out


def merge_tier(cands, seen, skip, limit):
    """與 Rust 相同的合併規則：依 (對話, 行號, 序號) 去重、排除 skip 的種類、依時間由新到舊。"""
    hits = []
    for c in sorted(cands, key=lambda c: (c["rel"], c["line"], c["seq"])):
        if c["key"] in seen:
            continue
        seen.add(c["key"])
        if c["tier"] == "C" or c["kind"] not in skip:  # C 段的提問與回答來自子代理，索引沒有收，不能略過
            hits.append(c)
    unique = len(hits)
    hits.sort(key=lambda c: c["ts"], reverse=True)  # 穩定排序
    return hits[:limit], unique


def deep_search(month, query, proj="", targets=None):
    """Python 版：掃描一個月份的原始紀錄，回傳三段的候選結果（尚未合併）。targets 是這個月份的檔案清單。"""
    needle = query.lower()
    raw_needle = raw_form(needle)
    started = time.perf_counter()
    if targets is None:
        targets = month_targets(proj).get(month, [])
    cands, raw_lines, stats = [], 0, {"bytes": 0}

    def scan(rel, stream):
        nonlocal raw_lines
        for number, raw in matching_lines(stream, raw_needle, stats):
            raw_lines += 1
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            cands.extend(candidates_of(rel, number, record, needle))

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
        "cands": cands,
        "raw_lines": raw_lines,
        "bytes": stats["bytes"],
        "sessions": len(targets),
        "seconds": time.perf_counter() - started,
    }


def _tier_events(scanned, skip, limit):
    """一個月份的掃描結果 -> A、B、C 三個事件（與 Rust 的輸出相同）。"""
    seen, events = set(), []
    for tier in TIERS:
        hits, unique = merge_tier([c for c in scanned["cands"] if c["tier"] == tier], seen, skip, limit)
        first = tier == "A"  # 原始紀錄掃描的統計算在 A 段
        events.append(
            {
                "tier": tier,
                "month": scanned["month"],
                "hits": [{k: h[k] for k in ("rel", "line", "ts", "kind", "snippet")} for h in hits],
                "unique": unique,
                "raw_lines": scanned["raw_lines"] if first else 0,
                "sessions": scanned["sessions"],
                "store_sessions": 0,
                "scanned_mb": round(scanned["bytes"] / MB, 1) if first else 0.0,
                "seconds": round(scanned["seconds"], 2),
                "truncated": unique > limit,
                "errors": [],
                "engine": "python",
            }
        )
    return events


def core_env():
    """呼叫 recall-core 的環境變數：記憶體用完立即歸還、不預先保留。

    用配置器的預設值時，一個搜尋可用到 130MB 以上，兩個同時跑會在 192MB 的容器裡被 OOM kill（實測）；
    這樣設定後約 15–30MB。要在行程啟動前設定才有效，所以由這裡傳入。
    """
    return {"MIMALLOC_PURGE_DELAY": "0", "MIMALLOC_ARENA_EAGER_COMMIT": "0", **os.environ}


def core_binary():
    """Rust 核心 recall-core 的位置；沒有或被停用（RECALL_NO_CORE=1）時回傳 None。"""
    if os.environ.get("RECALL_NO_CORE"):
        return None
    path = Path(os.environ.get("RECALL_CORE", Path(__file__).resolve().parent / "bin" / "recall-core"))
    return path if path.is_file() and os.access(path, os.X_OK) else None


def deep_events(
    months, query, proj="", workers=DEEP_WORKERS, limit=100, engine="auto", skip=(), store=True, targets=None
):
    """分段的深度搜尋，產生事件 {tier, month, hits, ...}；命中依時間由新到舊。

    engine：auto（有 Rust 核心就用，否則 Python）、rust、python。三條路徑的結果相同。
    Rust：依 A → B → C 的順序，每段完成就輸出所有月份；store=True 時有最新文字庫的對話讀文字庫。
    Python：沒有文字庫可讀，依月份掃描原始紀錄，每個月份完成就輸出它的三段。
    skip：不列出的種類（索引已經列出的提問與回答）。
    targets：month_targets(proj) 的結果；呼叫端已經算過時傳入，不必再找一次所有檔案。
    """
    if targets is None:
        targets = month_targets(proj)
    binary = core_binary() if engine in ("auto", "rust") else None
    if engine == "rust" and not binary:
        raise FileNotFoundError("recall-core 不存在；設定 RECALL_CORE 或先建置 core/")
    if binary:
        yield from _core_events(binary, months, query, targets, workers, limit, skip, store)
    else:
        yield from _python_events(months, query, proj, workers, limit, skip, targets)


def _core_events(binary, months, query, targets, workers, limit, skip, store):
    manifest = load_manifest()

    def target(rel, kind, path):
        item = {"rel": rel, "kind": kind, "path": str(path)}
        text = text_fresh(rel, kind, path, manifest) if store else None
        if text:
            item["text"] = str(text)
        return item

    request = {
        "query": query,
        "limit": limit,
        "workers": workers,
        "skip_kinds": list(skip),
        "months": [{"month": m, "targets": [target(*t) for t in targets.get(m, [])]} for m in months],
    }
    proc = subprocess.Popen(
        [str(binary), "deep"],
        env=core_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        proc.stdin.write(json.dumps(request, ensure_ascii=False).encode("utf-8"))
        proc.stdin.close()
        for line in proc.stdout:
            event = json.loads(line)
            for hit in event["hits"]:
                hit["ts"] = local_ts(hit["ts"])
            yield event
        error = proc.stderr.read().decode("utf-8", "replace").strip()
        if proc.wait() != 0:
            raise RuntimeError(f"recall-core 失敗：{error}")
    finally:  # 使用者離開頁面時（產生器被關閉）不留下背景行程
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
        proc.stderr.close()


def _python_events(months, query, proj, workers, limit, skip, targets):
    """沒有 Rust 核心時的備援：用行程而不是執行緒，因為逐行解析 JSON 時 GIL 不會釋放。
    每次搜尋才建立行程池（forkserver），閒置時不多占記憶體。
    """

    def events(scanned):
        for event in _tier_events(scanned, set(skip), limit):
            for hit in event["hits"]:
                hit["ts"] = local_ts(hit["ts"])
            yield event

    if workers <= 1 or len(months) <= 1:
        for month in months:
            yield from events(deep_search(month, query, proj, targets.get(month, [])))
        return
    context = multiprocessing.get_context("forkserver")
    pool = ProcessPoolExecutor(max_workers=min(workers, len(months)), mp_context=context)
    try:
        futures = [pool.submit(deep_search, month, query, proj, targets.get(month, [])) for month in months]
        for done in as_completed(futures):
            yield from events(done.result())
    finally:  # 使用者離開頁面時，還沒開始的月份不再掃描
        pool.shutdown(wait=False, cancel_futures=True)


# ---------- 搜尋文字庫 ----------


def text_path(rel):
    return TEXT / f"{rel}.rtx"


def read_text_footer(path):
    """文字庫檔尾的目錄（純 JSON，不需要 zstd）；壞檔或舊版回傳 None。"""
    try:
        with open(path, "rb") as handle:
            handle.seek(-16, os.SEEK_END)
            tail = handle.read(16)
            if tail[8:] != TEXT_MAGIC:
                return None
            size = int.from_bytes(tail[:8], "little")
            handle.seek(-16 - size, os.SEEK_END)
            footer = json.loads(handle.read(size))
    except (OSError, ValueError):
        return None
    return footer if footer.get("version") == TEXT_VERSION else None


def _source_size(kind, path, rel, manifest):
    """原始紀錄目前的大小（未壓縮），用來判斷文字庫是否過期。"""
    if kind == "source":
        return path.stat().st_size
    if kind == "hot":  # gzip 檔尾記錄原始大小（mod 2^32）
        with open(path, "rb") as handle:
            handle.seek(-4, os.SEEK_END)
            return int.from_bytes(handle.read(4), "little")
    return (manifest["members"].get(rel) or {}).get("size")


def text_fresh(rel, kind=None, path=None, manifest=None):
    """有與原始紀錄一致的文字庫時回傳它的路徑，否則 None。"""
    store = text_path(rel)
    if not store.exists():
        return None
    manifest = manifest or load_manifest()
    if kind is None:
        kind, path = locate(rel, manifest)
    footer = read_text_footer(store)
    if not footer or not kind:
        return None
    size = _source_size(kind, path, rel, manifest)
    stored = footer["source_size"] % (1 << 32) if kind == "hot" else footer["source_size"]
    return store if size == stored else None


def sync_text(rebuild=False, workers=TEXT_WORKERS, level=TEXT_LEVEL):
    """建立或更新文字庫：只處理沒有文字庫或已過期的對話。需要 Rust 核心。"""
    binary = core_binary()
    if not binary:
        return {"skipped": "沒有 recall-core"}
    TEXT.mkdir(parents=True, exist_ok=True)
    with open(TEXT / ".lock", "w") as lock:  # 開機補匯出與手動重建同時跑時，只讓一個在建
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"skipped": "另一個文字庫建立正在進行"}
        return _sync_text(binary, rebuild, workers, level)


def _sync_text(binary, rebuild, workers, level):
    started = time.perf_counter()
    manifest = load_manifest()
    jobs = []
    for rel in all_sessions():
        kind, path = locate(rel, manifest)
        if kind and (rebuild or not text_fresh(rel, kind, path, manifest)):
            jobs.append({"rel": rel, "kind": kind, "path": str(path), "out": str(text_path(rel))})
    if not jobs:
        return {"built": 0, "failed": [], "seconds": 0.0}
    request = {"level": level, "workers": workers, "jobs": jobs}
    result = subprocess.run([str(binary), "text"], input=json.dumps(request).encode(), capture_output=True, env=core_env())
    if result.returncode != 0:
        raise RuntimeError(f"recall-core text 失敗：{result.stderr.decode('utf-8', 'replace').strip()}")
    done = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    return {
        "built": sum(1 for d in done if d["ok"]),
        "failed": [f"{d['rel']}: {d['error']}" for d in done if not d["ok"]],
        "seconds": round(time.perf_counter() - started, 1),
    }


def text_usage():
    files = list(TEXT.rglob("*.rtx")) if TEXT.exists() else []
    return {"files": len(files), "mb": round(sum(f.stat().st_size for f in files) / MB, 1)}


def main(argv):
    if len(argv) >= 2 and argv[1] == "text":
        result = sync_text(rebuild="--rebuild" in argv)
        print(datetime.now().isoformat(timespec="seconds"), json.dumps({**result, **text_usage()}, ensure_ascii=False))
        return 1 if result.get("failed") else 0
    if len(argv) >= 2 and argv[1] == "verify":
        now, result = datetime.now().astimezone().isoformat(timespec="seconds"), verify(argv[2:])
        if not argv[2:]:  # 只驗證部分月份時不蓋掉整體結果
            update_state(verify={"time": now, "checked": result["checked"], "bad": result["bad"]})
        print(now, "封存驗證", json.dumps(result, ensure_ascii=False))
        return 1 if result["bad"] else 0
    if len(argv) >= 2 and argv[1] == "clean-bak":
        result = clean_bak(delete="--yes" in argv)
        for path in result["safe"]:
            print("已刪除" if result["deleted"] else "可刪除", path)
        for path in result["keep"]:
            print("保留（沒有一致的封存）", path)
        print(f"{len(result['safe'])} 個檔案、{result['mb']}MB" + ("" if result["deleted"] else "；確認後加 --yes 才會刪除"))
        return 0
    if len(argv) < 2 or argv[1] != "pack":
        print(__doc__)
        return 2
    months = argv[2:] or due_months()
    if not months:
        print(f"{datetime.now().isoformat(timespec='seconds')} 沒有需要封存的月份")
    return 1 if pack_all(months) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
