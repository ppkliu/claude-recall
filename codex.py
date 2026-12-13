"""Codex CLI 的對話紀錄（~/.codex/sessions/年/月/日/rollout-*.jsonl）當作第二個來源。

- 路徑對應：依對話的工作目錄歸到專案，`<專案>/codex-<id>.jsonl`；
  子代理是 `<專案>/codex-<主對話 id>/subagents/codex-<id>.jsonl`，之後的流程與其他對話完全相同
- 一筆記錄先用 normalize 轉成既有的格式；Rust 的 extract.rs 有相同的實作，測試會比對
- 預設不收兩種：`codex exec`（腳本呼叫，不是人在對話）與 guardian（自動權限審查，內容重複整段主對話）。
  CODEX_ALL=1 全部收錄
- 只讀 sessions/ 與 session_index.jsonl（標題），不碰同一個目錄裡的登入資料
"""

import json
import os
import re
import time
from pathlib import Path

SESSIONS = Path(os.environ.get("CODEX_SRC", Path.home() / ".codex" / "sessions"))
INDEX = Path(os.environ.get("CODEX_INDEX", SESSIONS.parent / "session_index.jsonl"))
ALL = os.environ.get("CODEX_ALL") == "1"
PREFIX = "codex-"
RESCAN = 5  # 秒；找不到檔案時最多多久重新掃描一次目錄
# Codex 自動放進提問的內容，不是使用者寫的
INJECTED = (
    "<environment_context>", "# AGENTS.md instructions", "<recommended_plugins>", "<turn_aborted>",
    "<permissions instructions>", "<user_instructions>", "<subagent_notification>", "<skill>", "<image name=", "</image>",
)  # fmt: skip
WRAPPED = ("# Context from my IDE setup:", "# Files mentioned by the user:", "# Files pasted by the user:")
REQUEST = re.compile(r"(?m)^## My request(?: for Codex)?:[ \t]*\r?\n?")
TYPES = ("response_item", "compacted")
ENCRYPTED = "gAAAAA"

_info = {}  # 路徑 -> 第一行的資訊；寫入後不會變
_known = {}  # rel -> 路徑
_scanned = 0.0
_titles = (None, {})


# ---------- 位置 ----------


def is_codex(rel):
    return Path(rel).name.startswith(PREFIX)


def info(path):
    """第一行 session_meta 的重點；讀不到或格式不符時回傳 None。"""
    if path in _info:
        return _info[path]
    try:
        with path.open("rb") as handle:
            meta = json.loads(handle.readline())
        payload = meta["payload"] if meta.get("type") == "session_meta" else None
        source = payload.get("source")
        sub = source.get("subagent") if isinstance(source, dict) else None
        spawn = sub.get("thread_spawn") if isinstance(sub, dict) else None
        found = {
            "id": payload["id"],
            "cwd": payload.get("cwd") or "unknown",
            "root": (payload.get("session_id") or payload.get("parent_thread_id")) if sub else None,
            "auto": source == "exec" or (bool(sub) and not spawn),
            "name": " ".join(filter(None, [payload.get("agent_nickname"), (payload.get("agent_path") or "").split("/")[-1]])),
        }
        if found["root"] == found["id"]:
            found["root"] = payload.get("parent_thread_id") or payload.get("forked_from_id")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None  # 可能正在寫第一行，下次再讀
    _info[path] = found
    return found


def sources():
    """所有要收錄的對話：rel -> 原始檔路徑。"""
    global _known, _scanned
    metas = {}
    for path in SESSIONS.rglob("rollout-*.jsonl") if SESSIONS.is_dir() else ():
        found = info(path)
        if found and (ALL or not found["auto"]):
            metas[found["id"]] = (found, path)
    result = {}
    for sid, (found, path) in metas.items():
        root = found["root"]
        cwd = metas[root][0]["cwd"] if root in metas else found["cwd"]  # 子代理跟主對話放在同一個專案
        folder = re.sub(r"[^A-Za-z0-9]", "-", cwd)
        middle = f"{PREFIX}{root}/subagents/" if root else ""
        result[f"{folder}/{middle}{PREFIX}{sid}.jsonl"] = path
    _known, _scanned = result, time.monotonic()
    return result


