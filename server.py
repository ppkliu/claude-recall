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
- 金鑰與密碼預設遮蔽（redact），包含複製與純文字版；頁首可切換，記在 cookie
- 深色模式、時間順序、工具呼叫顯示與否，都記在瀏覽器 localStorage
"""

import html
import ipaddress
import json
import os
import re
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import localtime, strftime
from urllib.parse import parse_qs, quote, urlparse

import bundle
import codex
import mirror
import notes_index
import raw_store
from notes_index import PASTE, parse
from redact import redact

DATA = Path(os.environ.get("CHAT_OUT", Path.home() / "claude-recall-data")).resolve()
ROOT = DATA / "md"
SRC = Path(os.environ.get("CHAT_SRC", Path.home() / ".claude" / "projects"))
# 容器內路徑和主機路徑不同，畫面上顯示主機路徑，使用者才能直接拿去用
HOST_SRC = os.environ.get("HOST_SRC", str(SRC))
HOST_DATA = os.environ.get("HOST_DATA", str(DATA))
HOST_CODEX = os.environ.get("HOST_CODEX") or str(codex.SESSIONS)
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8787"))
TOOL = "⚙ "
MAX_HITS = 200
# 同時進行的深度搜尋上限。實測（只讀封存檔，容器上限 192MB）：1 個時 anon 峰值 102MB、3 個 151MB、5 個 185MB
DEEP_SLOTS = threading.BoundedSemaphore(max(1, int(os.environ.get("DEEP_CONCURRENT", "2"))))
DEEP_WAIT = 120  # 秒；排隊超過就放棄
PAGE = 100  # 深度搜尋每段、每個月份一次列出的筆數
STALE_HOURS = {"md": 3, "raw": 48}  # 排程每小時、每天各一次；超過就在頁首提示
MIRROR_STALE_HOURS = 48
# 以其他名稱連線（例如反向代理）時要列在這裡，逗號分隔；見 host_ok
ALLOWED_HOSTS = {h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()}
EXPORT_BODY = 1 << 18  # 匯出表單的大小上限
EXPORT_MAX = 500  # 一次最多合併幾段對話
_meta = {}
_view = threading.local()  # 每個請求一個執行緒：這次請求要不要遮蔽金鑰

CSS = """
:root{--bg:#fafaf7;--fg:#222;--panel:#fff;--line:#e4e4e4;--dim:#888;--link:#1a5fb4;--on:#e3ecfa;--q:#a03;--mark:#ffe066;--tag:#eef2f7}
html.dark{--bg:#17181a;--fg:#d8d8d8;--panel:#202226;--line:#33363b;--dim:#8a8f98;--link:#7fb0ff;--on:#2a3550;--q:#ff8a9a;--mark:#7a6400;--tag:#2c3038}
body{margin:0;font:15px/1.6 "Microsoft JhengHei","Noto Sans CJK TC",sans-serif;color:var(--fg);background:var(--bg)}
a{color:var(--link);text-decoration:none}a:hover{text-decoration:underline}
header{position:sticky;top:0;background:var(--panel);border-bottom:1px solid var(--line);padding:8px 16px;display:flex;gap:10px;align-items:center;z-index:2;flex-wrap:wrap}
header form{flex:1 1 560px;display:flex;gap:6px;min-width:240px;flex-wrap:wrap;align-items:center}header button{white-space:nowrap}header input[type=search]{flex:1 1 180px;min-width:120px;padding:5px 8px;font-size:15px;background:var(--bg);color:var(--fg);border:1px solid var(--line)}
.wrap{display:flex}nav{width:260px;flex:none;padding:12px;border-right:1px solid var(--line);font-size:14px;height:calc(100vh - var(--hh,52px));overflow:auto;position:sticky;top:var(--hh,52px);box-sizing:border-box}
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
.warn{color:var(--q);font-size:13px}header select.proj{max-width:180px}
header select{background:var(--bg);color:var(--fg);border:1px solid var(--line);font-size:13px}
.opt{font-size:13px;white-space:nowrap}.h a{font-weight:normal;font-size:12px}
.k{font-weight:bold;color:var(--dim);font-size:13px}.k.q{color:var(--q)}.stat{font-size:13px;color:var(--dim)}
.exp{font-size:14px;margin:6px 0;border:1px solid var(--line);background:var(--panel);border-radius:4px;padding:4px 10px}.exp summary{cursor:pointer}
.exp form,.bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:6px 0}.exp select,.bar select,.bar input{background:var(--bg);color:var(--fg);border:1px solid var(--line);font-size:13px}
.exp:not([open])~.msgs .pick{display:none}.bar{position:sticky;bottom:0;background:var(--panel);border:1px solid var(--line);border-radius:4px;padding:8px 12px;margin-top:12px}.bar[hidden]{display:none}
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
const hh=()=>document.documentElement.style.setProperty('--hh',document.querySelector('header').offsetHeight+'px');
addEventListener('resize',hh);
function mask(on){document.cookie='mask='+(on?1:0)+';path=/;max-age=31536000;samesite=strict';location.reload()}
label();hh();
"""

# 放在頁尾：串流輸出時，頁首的按鈕要先能用，捲到第一個標記則要等內容都到了
TAIL_JS = """
const m=document.querySelector('pre mark');if(m)m.scrollIntoView({block:'center'});
// 對話頁：勾選訊息，送出時只帶看得到的勾選
const X=document.getElementById('exp1');
if(X){const picks=()=>[...document.querySelectorAll('.msgs .pick:checked')].filter(b=>b.offsetParent),n=document.getElementById('picked');
 const show=()=>{const k=picks().length;n.textContent=k?`只匯出勾選的 ${k} 則`:'沒有勾選：匯出整段對話'};
 addEventListener('change',show);document.getElementById('tg').addEventListener('change',()=>setTimeout(show));
 document.getElementById('unpick').onclick=()=>{document.querySelectorAll('.msgs .pick').forEach(b=>b.checked=false);show()};
 X.onsubmit=()=>{X.elements.pick.value=picks().map(b=>b.value).join(',')};show()}
// 列表與搜尋結果：勾選的對話記在這個分頁，換頁或換關鍵字後仍保留
const Y=document.getElementById('expn');
if(Y){const load=()=>JSON.parse(sessionStorage.picked||'[]'),boxes=()=>document.querySelectorAll('main .pick[data-f]');
 const draw=()=>{const s=load();boxes().forEach(b=>b.checked=s.includes(b.dataset.f));Y.hidden=!s.length;
  document.getElementById('count').textContent=`已勾選 ${s.length} 段`};
 addEventListener('change',e=>{const f=e.target.dataset&&e.target.dataset.f;if(!f)return;const s=new Set(load());
  e.target.checked?s.add(f):s.delete(f);sessionStorage.picked=JSON.stringify([...s]);draw()});
 document.getElementById('unpick').onclick=()=>{sessionStorage.removeItem('picked');draw()};
 Y.onsubmit=()=>{Y.elements.f.value=load().join('\\n')};addEventListener('pageshow',draw);draw()}
"""
BODY = "\0body\0"


def esc(text):
    return html.escape(str(text), quote=True)


def shown(text):
    """要顯示或複製的對話內容：預設遮蔽金鑰。"""
    return redact(str(text)) if getattr(_view, "mask", True) else str(text)


def cut_shown(snippet):
    """深度搜尋的片段可能從金鑰中間切開，開頭的長字串也要遮蔽。"""
    return shown("…" + snippet)[1:]


def esc_text(text):
    return esc(shown(text))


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


def first_stamp(path):
    """筆記第一則訊息的時間；合併匯出時用來排序。"""
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if (match := notes_index.HEAD.match(line)) and match[2]:
                return match[2], match[3]
    return "", ""


def as_text(title, blocks):
    lines, day = [shown(title), ""], ""
    for block in blocks:
        if block["date"] != day:
            day = block["date"]
            lines += ["", day.replace("-", ".")]
        lines += [f"{block['who']} {block['time']}:", shown(block["text"]), ""]
    return "\n".join(lines)


def sync_state():
    try:
        return json.loads((DATA / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def warnings(state, now=None):
    """同步停擺、打包失敗或封存驗證失敗時的提示；排程失敗時沒有其他地方看得到。"""
    now, out = now or datetime.now().astimezone(), []
    if not os.access(DATA, os.W_OK):
        out.append(f"資料目錄無法寫入，對話不會更新：{HOST_DATA}（請確認擁有者與 UID／GID 設定相同）")
    for key, name in (("md", "精簡檔同步"), ("raw", "完整備份")):
        try:
            hours = (now - datetime.fromisoformat(state[key])).total_seconds() / 3600
        except (KeyError, TypeError, ValueError):
            continue
        if hours > STALE_HOURS[key]:
            out.append(f"{name}已 {hours:.0f} 小時沒有更新")
    if mirror.enabled() and (second := state.get("mirror")):
        if problem := second.get("error"):
            out.append(f"第二份備份失敗：{problem}")
        elif failed := second.get("failed"):
            out.append(f"第二份備份有 {len(failed)} 個檔案失敗（詳見 export.log）")
        elif (done := second.get("time")) and (
            (now - datetime.fromisoformat(done)).total_seconds() > MIRROR_STALE_HOURS * 3600
        ):
            out.append(f"第二份備份超過 {MIRROR_STALE_HOURS} 小時沒有更新")
        if bad := second.get("bad"):
            out.append(f"第二份備份驗證有 {len(bad)} 項不一致")
    if failed := (state.get("pack") or {}).get("failed"):
        out.append(f"封存失敗：{'、'.join(sorted(failed))}（詳見 export.log）")
    if bad := (state.get("verify") or {}).get("bad"):
        out.append(f"封存檔驗證有 {len(bad)} 項不一致")
    return out


def search_options(month, sort, deep, proj="", items=()):
    """搜尋列的專案、月份、排序、深度搜尋選項。"""
    names = [p["name"] for p in projects(items)]
    if proj and proj not in names:
        names.insert(0, proj)
    folders = "".join(
        f'<option value="{esc(n)}"{" selected" if n == proj else ""}>{esc(project_name(n))}</option>' for n in names
    )
    choices = "".join(
        f'<option value="{esc(m)}"{" selected" if m == month else ""}>{esc(m)}</option>' for m in notes_index.months()
    )
    return (
        f'<select name="p" title="專案" class="proj"><option value="">全部專案</option>{folders}</select>'
        f'<select name="m" title="月份"><option value="">全部月份</option>{choices}</select>'
        f'<select name="sort" title="排序"><option value="time">依時間</option>'
        f'<option value="rank"{" selected" if sort == "rank" else ""}>依相關度</option></select>'
        f'<label class="opt" title="先列出索引結果，再分段串流深度搜尋的結果（未選月份時搜全部月份），'
        f'可找到思考、工具輸出等精簡筆記沒有的內容">'
        f'<input type="checkbox" name="deep" value="1"{" checked" if deep else ""}> 深度（原始備份）</label>'
    )


def page(title, body, nav="", query="", proj="", order_button=False, month="", sort="time", deep=False, items=()):
    scope = f"「{esc(project_name(proj))}」內" if proj else "全部"
    order = '<button id="ord" onclick="flip(\'rev\',\'order\',\'desc\',\'asc\')"></button>' if order_button else ""
    state = sync_state()
    second = (state.get("mirror") or {}).get("time") if mirror.enabled() else None
    synced = " · ".join(
        f"{name} {value[5:16].replace('T', ' ')}"
        for name, value in (("精簡檔同步", state.get("md")), ("備份", state.get("raw")), ("第二份", second))
        if value
    )
    alerts = "".join(f'<b class="warn">⚠ {esc(text)}</b>' for text in warnings(state))
    masked = getattr(_view, "mask", True)
    return f"""<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc_text(title)}</title>
