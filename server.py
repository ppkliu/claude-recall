#!/usr/bin/env python3
"""對話紀錄瀏覽器：只用標準函式庫，常駐記憶體約 20MB。

- 首頁：左側專案依最近使用排序，右側對話依最後對話時間排序
- 對話頁：仿 .txt 的純文字格式，預設最新訊息在上；每段與全文都有「複製」
- 搜尋：SQLite FTS5 trigram 索引（notes_index），可依月份、專案篩選，依時間或相關度排序；
  沒有索引時退回逐檔掃描
- 深度搜尋：先送出索引結果，再分段串流：A 思考與摘要 → B 工具呼叫 → C 工具輸出與子代理；
  每段裡月份與命中都依時間由新到舊。Rust 核心（recall-core）讀搜尋文字庫，沒有或過期時掃描原始備份；
  沒有核心時退回 Python 行程
- 原始內容：每則訊息可連到原始紀錄的那一行，從文字庫（或備份）只讀出附近的記錄
- 深色模式、時間順序、工具呼叫顯示與否，都記在瀏覽器 localStorage
"""

import html
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import localtime, strftime
from urllib.parse import parse_qs, quote, urlparse

import notes_index
import raw_store
from notes_index import PASTE, parse

DATA = Path(os.environ.get("CHAT_OUT", Path.home() / "claude-recall-data")).resolve()
ROOT = DATA / "md"
SRC = Path(os.environ.get("CHAT_SRC", Path.home() / ".claude" / "projects"))
# 容器內路徑和主機路徑不同，畫面上顯示主機路徑，使用者才能直接拿去用
HOST_SRC = os.environ.get("HOST_SRC", str(SRC))
HOST_DATA = os.environ.get("HOST_DATA", str(DATA))
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8787"))
TOOL = "⚙ "
MAX_HITS = 200
# 同時進行的深度搜尋上限。實測（只讀封存檔，容器上限 192MB）：1 個時 anon 峰值 102MB、3 個 151MB、5 個 185MB
DEEP_SLOTS = threading.BoundedSemaphore(max(1, int(os.environ.get("DEEP_CONCURRENT", "2"))))
DEEP_WAIT = 120  # 秒；排隊超過就放棄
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
header select{background:var(--bg);color:var(--fg);border:1px solid var(--line);font-size:13px}
.opt{font-size:13px;white-space:nowrap}.h a{font-weight:normal;font-size:12px}
.k{font-weight:bold;color:var(--dim);font-size:13px}.k.q{color:var(--q)}.stat{font-size:13px;color:var(--dim)}
.deep{display:flex;flex-direction:column}.deep h3,main>h3{margin:22px 0 4px;font-size:16px}.deep h4{margin:12px 0 2px;font-size:14px}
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
label();
"""

# 放在頁尾：串流輸出時，頁首的按鈕要先能用，捲到第一個標記則要等內容都到了
TAIL_JS = "const m=document.querySelector('pre mark');if(m)m.scrollIntoView({block:'center'});"
BODY = "\0body\0"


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


def search_options(month, sort, deep):
    """搜尋列的月份、排序、深度搜尋選項。"""
    choices = "".join(
        f'<option value="{esc(m)}"{" selected" if m == month else ""}>{esc(m)}</option>' for m in notes_index.months()
    )
    return (
        f'<select name="m" title="月份"><option value="">全部月份</option>{choices}</select>'
        f'<select name="sort" title="排序"><option value="time">依時間</option>'
        f'<option value="rank"{" selected" if sort == "rank" else ""}>依相關度</option></select>'
        f'<label class="opt" title="先列出索引結果，再由近到遠串流掃描原始備份（未選月份時掃全部月份），'
        f'可找到工具輸出等精簡筆記沒有的內容">'
        f'<input type="checkbox" name="deep" value="1"{" checked" if deep else ""}> 深度（原始備份）</label>'
    )


def page(title, body, nav="", query="", proj="", order_button=False, month="", sort="time", deep=False):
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
{search_options(month, sort, deep)}<button>搜尋</button></form>{order}
<label><input type="checkbox" id="tg" onchange="flip('notools','tools','','1')"> 工具呼叫</label>
<button id="thm" onclick="flip('dark','theme','dark','light')"></button>
<small title="來源 jsonl → 精簡檔/備份的最後同步時間">{esc(synced)}</small></header>
<script>{JS}</script>
<div class="wrap"><nav>{nav}</nav><main>{body}</main></div>
<script>{TAIL_JS}</script></body></html>"""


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


