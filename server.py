#!/usr/bin/env python3
"""對話紀錄瀏覽器：只用標準函式庫，常駐記憶體約 20MB。

- 首頁：左側專案依最近使用排序，右側對話依最後對話時間排序
- 對話頁：仿 .txt 的純文字格式，預設最新訊息在上；每段與全文都有「複製」
- 搜尋：逐檔掃描 Markdown，不建索引
- 深色模式、時間順序、工具呼叫顯示與否，都記在瀏覽器 localStorage
"""

import html
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import localtime, strftime
from urllib.parse import parse_qs, quote, urlparse

DATA = Path(os.environ.get("CHAT_OUT", Path.home() / "claude-recall-data")).resolve()
ROOT = DATA / "md"
SRC = Path(os.environ.get("CHAT_SRC", Path.home() / ".claude" / "projects"))
# 容器內路徑和主機路徑不同，畫面上顯示主機路徑，使用者才能直接拿去用
HOST_SRC = os.environ.get("HOST_SRC", str(SRC))
HOST_DATA = os.environ.get("HOST_DATA", str(DATA))
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8787"))
ROLE = {"我": "Q", "我（中途插話）": "Q+", "我（回答提問）": "Q答", "AI": "A", "系統": "系統"}
HEAD = re.compile(r"^## (\S+)  (?:(\d{4}-\d\d-\d\d) (\d\d:\d\d))?\s*$")
PASTE = re.compile(r'<\\?/?pasted_content id="([^"]+)">\n?')
TOOL = "⚙ "
MAX_HITS = 200
_meta = {}

CSS = """
:root{--bg:#fafaf7;--fg:#222;--panel:#fff;--line:#e4e4e4;--dim:#888;--link:#1a5fb4;--on:#e3ecfa;--q:#a03;--mark:#ffe066;--tag:#eef2f7}
html.dark{--bg:#17181a;--fg:#d8d8d8;--panel:#202226;--line:#33363b;--dim:#8a8f98;--link:#7fb0ff;--on:#2a3550;--q:#ff8a9a;--mark:#7a6400;--tag:#2c3038}
body{margin:0;font:15px/1.6 "Microsoft JhengHei","Noto Sans CJK TC",sans-serif;color:var(--fg);background:var(--bg)}
a{color:var(--link);text-decoration:none}a:hover{text-decoration:underline}
header{position:sticky;top:0;background:var(--panel);border-bottom:1px solid var(--line);padding:8px 16px;display:flex;gap:10px;align-items:center;z-index:2;flex-wrap:wrap}
header form{flex:1;display:flex;gap:6px;min-width:240px}header input[type=search]{flex:1;padding:5px 8px;font-size:15px;background:var(--bg);color:var(--fg);border:1px solid var(--line)}
.wrap{display:flex}nav{width:260px;flex:none;padding:12px;border-right:1px solid var(--line);font-size:14px;height:calc(100vh - 52px);overflow:auto;position:sticky;top:52px;box-sizing:border-box}
nav a{display:block;padding:2px 6px;border-radius:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}nav a.on{background:var(--on)}
small,.dim{color:var(--dim)}main{flex:1;padding:12px 24px;max-width:1100px;min-width:0}
.day{margin:18px 0 4px;font-weight:bold;color:var(--dim)}.row{padding:2px 0}.row .p{color:var(--dim);font-size:13px;margin-left:8px}
pre{white-space:pre-wrap;word-break:break-word;margin:0 0 14px;font:14px/1.6 Consolas,"Noto Sans Mono CJK TC",monospace;background:var(--panel);border:1px solid var(--line);padding:8px 10px;border-radius:4px}
.h{font-weight:bold;margin-top:6px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}.h.q{color:var(--q)}
.tag{font-weight:normal;font-size:12px;background:var(--tag);border:1px solid var(--line);border-radius:10px;padding:0 8px;color:var(--dim)}
button{font-size:12px;padding:1px 8px;cursor:pointer;background:var(--panel);color:var(--fg);border:1px solid var(--line);border-radius:3px}
.t{color:var(--dim)}html.notools .t,html.notools .onlytool{display:none}
mark{background:var(--mark);color:inherit}.hit{margin:2px 0 2px 16px;font-size:14px}
.msgs,.items{display:flex;flex-direction:column}html.rev .msgs,html.rev .items{flex-direction:column-reverse}
.paths{font-size:13px;border:1px solid var(--line);background:var(--panel);border-radius:4px;padding:6px 10px;margin:6px 0 10px}
.paths div{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap}.paths code{word-break:break-all}
"""