<style>{CSS}</style><script>{PREFS}</script></head><body>
<header><a href="/"><b>對話紀錄</b></a><form action="/">
<input type="search" name="q" value="{esc(query)}" placeholder="搜尋{scope}對話…">
{search_options(month, sort, deep, proj, items)}<button>搜尋</button></form>{order}
<label><input type="checkbox" id="tg" onchange="flip('notools','tools','','1')"> 工具呼叫</label>
<label title="API key、token、密碼等以 … 取代，複製的內容也一樣；不影響檔案"><input type="checkbox" onchange="mask(this.checked)"{" checked" if masked else ""}> 遮蔽金鑰</label>
<button id="thm" onclick="flip('dark','theme','dark','light')"></button>
<small title="來源 jsonl → 精簡檔/備份的最後同步時間">{esc(synced)}</small>{alerts}</header>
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
            f'{pick_box(item["rel"])}{origin_tag(item["rel"])}<a href="/v?f={quote(item["rel"])}">{esc_text(item["title"])}</a>{tag}</div>'
        )
    if len(shown) > limit:
        more = f"/?n={limit * 3}" + (f"&p={quote(proj)}" if proj else "")
        out.append(f'<p><a href="{more}">顯示更多（共 {len(shown)} 段）</a></p>')
    return "\n".join([*out, export_bar()]) if out else "<p>還沒有匯出的對話。</p>"