def source_path(rel):
    """rel 對應的原始檔；不存在時回傳 None。"""
    path = _known.get(rel)
    if path is None and time.monotonic() - _scanned > RESCAN:
        path = sources().get(rel)
    return path if path and path.exists() else None


def title(sid):
    """Codex 自己取的對話標題（同一個 id 以最後一筆為準）。"""
    global _titles
    try:
        stamp = INDEX.stat().st_mtime
        if _titles[0] != stamp:
            names = {}
            for line in INDEX.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    item = json.loads(line)
                    names[item["id"]] = item.get("thread_name") or ""
                except (ValueError, KeyError, TypeError):
                    continue
            _titles = (stamp, names)
    except OSError:
        return ""
    return " ".join(_titles[1].get(sid, "").split())


# ---------- 記錄格式 ----------


def prompt_text(text):
    """去掉自動注入的內容；IDE 附帶的檔案清單只留下後面的提問（沒有寫提問時保留原文）。"""
    head = text.lstrip()
    if head.startswith(INJECTED):
        return ""
    if head.startswith(WRAPPED) and (match := REQUEST.search(head)):
        return head[match.end() :].strip() or text
    return text


def _arguments(value):
    """工具參數：JSON 字串解開成物件，其他字串（程式碼、修補檔）放在 input；加密的訊息不顯示。"""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        value = parsed if isinstance(parsed, dict) else {"input": value}
    if not isinstance(value, dict):
        return {}
    return {k: "（加密內容）" if isinstance(v, str) and v.startswith(ENCRYPTED) else v for k, v in value.items()}


def _parts(value):
    """輸出內容：字串，或只留有文字的部分（圖片與加密內容略過）。"""
    if isinstance(value, str):
        return value
    items = value if isinstance(value, list) else []
    return "\n".join(b["text"] for b in items if isinstance(b, dict) and isinstance(b.get("text"), str))


def normalize(record):
    """一筆 Codex 記錄 -> 既有格式的記錄；不需要的種類回傳空的 dict。與 Rust 的 normalize 相同。"""
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return {}
    kind, role = payload.get("type"), payload.get("role")
    if record.get("type") == "compacted":
        out = {"type": "user", "isCompactSummary": True, "message": {"content": payload.get("message") or ""}}
    elif kind == "message" and role in ("user", "assistant"):
        blocks = []
        content = payload.get("content")
        for part in content if isinstance(content, list) else []:
            if part.get("type") == "input_image":
                blocks.append({"type": "image"})
            elif isinstance(part.get("text"), str):
                blocks.append({"type": "text", "text": prompt_text(part["text"]) if role == "user" else part["text"]})
        out = {"type": role, "message": {"content": blocks}}
    elif kind in ("function_call", "custom_tool_call", "web_search_call", "tool_search_call"):
        value = next((payload[k] for k in ("arguments", "input", "action") if payload.get(k) is not None), None)
        block = {
            "type": "tool_use",
            "id": payload.get("call_id"),
            "name": payload.get("name") or kind.removesuffix("_call"),
            "input": _arguments(value),
        }
        out = {"type": "assistant", "message": {"content": [block]}}
    elif kind in ("function_call_output", "custom_tool_call_output", "agent_message"):
        body = _parts(payload.get("content") if kind == "agent_message" else payload.get("output"))
        block = {"type": "tool_result", "tool_use_id": payload.get("call_id"), "content": body}
        out = {"type": "user", "message": {"content": [block]}}
    else:
        return {}
    return {**out, "timestamp": record.get("timestamp", "")}