def marker(query):
    pattern = re.compile(re.escape(esc(query)), re.I)
    return lambda text: pattern.sub(lambda m: f"<mark>{m[0]}</mark>", esc(text))


def raw_link(md_rel, line, query=""):
    return f"/raw?f={quote(md_rel)}&line={line}" + (f"&q={quote(query)}" if query else "")


def index_search(proj, query, month, sort):
    result = notes_index.search(query, month=month, proj=proj, sort=sort)
    mark = marker(query)
    scope = "".join(
        f"、{label}「{esc(value)}」" for label, value in (("月份", month), ("專案", project_name(proj))) if value
    )
    out = [
        f"<p>「{esc(query)}」{scope}：{result['total_sessions']} 段對話、{result['hits']} 則訊息 "
        f"<span class='stat'>（索引查詢 {result['ms']}ms，{'依相關度' if sort == 'rank' else '依時間'}）</span></p>"
    ]
    for item in result["sessions"]:
        out.append(
            f'<div class="row"><span class="dim">{stamp(item["mtime"], "%Y.%m.%d")}</span> '
            f'<a href="/v?f={quote(item["file"])}&q={quote(query)}">{esc(item["title"])}</a>'
            f'<span class="p">{esc(project_name(item["file"].split("/")[0]))} · {item["count"]} 則'
            + (f" · 分數 {item['score']:.2f}" if sort == "rank" else "")
            + "</span></div>"
        )
        for hit in item["hits"]:
            link = f' <a href="{raw_link(item["file"], hit["line"], query)}">原始</a>' if hit["line"] else ""
            out.append(f'<div class="hit"><span class="k">{esc(hit["who"])} {esc(hit["ts"])}</span> {mark(hit["snippet"])}{link}</div>')
    if result["total_sessions"] > len(result["sessions"]):
        out.append(f"<p class='dim'>只列出前 {len(result['sessions'])} 段對話。</p>")
    return "\n".join(out)


def md_for(rel):
    """原始紀錄 rel -> 對應的精簡筆記 rel（找不到回傳 None）。"""
    proj, stem = rel.split("/")[0], raw_store.stem_of(rel)
    page = next((ROOT / proj).glob(f"*_{stem}.md"), None) or next((ROOT / proj).glob(f"*_{stem}-sub.md"), None)
    return page.relative_to(ROOT).as_posix() if page else None


INDEXED_KINDS = ("我", "AI", "我（中途插話）")  # 精簡筆記（索引）已收的種類，深度搜尋不再重複列出


def deep_event_html(event, query, mark, titles):
    """一段、一個月份的深度搜尋結果。titles 在各區塊間共用，同一段對話只查一次標題。"""
    out = [
        f"<h4>{esc(event['month'])}：{event['unique']} 筆</h4>"
        f"<p class='stat'>{event['sessions']} 段對話（{event['store_sessions']} 段讀文字庫）"
        + (f"，掃描 {event['scanned_mb']}MB、原始命中 {event['raw_lines']} 行" if event["raw_lines"] else "")
        + "</p>"
    ]
    for error in event.get("errors", []):
        out.append(f"<p class='dim'>讀取失敗：{esc(error)}</p>")
    for hit in event["hits"]:
        rel = hit["rel"]
        if rel not in titles:
            md = md_for(rel)
            titles[rel] = (md, meta(ROOT / md)["title"] if md else rel)
        md, title = titles[rel]
        link = f"/raw?r={quote(rel)}&line={hit['line']}&q={quote(query)}"
        out.append(
            f'<div class="hit"><span class="k">{esc(hit["kind"])} {esc(hit["ts"])}</span> '
            f'<a href="{link}">{esc(title)}</a> <span class="dim">L{hit["line"]}</span><br>{mark(hit["snippet"])}</div>'
        )
    if event["truncated"]:
        out.append(f"<p class='dim'>只列出最新的 {len(event['hits'])} 筆。</p>")
    return "\n".join(out)