# 在 <head> 先套用偏好，避免頁面閃一下
PREFS = """
(()=>{const c=document.documentElement.classList,s=localStorage;
 c.toggle('dark',s.theme?s.theme==='dark':matchMedia('(prefers-color-scheme: dark)').matches);
 c.toggle('rev',s.order!=='asc');c.toggle('notools',s.tools!=='1')})()
"""

JS = """
const C=document.documentElement.classList;
function label(){const o=document.getElementById('ord'),t=document.getElementById('thm'),g=document.getElementById('tg');
 if(o)o.textContent=C.contains('rev')?'↓ 最新在上':'↑ 最舊在上';t.textContent=C.contains('dark')?'☀ 淺色':'☾ 深色';g.checked=!C.contains('notools')}
function flip(cls,key,on,off){const v=C.toggle(cls);localStorage[key]=v?on:off;label()}
function cp(text,btn){const ok=()=>{const o=btn.textContent;btn.textContent='已複製';setTimeout(()=>btn.textContent=o,1200)};
 if(navigator.clipboard&&isSecureContext){navigator.clipboard.writeText(text).then(ok)}
 else{const a=document.createElement('textarea');a.value=text;document.body.appendChild(a);a.select();document.execCommand('copy');a.remove();ok()}}
function cpb(btn){const b=btn.closest('.b');cp(b.dataset.h+'\\n'+b.querySelector('pre').innerText.trim(),btn)}
function cpall(btn){const rev=C.contains('rev'),out=[];let gs=[...document.querySelectorAll('.g')];if(rev)gs.reverse();
 for(const g of gs){let bs=[...g.querySelectorAll('.b')].filter(b=>b.offsetParent);if(!bs.length)continue;if(rev)bs.reverse();
  out.push(g.querySelector('.day').textContent);for(const b of bs)out.push(b.dataset.h,b.querySelector('pre').innerText.trim()+'\\n')}
 cp(out.join('\\n'),btn)}
label();const m=document.querySelector('pre mark');if(m)m.scrollIntoView({block:'center'});
"""


def esc(text):
    return html.escape(str(text), quote=True)


def stamp(seconds, fmt="%Y.%m.%d %H:%M"):
    return strftime(fmt, localtime(seconds))


def project_name(folder):
    return re.sub(r"^-home-[^-]+-", "", folder) or folder


def meta(path):
    """標題與修改時間，依 (路徑, mtime) 快取，只讀第一行。"""
    mtime = path.stat().st_mtime
    hit = _meta.get(path)
    if hit and hit["mtime"] == mtime:
        return hit
    with path.open(encoding="utf-8", errors="replace") as handle:
        title = PASTE.sub("", handle.readline()[2:]).strip() or path.stem
    info = {"rel": path.relative_to(ROOT).as_posix(), "proj": path.parent.name, "title": title, "mtime": mtime}
    _meta[path] = info
    return info


def sessions():
    found = [meta(p) for p in ROOT.glob("*/*.md") if not p.stem.endswith("-sub")]
    return sorted(found, key=lambda s: s["mtime"], reverse=True)


def projects(items):
    seen = {}
    for item in items:
        seen.setdefault(item["proj"], {"name": item["proj"], "n": 0, "last": item["mtime"]})["n"] += 1
    return list(seen.values())  # items 已依時間排序，先出現的專案就是最近使用的


def safe_file(rel):
    path = (ROOT / rel).resolve()
    if path.suffix != ".md" or not path.is_relative_to(ROOT) or not path.is_file():
        return None
    return path


def parse(path):
    """Markdown -> (標題, 區塊)。區塊含 who/date/time/text/tags。"""
    title, current, out = "", None, []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if current is None and not title and line.startswith("# "):
            title = PASTE.sub("", line[2:]).strip()
            continue
        match = HEAD.match(line)
        if match:
            who = ROLE.get(match[1], match[1])
            current = {"who": who, "date": match[2] or "", "time": match[3] or "", "lines": []}
            out.append(current)
        elif current is not None:
            current["lines"].append(line)
    for block in out:
        text = "\n".join(block.pop("lines"))
        # 貼上內容的 id 改成標籤，不留在文字裡
        block["tags"] = list(dict.fromkeys(m[1] for m in PASTE.finditer(text)))
        block["text"] = PASTE.sub("", text).strip("\n")
    return title, out