def marker(query):
    pattern = re.compile(re.escape(esc(query)), re.I)
    return lambda text: pattern.sub(lambda m: f"<mark>{m[0]}</mark>", esc_text(text))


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
            f'{pick_box(item["file"])}{origin_tag(item["file"])}<a href="/v?f={quote(item["file"])}&q={quote(query)}">{esc_text(item["title"])}</a>'
            f'<span class="p">{esc(project_name(item["file"].split("/")[0]))} · {item["count"]} 則'
            + (f" · 分數 {item['score']:.2f}" if sort == "rank" else "")
            + "</span></div>"
        )
        for hit in item["hits"]:
            link = f' <a href="{raw_link(item["file"], hit["line"], query)}">原始</a>' if hit["line"] else ""
            out.append(f'<div class="hit"><span class="k">{esc(hit["who"])} {esc(hit["ts"])}</span> {mark(hit["snippet"])}{link}</div>')
    if result["total_sessions"] > len(result["sessions"]):
        out.append(f"<p class='dim'>只列出前 {len(result['sessions'])} 段對話。</p>")
    if result["sessions"]:
        out.append(export_bar())
    return "\n".join(out)


def pick_box(rel):
    return f'<input type="checkbox" class="pick" data-f="{esc(rel)}" title="勾選後可合併匯出"> '