def deep_stream(proj, query, month, skip=()):
    """分段的深度搜尋，邊找邊輸出：A（提問、回答、思考、摘要）→ B（工具呼叫）→ C（工具輸出與子代理）。

    每段裡月份由新到舊、命中依時間由新到舊。區塊以 CSS order 排位，Python 備援依月份完成的順序送出也不會亂。
    同時進行的深度搜尋超過 DEEP_SLOTS 時排隊，避免多個分頁一起查時超過容器的記憶體上限。
    """
    if not DEEP_SLOTS.acquire(blocking=False):
        yield "<p class='stat' id='deep-wait'>前面還有其他深度搜尋在進行，排隊中…</p>"
        if not DEEP_SLOTS.acquire(timeout=DEEP_WAIT):
            yield f"<p class='dim'>排隊超過 {DEEP_WAIT} 秒，已放棄這次深度搜尋，請稍後再試。</p>"
            return
        yield "<style>#deep-wait{display:none}</style>"
    try:
        yield from _deep_body(proj, query, month, skip)
    finally:
        DEEP_SLOTS.release()


def _deep_body(proj, query, month, skip):
    months = [month] if month else raw_store.available_months(proj)
    engine = "Rust 核心" if raw_store.core_binary() else "Python 行程"
    names = dict(raw_store.TIER_NAMES)
    if skip:
        names["A"] = "思考與摘要（提問與回答見上方索引）"
    heads = "".join(
        f'<h3 id="tier-{t}" style="order:{i * 1000}">{esc(names[t])}</h3>' for i, t in enumerate(raw_store.TIERS)
    )
    yield (
        f"<h3>深度搜尋「{esc(query)}」</h3>"
        f"<p class='stat' id='deep-busy'>搜尋中：{len(months)} 個月份，依「{'→'.join(names.values())}」的順序（{engine}）…</p>"
        f"<div class='deep'>{heads}"
    )
    mark, titles, started = marker(query), {}, time.perf_counter()
    totals = dict.fromkeys(raw_store.TIERS, 0)
    try:
        for event in raw_store.deep_events(months, query, proj=proj, limit=300 if month else 100, skip=skip):
            totals[event["tier"]] += event["unique"]
            if not event["unique"] and not event.get("errors"):
                continue
            order = raw_store.TIERS.index(event["tier"]) * 1000 + 1 + months.index(event["month"])
            yield f'<section style="order:{order}">{deep_event_html(event, query, mark, titles)}</section>'
    except (OSError, RuntimeError) as error:
        yield f"<p class='dim'>深度搜尋失敗：{esc(error)}</p>"
    hidden = "".join(f"#tier-{t}{{display:none}}" for t, n in totals.items() if not n)
    summary = "、".join(f"{names[t].split('（')[0]} {n} 筆" for t, n in totals.items())
    yield (
        f"</div><style>#deep-busy{{display:none}}{hidden}</style><p class='stat'>深度搜尋完成：{len(months)} 個月份，"
        f"{summary}，{time.perf_counter() - started:.2f} 秒（{engine}）</p>"
    )


def raw_rel_ok(rel):
    parts = Path(rel).parts
    return bool(rel) and rel.endswith(".jsonl") and ".." not in parts and not Path(rel).is_absolute()