def as_text(title, blocks):
    lines, day = [title, ""], ""
    for block in blocks:
        if block["date"] != day:
            day = block["date"]
            lines += ["", day.replace("-", ".")]
        lines += [f"{block['who']} {block['time']}:", block["text"], ""]
    return "\n".join(lines)


def sync_state():
    try:
        return json.loads((DATA / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def page(title, body, nav="", query="", proj="", order_button=False):
    hidden = f'<input type="hidden" name="p" value="{esc(proj)}">' if proj else ""
    scope = f"「{esc(project_name(proj))}」內" if proj else "全部"
    order = '<button id="ord" onclick="flip(\'rev\',\'order\',\'desc\',\'asc\')"></button>' if order_button else ""
    state = sync_state()
    synced = " · ".join(
        f"{name} {value[5:16].replace('T', ' ')}"
        for name, value in (("精簡檔同步", state.get("md")), ("備份", state.get("raw")))
        if value
    )
    return f"""<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)}</title>
<style>{CSS}</style><script>{PREFS}</script></head><body>
<header><a href="/"><b>對話紀錄</b></a><form action="/">{hidden}
<input type="search" name="q" value="{esc(query)}" placeholder="搜尋{scope}對話…">
<button>搜尋</button></form>{order}
<label><input type="checkbox" id="tg" onchange="flip('notools','tools','','1')"> 工具呼叫</label>
<button id="thm" onclick="flip('dark','theme','dark','light')"></button>
<small title="來源 jsonl → 精簡檔/備份的最後同步時間">{esc(synced)}</small></header>
<div class="wrap"><nav>{nav}</nav><main>{body}</main></div>
<script>{JS}</script></body></html>"""


def nav_html(items, current):
    rows = [f'<a href="/" class="{"on" if not current else ""}">全部專案 <small>{len(items)}</small></a>']
    for proj in projects(items):
        on = "on" if proj["name"] == current else ""
        name = esc(project_name(proj["name"]))
        rows.append(
            f'<a class="{on}" href="/?p={quote(proj["name"])}" title="{name}">'
            f'{name} <small>{proj["n"]} · {stamp(proj["last"], "%m/%d")}</small></a>'
        )
    return "\n".join(rows)


def listing(items, proj, limit):
    shown = [s for s in items if not proj or s["proj"] == proj]
    out, day = [], ""
    for item in shown[:limit]:
        if stamp(item["mtime"], "%Y.%m.%d") != day:
            day = stamp(item["mtime"], "%Y.%m.%d")
            out.append(f'<div class="day">{day}</div>')
        tag = "" if proj else f'<span class="p">{esc(project_name(item["proj"]))}</span>'
        out.append(
            f'<div class="row"><span class="dim">{stamp(item["mtime"], "%H:%M")}</span> '
            f'<a href="/v?f={quote(item["rel"])}">{esc(item["title"])}</a>{tag}</div>'
        )
    if len(shown) > limit:
        more = f"/?n={limit * 3}" + (f"&p={quote(proj)}" if proj else "")
        out.append(f'<p><a href="{more}">顯示更多（共 {len(shown)} 段）</a></p>')
    return "\n".join(out) or "<p>還沒有匯出的對話。</p>"


def search(items, proj, query):
    needle, out, hits = query.lower(), [], 0
    pattern = re.compile(re.escape(esc(query)), re.I)
    for item in items:
        if proj and item["proj"] != proj:
            continue
        lines = []
        with (ROOT / item["rel"]).open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if needle in line.lower():
                    lines.append(PASTE.sub("", line).strip())
                    if len(lines) == 3:
                        break
        if not lines:
            continue
        hits += 1
        out.append(
            f'<div class="row"><span class="dim">{stamp(item["mtime"], "%Y.%m.%d")}</span> '
            f'<a href="/v?f={quote(item["rel"])}&q={quote(query)}">{esc(item["title"])}</a>'
            f'<span class="p">{esc(project_name(item["proj"]))}</span></div>'
        )
        for line in lines:
            out.append(f'<div class="hit">{pattern.sub(lambda m: f"<mark>{m[0]}</mark>", esc(line[:300]))}</div>')
        if hits >= MAX_HITS:
            out.append(f"<p class='dim'>只列出前 {MAX_HITS} 段對話。</p>")
            break
    return f"<p>「{esc(query)}」找到 {hits} 段對話</p>" + "\n".join(out)


def paths_html(path):
    """原始 jsonl、精簡檔、gzip 備份三個位置與各自的修改時間。"""
    proj, sid = path.parent.name, path.stem[11:]
    source = SRC / proj / f"{sid}.jsonl"
    src_time = source.stat().st_mtime if source.exists() else 0
    rows = []
    for label, inner, shown, missing in (
        ("原始", source, f"{HOST_SRC}/{proj}/{sid}.jsonl", "已被清除（只剩備份）"),
        ("精簡", path, f"{HOST_DATA}/md/{proj}/{path.name}", ""),
        ("備份", DATA / "raw" / proj / f"{sid}.jsonl.gz", f"{HOST_DATA}/raw/{proj}/{sid}.jsonl.gz", "尚未備份（每天 03:30）"),
    ):
        if inner.exists():
            when = inner.stat().st_mtime
            note = stamp(when)
            if label != "原始" and when < src_time:
                note += "（落後原始檔，待下次同步）"
        else:
            note = missing
        rows.append(
            f'<div><b>{label}</b><code>{esc(shown)}</code>'
            f'<button onclick="cp(this.previousElementSibling.textContent,this)">複製</button>'
            f'<small>{esc(note)}</small></div>'
        )
    return f'<div class="paths">{"".join(rows)}</div>'


def view(path, query):
    title, blocks = parse(path)
    pattern = re.compile(re.escape(esc(query)), re.I) if query else None
    rel = path.relative_to(ROOT).as_posix()
    head = (
        f"<h2>{esc(title)}</h2><p class='dim'>{esc(project_name(path.parent.name))} · "
        f"<button onclick='cpall(this)'>複製全部</button> <a href='/txt?f={quote(rel)}'>純文字</a></p>"
        + paths_html(path)
    )
    groups = []
    for block in blocks:
        if not groups or groups[-1][0] != block["date"]:
            groups.append((block["date"], []))
        rows = block["text"].split("\n")
        only_tool = all(r.startswith(TOOL) for r in rows if r.strip())
        body = []
        for row in rows:
            text = esc(row)
            if pattern:
                text = pattern.sub(lambda m: f"<mark>{m[0]}</mark>", text)
            body.append(f'<span class="t">{text}\n</span>' if row.startswith(TOOL) else text + "\n")
        header = f"{block['who']} {block['time']}:"
        tags = "".join(f'<span class="tag" title="貼上內容的 id">貼上 #{esc(t)}</span>' for t in block["tags"])
        groups[-1][1].append(
            f'<div class="b{" onlytool" if only_tool else ""}" data-h="{esc(header)}">'
            f'<div class="h{" q" if block["who"].startswith("Q") else ""}">{esc(header)} {tags}'
            f'<button onclick="cpb(this)">複製</button></div><pre>{"".join(body).rstrip()}</pre></div>'
        )
    msgs = "".join(
        f'<section class="g"><div class="day">{day.replace("-", ".")}</div><div class="items">{"".join(items)}</div></section>'
        for day, items in groups
    )
    return title, f'{head}<div class="msgs">{msgs}</div>'


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, kind="text/html"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        args = {k: v[0] for k, v in parse_qs(url.query).items()}
        proj, query = args.get("p", ""), args.get("q", "").strip()
        if url.path == "/healthz":
            return self.send(200, "ok", "text/plain")
        items = sessions()
        if url.path == "/":
            limit = int(args["n"]) if args.get("n", "").isdigit() and int(args["n"]) > 0 else 80
            body = search(items, proj, query) if query else listing(items, proj, limit)
            return self.send(200, page("對話紀錄", body, nav_html(items, proj), query, proj))
        if url.path in ("/v", "/txt"):
            path = safe_file(args.get("f", ""))
            if not path:
                return self.send(404, "not found", "text/plain")
            if url.path == "/txt":
                return self.send(200, as_text(*parse(path)), "text/plain")
            title, body = view(path, query)
            nav = nav_html(items, path.parent.name)
            return self.send(200, page(title, body, nav, query, path.parent.name, order_button=True))
        return self.send(404, "not found", "text/plain")

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    print(f"listening on http://{HOST}:{PORT}  (data: {DATA})", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