def export_options(subagents=True):
    """匯出表單共用的選項。"""
    levels = "".join(f'<option value="{k}">{v}</option>' for k, v in bundle.LEVELS.items())
    formats = "".join(f'<option value="{k}">{v}</option>' for k, v in bundle.FORMATS.items())
    sub = '<label><input type="checkbox" name="sub" value="1"> 含子代理</label>' if subagents else ""
    return (
        f'<select name="level" title="重點：提問與每一輪的最後回答；一般：再加中間說明；完整：再加工具呼叫">{levels}</select>'
        f'<select name="fmt" title="格式">{formats}</select>{sub}'
        '<select name="mask" title="依規則遮蔽，少見的格式可能漏掉"><option value="1">遮蔽金鑰</option>'
        '<option value="0">不遮蔽金鑰</option></select>'
        "<button>下載</button>"
    )


def export_bar():
    """列表與搜尋結果下方的合併匯出列，有勾選才顯示。"""
    return (
        '<form id="expn" class="bar" method="post" action="/export" hidden><input type="hidden" name="f">'
        '<b id="count"></b><input name="title" placeholder="文件標題（可不填）" maxlength="80">'
        f'{export_options()}<button type="button" id="unpick">清除勾選</button>'
        '<small class="dim">依時間合併成一份文件；分享前請再檢查是否有金鑰</small></form>'
    )


def subagent_notes(rel):
    """主對話筆記 rel 底下的子代理筆記。"""
    source = raw_rel(rel)
    if "/subagents/" in source:
        return []
    prefix = f"{source.removesuffix('.jsonl')}/subagents/"
    return [n for r in raw_store.all_sessions() if r.startswith(prefix) and (n := md_for(r))]


