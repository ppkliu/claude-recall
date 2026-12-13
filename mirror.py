"""把備份再複製一份到另一顆硬碟，避免資料目錄所在的磁碟損壞時全部遺失。

用法：python3 mirror.py           只複製有變動的檔案，複製後重新讀出比對 SHA-256
      python3 mirror.py verify    重新讀出另一顆硬碟上的每個檔案，與清單比對

複製 raw/（每段對話的 .gz、每月封存檔）與 md/（筆記）；搜尋索引和文字庫可以重建，不複製。
目的地由 RECALL_MIRROR 指定（容器內是 /mirror）；不是目錄時代表沒有啟用。
只有在 .gz 已收進封存檔、而且封存檔也複製完成之後，才會刪除目的地的 .gz；其餘檔案一律不刪。
"""

import fcntl
import gzip
import hashlib
import json
import lzma
import os
import sys
import zlib
from datetime import datetime
from pathlib import Path

import raw_store

DEST = Path(os.environ.get("RECALL_MIRROR", "/mirror"))
FOLDERS = ("raw", "md")
LIST = "mirror.json"  # 相對路徑 -> SHA-256，供 verify 使用
CHUNK = 1 << 20
OPENERS = {".gz": gzip.open, ".xz": lzma.open}


def enabled():
    return DEST.is_dir()


def digest(path):
    found = hashlib.sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(CHUNK):
            found.update(chunk)
    return found.hexdigest()


def check_readable(path):
    """壓縮檔先完整解開一次；來源壞掉時丟出例外，不會蓋掉目的地原本好的那一份。"""
    if opener := OPENERS.get(path.suffix):
        with opener(path) as stream:
            while stream.read(CHUNK):
                pass


def same(source, dest):
    try:
        old = dest.stat()
    except FileNotFoundError:
        return False
    new = source.stat()
    return old.st_size == new.st_size and abs(old.st_mtime - new.st_mtime) < 2  # 有些檔案系統的時間只精確到 2 秒


def copy(source, dest):
    """寫到暫存檔，重新讀出比對後才換上；回傳 SHA-256。"""
    check_readable(source)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    stat, found = source.stat(), hashlib.sha256()
    with open(source, "rb") as reader, open(tmp, "wb") as writer:
        while chunk := reader.read(CHUNK):
            found.update(chunk)
            writer.write(chunk)
        writer.flush()
        os.fsync(writer.fileno())
    if digest(tmp) != found.hexdigest():
        raise OSError("複製後的內容不一致")
    os.utime(tmp, (stat.st_mtime, stat.st_mtime))
    tmp.replace(dest)
    return found.hexdigest()


def load_list():
    try:
        return json.loads((DEST / LIST).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def save_list(listed):
    tmp = DEST / (LIST + ".part")
    tmp.write_text(json.dumps(listed, ensure_ascii=False, indent=0, sort_keys=True), encoding="utf-8")
    tmp.replace(DEST / LIST)


def packed_copies(listed):
    """目的地上已經收進封存檔的 .gz：來源已移走、封存檔也複製完成，而且不是封存之後續用的新版本。"""
    for rel, member in raw_store.load_manifest()["members"].items():
        name, archive = f"raw/{rel}.gz", f"raw/archive/{member['month']}.tar.xz"
        if name in listed and archive in listed and not (raw_store.DATA / name).exists():
            packed = (DEST / name).exists() and (DEST / name).stat().st_mtime < member["mtime"] + 2
            if packed and same(raw_store.DATA / archive, DEST / archive):
                yield name


def sync(allow_same_disk=False):
    if not allow_same_disk and DEST.stat().st_dev == raw_store.DATA.stat().st_dev:
        raise OSError("目的地和資料目錄在同一顆磁碟（外接硬碟可能沒有接上）")
    listed, result = load_list(), {"copied": 0, "mb": 0.0, "removed": 0, "failed": []}
    size = 0
    try:
        for folder in FOLDERS:
            for source in sorted((raw_store.DATA / folder).rglob("*")):
                if not source.is_file() or source.suffix in (".tmp", ".failed"):
                    continue
                name = source.relative_to(raw_store.DATA).as_posix()
                try:
                    if name in listed and same(source, DEST / name):
                        continue
                    listed[name] = copy(source, DEST / name)
                    size += source.stat().st_size
                    result["copied"] += 1
                except FileNotFoundError:  # 處理途中被打包移走，下次再處理
                    if source.exists():
                        raise
                except (OSError, EOFError, lzma.LZMAError, zlib.error) as error:
                    result["failed"].append(f"{name}：{error}")
        for name in list(packed_copies(listed)):
            (DEST / name).unlink(missing_ok=True)
            del listed[name]
            result["removed"] += 1
    finally:
        save_list(listed)
    result["mb"] = round(size / CHUNK, 1)
    result["files"] = len(listed)
    return result


def verify():
    listed, bad = load_list(), []
    for name, expected in listed.items():
        try:
            if digest(DEST / name) != expected:
                bad.append(f"{name}：內容不一致")
        except OSError as error:
            bad.append(f"{name}：{error.strerror}")
    return {"checked": len(listed), "bad": bad}


def main(argv):
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    if not enabled():
        if len(argv) > 1 or sys.stdout.isatty():
            print(now, "第二份備份沒有啟用（沒有設定目的地）")
        return 0
    with open(raw_store.DATA / "mirror.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(now, "第二份備份正在執行，略過這次")
            return 0
        state = dict(raw_store.read_state().get("mirror") or {})
        try:
            if argv[1:] == ["verify"]:
                result = verify()
                state["bad"] = result["bad"]
                failed = bool(result["bad"])
            else:
                result = sync()
                state["failed"] = result["failed"]
                failed = bool(result["failed"])
                if not failed:
                    state["time"] = now
            state.pop("error", None)
        except (OSError, ValueError) as error:
            result, failed = {"error": str(error)}, True
            state["error"] = str(error)
        raw_store.update_state(mirror=state)
    print(now, "第二份備份", json.dumps(result, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