def raw_view(rel, line, query, backup):
    title = rel
    md = md_for(rel)
    if md:
        title = meta(ROOT / md)["title"]
    window = raw_store.read_window(rel, line, prefer_backup=backup)
    mark = marker(query) if query else esc
    base = f"/raw?r={quote(rel)}" + (f"&q={quote(query)}" if query else "") + ("&backup=1" if backup else "")
    nav = (
        f'<a href="{base}&line={max(1, window["start"] - 60)}">← 往前</a> · '
        + (f'<a href="{base}&line={window["end"] + 21}">往後 →</a>' if window["more"] else "已到結尾")
        + (f' · <a href="/v?f={quote(md)}">回到精簡筆記</a>' if md else "")
    )
    out = [
        f"<h2>{esc(title)}</h2><p class='stat'>原始紀錄第 {window['start']}–{window['end']} 行 · 來源：{esc(window['source'])} · "
        f"讀取 {window['ms']}ms · 略過 {window['skipped']} 筆系統記錄</p><p>{nav}</p>"
    ]
    for entry in window["entries"]:
        here = " ←" if entry["line"] == line else ""
        cls = " q" if entry["kind"].startswith("我") else ""
        out.append(
            f'<div class="b" data-h="{esc(entry["kind"])} {esc(entry["ts"])}">'
            f'<div class="h"><span class="k{cls}">{esc(entry["kind"])}</span> <span class="dim">{esc(entry["ts"])} · L{entry["line"]}{here}</span>'
            f' <button onclick="cpb(this)">複製</button></div><pre>{mark(entry["text"])}</pre></div>'
        )
    out.append(f"<p>{nav}</p>")
    return title, "\n".join(out)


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
        member = raw_store.load_manifest()["members"].get(f"{proj}/{sid}.jsonl") if label == "備份" else None
        if member and not inner.exists():
            archive = f"{HOST_DATA}/raw/archive/{member['month']}.tar.xz"
            rows.append(
                f'<div><b>備份</b><code>{esc(archive)}</code>'
                f'<button onclick="cp(this.previousElementSibling.textContent,this)">複製</button>'
                f'<small>封存檔內的 {esc(proj)}/{esc(sid)}.jsonl · '
                f'<a href="/raw?r={quote(f"{proj}/{sid}.jsonl")}&line=1&backup=1">從封存檔開啟</a></small></div>'
            )
            continue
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
        origin = (
            f'<a href="{raw_link(rel, block["line"])}" title="原始紀錄第 {block["line"]} 行：含工具輸出等完整內容">原始</a>'
            if block["line"]
            else ""
        )
        groups[-1][1].append(
            f'<div class="b{" onlytool" if only_tool else ""}" data-h="{esc(header)}">'
            f'<div class="h{" q" if block["who"].startswith("Q") else ""}">{esc(header)} {tags}'
            f'<button onclick="cpb(this)">複製</button>{origin}</div><pre>{"".join(body).rstrip()}</pre></div>'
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

    def send_stream(self, html_page, parts):
        """不帶 Content-Length，邊產生邊送（HTTP/1.0 以關閉連線結束）。
        使用者離開頁面時關閉產生器，背後的掃描行程也會一併結束。"""
        head, tail = html_page.split(BODY)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(head.encode("utf-8"))
            for piece in parts:
                self.wfile.write(piece.encode("utf-8"))
                self.wfile.flush()
            self.wfile.write(tail.encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            parts.close()

    def do_GET(self):
        url = urlparse(self.path)
        args = {k: v[0] for k, v in parse_qs(url.query).items()}
        proj, query = args.get("p", ""), args.get("q", "").strip()
        month = args.get("m", "") if re.fullmatch(r"\d{4}-\d\d", args.get("m", "")) else ""
        sort = "rank" if args.get("sort") == "rank" else "time"
        deep = args.get("deep") == "1"
        if url.path == "/healthz":
            return self.send(200, "ok", "text/plain")
        items = sessions()
        opts = {"month": month, "sort": sort, "deep": deep}
        if url.path == "/":
            limit = int(args["n"]) if args.get("n", "").isdigit() and int(args["n"]) > 0 else 80
            if query and deep:  # 先送索引結果（毫秒級），再串流各月份的深度搜尋
                return self.send_stream(
                    page("對話紀錄", BODY, nav_html(items, proj), query, proj, **opts),
                    self.deep_parts(proj, query, month, sort),
                )
            if not query:
                body = listing(items, proj, limit)
            elif notes_index.ready():
                body = index_search(proj, query, month, sort)
            else:
                body = search(items, proj, query)
            return self.send(200, page("對話紀錄", body, nav_html(items, proj), query, proj, **opts))
        if url.path == "/raw":
            rel = args.get("r", "")
            if not rel and safe_file(args.get("f", "")):
                folder, name = args["f"].split("/", 1)
                rel = f"{folder}/{Path(name).stem[11:]}.jsonl"
            line = int(args["line"]) if args.get("line", "").isdigit() else 1
            if not raw_rel_ok(rel) or not raw_store.locate(rel)[0]:
                return self.send(404, "not found", "text/plain")
            title, body = raw_view(rel, max(1, line), query, args.get("backup") == "1")
            nav = nav_html(items, rel.split("/")[0])
            return self.send(200, page(title, body, nav, query, rel.split("/")[0], **opts))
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

    @staticmethod
    def deep_parts(proj, query, month, sort):
        if notes_index.ready():
            yield "<h3>精簡筆記（索引）</h3>" + index_search(proj, query, month, sort)
            yield from deep_stream(proj, query, month, skip=INDEXED_KINDS)
        else:
            yield from deep_stream(proj, query, month)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    print(f"listening on http://{HOST}:{PORT}  (data: {DATA})", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