def host_ok(value):
    """只接受 localhost、IP 位址與 ALLOWED_HOSTS。

    惡意網站可以把自己的網域改指到 127.0.0.1（DNS 重新綁定），讓瀏覽器把本機的對話當成它的內容讀走；
    這時 Host 一定是它的網域名稱，不會是 IP 或 localhost。
    """
    try:
        name = (urlparse(f"//{value}").hostname or "").rstrip(".")
    except ValueError:
        return False
    if name == "localhost" or name in ALLOWED_HOSTS:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def origin_tag(path):
    """Codex 的對話加上標籤，和同一個專案的其他對話區分。"""
    return '<span class="tag">Codex</span> ' if f"_{codex.PREFIX}" in path else ""


def raw_rel(md_rel):
    """精簡筆記 rel -> 原始紀錄 rel。子代理的紀錄在主對話的子目錄裡，要從已知的紀錄找。"""
    proj, name = md_rel.split("/", 1)
    stem = Path(name).stem[11:]
    if not stem.endswith("-sub"):
        return f"{proj}/{stem}.jsonl"
    stem = stem.removesuffix("-sub")
    return next(
        (r for r in raw_store.all_sessions() if r.startswith(f"{proj}/") and "/subagents/" in r and raw_store.stem_of(r) == stem),
        f"{proj}/{stem}.jsonl",
    )


def parent_html(rel):
    """子代理對話所屬的主對話連結；主對話本身回傳空字串。"""
    if "/subagents/" not in rel:
        return ""
    proj, sid = rel.split("/")[:2]
    md = md_for(f"{proj}/{sid}.jsonl")
    if not md:
        return "<p class='dim'>子代理對話（找不到所屬的主對話）</p>"
    return f"<p class='dim'>子代理對話，所屬主對話：<a href=\"/v?f={quote(md)}\">{esc_text(meta(ROOT / md)['title'])}</a></p>"


def md_for(rel):
    """原始紀錄 rel -> 對應的精簡筆記 rel（找不到回傳 None）。"""
    proj, stem = rel.split("/")[0], raw_store.stem_of(rel)
    page = next((ROOT / proj).glob(f"*_{stem}.md"), None) or next((ROOT / proj).glob(f"*_{stem}-sub.md"), None)
    return page.relative_to(ROOT).as_posix() if page else None


INDEXED_KINDS = ("我", "AI", "我（中途插話）")  # 精簡筆記（索引）已收的種類，深度搜尋不再重複列出


def deep_event_html(event, query, mark, titles, more=""):
    """一段、一個月份的深度搜尋結果。titles 在各區塊間共用，同一段對話只查一次標題。more：其餘結果的連結。"""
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
            f'<a href="{link}">{esc_text(title)}</a> <span class="dim">L{hit["line"]}</span><br>{mark(cut_shown(hit["snippet"]))}</div>'
        )
    if event["truncated"]:
        out.append(f"<p class='dim'>只列出最新的 {len(event['hits'])} 筆。{more}</p>")
    return "\n".join(out)


def deep_stream(proj, query, month, skip=()):
    """分段的深度搜尋，邊找邊輸出：A（提問、回答、思考、摘要）→ B（工具呼叫）→ C（工具輸出與子代理）。

    每段裡月份由新到舊、命中依時間由新到舊。區塊以 CSS order 排位，Python 備援依月份完成的順序送出也不會亂。
    """
    yield from _queued(_deep_body(proj, query, month, skip))


def _queued(parts):
    """同時進行的深度搜尋超過 DEEP_SLOTS 時排隊，避免多個分頁一起查時超過容器的記憶體上限。"""
    if not DEEP_SLOTS.acquire(blocking=False):
        yield "<p class='stat' id='deep-wait'>前面還有其他深度搜尋在進行，排隊中…</p>"
        if not DEEP_SLOTS.acquire(timeout=DEEP_WAIT):
            yield f"<p class='dim'>排隊超過 {DEEP_WAIT} 秒，已放棄這次深度搜尋，請稍後再試。</p>"
            return
        yield "<style>#deep-wait{display:none}</style>"
    try:
        yield from parts
    finally:
        DEEP_SLOTS.release()


def deep_link(proj, query, month, tier, offset):
    return f"/?q={quote(query)}&p={quote(proj)}&m={month}&deep=1&t={tier}&o={offset}"


def deep_page(proj, query, month, tier, offset, skip=()):
    """單一月份、單一段的某一頁。去重跨段進行，所以照常搜尋三段，只取出需要的部分。"""
    yield from _queued(_deep_page(proj, query, month, tier, offset, skip))


def _deep_page(proj, query, month, tier, offset, skip):
    back = f"/?q={quote(query)}&p={quote(proj)}&m={month}&deep=1"
    yield (
        f"<h3>深度搜尋「{esc(query)}」· {esc(month)} · {esc(raw_store.TIER_NAMES[tier])}</h3>"
        f"<p><a href='{back}'>← 回到這個月份的全部結果</a></p>"
    )
    try:
        for event in raw_store.deep_events([month], query, proj=proj, limit=offset + PAGE, skip=skip):
            if event["tier"] != tier:
                continue
            total, hits = event["unique"], event["hits"][offset:]
            links = []
            if offset:
                links.append(f'<a href="{deep_link(proj, query, month, tier, max(0, offset - PAGE))}">← 較新的</a>')
            if offset + PAGE < total:
                links.append(f'<a href="{deep_link(proj, query, month, tier, offset + PAGE)}">較舊的 →</a>')
            span = f"第 {offset + 1}–{offset + len(hits)} 筆，共 {total} 筆" if hits else f"沒有更多結果，共 {total} 筆"
            nav = f"<p>{span}{' · ' if links else ''}{' · '.join(links)}</p>"
            yield nav + deep_event_html({**event, "hits": hits, "truncated": False}, query, marker(query), {}) + nav
    except (OSError, RuntimeError) as error:
        yield f"<p class='dim'>深度搜尋失敗：{esc(error)}</p>"


def _deep_body(proj, query, month, skip):
    targets = raw_store.month_targets(proj)
    months = [month] if month else raw_store.available_months(targets=targets)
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
        for event in raw_store.deep_events(months, query, proj=proj, limit=PAGE, skip=skip, targets=targets):
            totals[event["tier"]] += event["unique"]
            if not event["unique"] and not event.get("errors"):
                continue
            order = raw_store.TIERS.index(event["tier"]) * 1000 + 1 + months.index(event["month"])
            more = f'<a href="{deep_link(proj, query, event["month"], event["tier"], PAGE)}">看其餘的 →</a>'
            yield f'<section style="order:{order}">{deep_event_html(event, query, mark, titles, more)}</section>'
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
    mark = marker(query) if query else esc_text
    base = f"/raw?r={quote(rel)}" + (f"&q={quote(query)}" if query else "") + ("&backup=1" if backup else "")
    nav = (
        f'<a href="{base}&line={max(1, window["start"] - 60)}">← 往前</a> · '
        + (f'<a href="{base}&line={window["end"] + 21}">往後 →</a>' if window["more"] else "已到結尾")
        + (f' · <a href="/v?f={quote(md)}">回到精簡筆記</a>' if md else "")
    )
    out = [
        f"<h2>{esc_text(title)}</h2>{parent_html(rel)}<p class='stat'>原始紀錄第 {window['start']}–{window['end']} 行 · 來源：{esc(window['source'])} · "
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
            f'{pick_box(item["rel"])}<a href="/v?f={quote(item["rel"])}&q={quote(query)}">{esc_text(item["title"])}</a>'
            f'<span class="p">{esc(project_name(item["proj"]))}</span></div>'
        )
        for line in lines:
            out.append(f'<div class="hit">{pattern.sub(lambda m: f"<mark>{m[0]}</mark>", esc_text(line[:300]))}</div>')
        if hits >= MAX_HITS:
            out.append(f"<p class='dim'>只列出前 {MAX_HITS} 段對話。</p>")
            break
    return f"<p>「{esc(query)}」找到 {hits} 段對話</p>" + "\n".join([*out, export_bar()] if out else [])


def paths_html(path):
    """原始 jsonl、精簡檔、gzip 備份三個位置與各自的修改時間。"""
    proj, rel = path.parent.name, raw_rel(path.relative_to(ROOT).as_posix())
    source = raw_store.source_path(rel) or SRC / rel
    where = f"{HOST_SRC}/{rel}"
    if codex.is_codex(rel):
        where = f"{HOST_CODEX}/{source.relative_to(codex.SESSIONS).as_posix()}" if source.exists() else f"{HOST_CODEX}（{rel}）"
    src_time = source.stat().st_mtime if source.exists() else 0
    rows = []
    for label, inner, shown, missing in (
        ("原始", source, where, "已被清除（只剩備份）"),
        ("精簡", path, f"{HOST_DATA}/md/{proj}/{path.name}", ""),
        ("備份", DATA / "raw" / f"{rel}.gz", f"{HOST_DATA}/raw/{rel}.gz", "尚未備份（每天 03:30）"),
    ):
        member = raw_store.load_manifest()["members"].get(rel) if label == "備份" else None
        if member and not inner.exists():
            archive = f"{HOST_DATA}/raw/archive/{member['month']}.tar.xz"
            rows.append(
                f'<div><b>備份</b><code>{esc(archive)}</code>'
                f'<button onclick="cp(this.previousElementSibling.textContent,this)">複製</button>'
                f'<small>封存檔內的 {esc(rel)} · '
                f'<a href="/raw?r={quote(rel)}&line=1&backup=1">從封存檔開啟</a></small></div>'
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
        f"<h2>{esc_text(title)}</h2>{parent_html(raw_rel(rel))}<p class='dim'>{esc(project_name(path.parent.name))} · "
        f"<button onclick='cpall(this)'>複製全部</button> <a href='/txt?f={quote(rel)}'>純文字</a></p>"
        + paths_html(path)
        + '<details class="exp"><summary>匯出</summary><form id="exp1" method="post" action="/export">'
        f'<input type="hidden" name="f" value="{esc(rel)}"><input type="hidden" name="pick">'
        f'{export_options(bool(subagent_notes(rel)))}<button type="button" id="unpick">清除勾選</button>'
        '<b id="picked"></b><small class="dim">勾選下方的訊息可只匯出那幾則；分享前請再檢查是否有金鑰</small></form></details>'
    )
    groups = []
    for index, block in enumerate(blocks):
        if not groups or groups[-1][0] != block["date"]:
            groups.append((block["date"], []))
        rows = shown(block["text"]).split("\n")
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
            f'<div class="h{" q" if block["who"].startswith("Q") else ""}"><input type="checkbox" class="pick" value="{index}" title="匯出這一則">{esc(header)} {tags}'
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

    def refused(self):
        """Host 不是本機時拒絕；見 host_ok。"""
        host = self.headers.get("Host")
        if host is None or host_ok(host):
            return False
        self.send(403, "不接受這個網址名稱；請用 localhost，或把名稱加到 ALLOWED_HOSTS", "text/plain")
        return True

    def do_POST(self):
        if self.refused():
            return None
        origin = self.headers.get("Origin")
        if origin is not None and urlparse(origin).netloc != self.headers.get("Host"):
            return self.send(403, "不接受其他網站送出的表單", "text/plain")
        if urlparse(self.path).path != "/export":
            return self.send(404, "not found", "text/plain")
        size = self.headers.get("Content-Length", "")
        if not size.isdigit() or int(size) > EXPORT_BODY:
            left = min(int(size), EXPORT_BODY * 8) if size.isdigit() else 0
            while left > 0 and (piece := self.rfile.read(min(left, 1 << 16))):  # 先收完，瀏覽器才看得到訊息
                left -= len(piece)
            return self.send(413, "勾選的內容太多", "text/plain")
        raw = self.rfile.read(int(size)).decode("utf-8", "replace")
        return self.export({k: v[0] for k, v in parse_qs(raw).items()})

    def export(self, args):
        """表單 f：一段對話，或以換行分隔的多段對話；pick：只匯出這幾則（限單段對話）。"""
        rels = list(dict.fromkeys(args.get("f", "").split()))
        paths = [safe_file(rel) for rel in rels]
        if not paths or None in paths:
            return self.send(404, "找不到對話", "text/plain")
        if len(paths) > EXPORT_MAX:
            return self.send(413, f"一次最多匯出 {EXPORT_MAX} 段對話", "text/plain")
        pick = args.get("pick", "")
        if pick and (len(paths) > 1 or not re.fullmatch(r"\d{1,6}(,\d{1,6})*", pick)):
            return self.send(400, "勾選的訊息格式不正確", "text/plain")
        picked = {int(n) for n in pick.split(",")} if pick else None
        level = args.get("level") if args.get("level") in bundle.LEVELS else "key"
        fmt = args.get("fmt") if args.get("fmt") in bundle.FORMATS else "md"
        groups = []
        for path in paths:
            subs = subagent_notes(path.relative_to(ROOT).as_posix()) if args.get("sub") == "1" else []
            groups.append([path, *(ROOT / rel for rel in subs)])
        many = sum(map(len, groups)) > 1
        writer = bundle.Writer(fmt, level, args.get("mask") != "0", args.get("title", ""), many)
        try:
            for group in sorted(groups, key=lambda g: first_stamp(g[0])):
                for path in group:
                    title, blocks = parse(path)
                    name = f"子代理：{title}" if path.stem.endswith("-sub") else title
                    writer.add(name, project_name(path.parent.name), blocks, picked if path == paths[0] else None)
            if not writer.toc:
                return self.send(400, "選到的內容沒有文字可以匯出；可改選「完整」", "text/plain")
            return self.download(writer)
        finally:
            writer.close()

    def download(self, writer):
        chunks = writer.chunks()
        first = next(chunks)  # 標題在這時定案，檔名才會正確
        kind = "markdown" if writer.fmt == "md" else "plain"
        self.send_response(200)
        self.send_header("Content-Type", f"text/{kind}; charset=utf-8")
        self.send_header(
            "Content-Disposition",
            f"attachment; filename=\"export.{writer.fmt}\"; filename*=UTF-8''{quote(writer.filename(), safe='')}",
        )
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(first)
            for piece in chunks:
                self.wfile.write(piece)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.refused():
            return None
        url = urlparse(self.path)
        args = {k: v[0] for k, v in parse_qs(url.query).items()}
        proj, query = args.get("p", ""), args.get("q", "").strip()
        month = args.get("m", "") if re.fullmatch(r"\d{4}-\d\d", args.get("m", "")) else ""
        sort = "rank" if args.get("sort") == "rank" else "time"
        deep = args.get("deep") == "1"
        tier = args.get("t") if args.get("t") in raw_store.TIERS else ""
        offset = int(args["o"]) if re.fullmatch(r"\d{1,6}", args.get("o", "")) else 0
        _view.mask = not re.search(r"(?:^|;\s*)mask=0(?:;|$)", self.headers.get("Cookie", ""))
        if url.path == "/healthz":
            return self.send(200, "ok", "text/plain")
        items = sessions()
        opts = {"month": month, "sort": sort, "deep": deep, "items": items}
        if url.path == "/":
            limit = int(args["n"]) if args.get("n", "").isdigit() and int(args["n"]) > 0 else 80
            if query and deep:  # 先送索引結果（毫秒級），再串流各月份的深度搜尋
                skip = INDEXED_KINDS if notes_index.ready() else ()
                parts = (
                    deep_page(proj, query, month, tier, offset, skip)
                    if tier and month
                    else self.deep_parts(proj, query, month, sort)
                )
                return self.send_stream(page("對話紀錄", BODY, nav_html(items, proj), query, proj, **opts), parts)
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
                rel = raw_rel(args["f"])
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
            return self.send(200, page(title, body, nav, query, path.parent.name, order_button=True, items=items))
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
