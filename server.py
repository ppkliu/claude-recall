#!/usr/bin/env python3
"""對話紀錄瀏覽器：只用標準函式庫，常駐記憶體約 20MB。

- 首頁：對話依最後對話時間排序，可依專案篩選
- 左側邊欄：對話標題，滑鼠停留時顯示完整標題、更新時間與專案
- 對話頁：仿 .txt 的純文字格式，預設最新訊息在上；每段與全文都有「複製」
- 搜尋：SQLite FTS5 trigram 索引（notes_index），可依月份、專案篩選，依時間或相關度排序；
  沒有索引時退回逐檔掃描
- 深度搜尋：先送出索引結果，再分段串流：A 思考與摘要 → B 工具呼叫 → C 工具輸出與子代理；
  每段裡月份與命中都依時間由新到舊。Rust 核心（recall-core）讀搜尋文字庫，沒有或過期時掃描原始備份；
  沒有核心時退回 Python 行程
- 原始內容：每則訊息可連到原始紀錄的那一行，從文字庫（或備份）只讀出附近的記錄
- 金鑰與密碼預設遮蔽（redact），包含複製與純文字版；頁首可切換，記在 cookie
- Markdown 顯示：回答排版後顯示（mdhtml），提問維持純文字；複製的仍是原文。頁首可切換，記在 cookie
- 頁首的「同步」立即執行一次匯出；匯出可選整個專案或月份
- 左側邊欄可拖曳分隔線調整寬度，最小收合成一排圖示
- 對話頁預設展開最上面 20 則，其餘摺疊成時間與開頭幾句，可逐則或全部展開、摺疊
- 深色模式、時間順序、工具呼叫顯示與否、側邊欄寬度，都記在瀏覽器 localStorage
"""

import html
import ipaddress
import json
import os
import re
import subprocess
import sys
import threading
import time
import zlib
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import localtime, strftime
from urllib.parse import parse_qs, quote, urlparse

import bundle
import codex
import mdhtml
import mirror
import notes_index
import raw_store
from notes_index import PASTE, heading, parse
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
NAV_MAX = 100  # 側邊欄最多列出幾段對話，其餘在首頁看
OPEN_FIRST = 20  # 對話頁預設展開幾則，其餘摺疊
PREVIEW = 200  # 摺疊時顯示的開頭字數
ONE_LINE = 90  # 一行約可顯示的半形字數，用來判斷訊息是否需要摺疊
EXPORT_BODY = 1 << 18  # 匯出表單的大小上限
EXPORT_MAX = 500  # 一次最多勾選幾段對話
SYNC = threading.Lock()  # 同時只執行一個網頁觸發的同步
SYNC_WAIT = 300  # 秒
_meta = {}
_view = threading.local()  # 每個請求一個執行緒：這次請求要不要遮蔽金鑰

CSS = """
:root{--bg:#fafaf7;--fg:#222;--panel:#fff;--line:#e4e4e4;--dim:#888;--link:#1a5fb4;--on:#e3ecfa;--q:#a03;--mark:#ffe066;--tag:#eef2f7;--code:#f4f4f1}
html.dark{--bg:#17181a;--fg:#d8d8d8;--panel:#202226;--line:#33363b;--dim:#8a8f98;--link:#7fb0ff;--on:#2a3550;--q:#ff8a9a;--mark:#7a6400;--tag:#2c3038;--code:#2a2d32}
body{margin:0;font:15px/1.6 "Microsoft JhengHei","Noto Sans CJK TC",sans-serif;color:var(--fg);background:var(--bg)}
a{color:var(--link);text-decoration:none}a:hover{text-decoration:underline}
header{position:sticky;top:0;background:var(--panel);border-bottom:1px solid var(--line);padding:8px 16px;display:flex;gap:10px;align-items:center;z-index:2;flex-wrap:wrap}
header form{flex:1 1 560px;display:flex;gap:6px;min-width:240px;flex-wrap:wrap;align-items:center}header button{white-space:nowrap}header input[type=search]{flex:1 1 180px;min-width:120px;padding:5px 8px;font-size:15px;background:var(--bg);color:var(--fg);border:1px solid var(--line)}
.wrap{display:flex}nav{width:var(--nav,260px);max-width:60vw;flex:none;padding:12px;font-size:14px;height:calc(100vh - var(--hh,52px));overflow:auto;position:sticky;top:var(--hh,52px);box-sizing:border-box}
nav a{display:flex;gap:8px;align-items:center;padding:3px 6px;border-radius:6px;white-space:nowrap}nav a:hover{background:var(--tag);text-decoration:none}nav a.on{background:var(--on)}
nav a span{flex:1;overflow:hidden;text-overflow:ellipsis}nav i{flex:none;width:24px;height:24px;border-radius:6px;font:bold 12px/24px sans-serif;text-align:center;color:#fff;background:hsl(var(--h) 45% 42%)}nav i.all{background:var(--dim)}
#fold{border:0;background:none;color:var(--dim);font-size:16px;line-height:24px;padding:0 10px;margin-bottom:4px;border-radius:6px}#fold:hover{background:var(--tag)}
#split{flex:none;width:7px;height:calc(100vh - var(--hh,52px));position:sticky;top:var(--hh,52px);cursor:col-resize;touch-action:none;background:linear-gradient(var(--line),var(--line)) center/1px 100% no-repeat}
#split:hover,#split:focus-visible,#split.drag{background:linear-gradient(var(--link),var(--link)) center/3px 100% no-repeat;outline:0}
html.mini nav{width:52px;padding:12px 8px;scrollbar-width:none}html.mini nav span,html.mini nav small{display:none}html.mini nav .grp{font-size:0;height:1px;padding:0;margin:6px 4px;background:var(--line)}
.grp{font-size:12px;color:var(--dim);padding:10px 6px 2px}
#tip{position:fixed;z-index:5;max-width:min(360px,60vw);background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:8px 12px;box-shadow:0 4px 16px #0004;font-size:13px;pointer-events:none;overflow-wrap:anywhere}#tip b{display:block;font-size:14px}#tip div{white-space:pre-line;color:var(--dim)}#tip[hidden]{display:none}html.mini #fold{padding:0;width:36px}
small,.dim{color:var(--dim)}main{flex:1;padding:12px 24px;max-width:1100px;min-width:0;overflow-wrap:anywhere}
.day{margin:18px 0 4px;font-weight:bold;color:var(--dim)}.row{padding:2px 0}.row .p{color:var(--dim);font-size:13px;margin-left:8px}
pre{white-space:pre-wrap;word-break:break-word;margin:0 0 14px;font:14px/1.6 Consolas,"Noto Sans Mono CJK TC",monospace;background:var(--panel);border:1px solid var(--line);padding:8px 10px;border-radius:4px}
.h{font-weight:bold;margin-top:6px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}.h.q{color:var(--q)}
.tag{font-weight:normal;font-size:12px;background:var(--tag);border:1px solid var(--line);border-radius:10px;padding:0 8px;color:var(--dim)}
button{font-size:12px;padding:1px 8px;cursor:pointer;background:var(--panel);color:var(--fg);border:1px solid var(--line);border-radius:3px}
.t{color:var(--dim)}html.notools .t,html.notools .onlytool{display:none}
mark{background:var(--mark);color:inherit}.hit{margin:2px 0 2px 16px;font-size:14px}
.msgs,.items{display:flex;flex-direction:column}html.rev .msgs,html.rev .items{flex-direction:column-reverse}
.paths{font-size:13px;border-bottom:1px solid var(--line);padding:6px 0;margin-bottom:4px}
.paths div{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap}.paths code{word-break:break-all}
.warn{color:var(--q);font-size:13px}header select.proj{max-width:180px}
header select{background:var(--bg);color:var(--fg);border:1px solid var(--line);font-size:13px}
.opt{font-size:13px;white-space:nowrap}.h a{font-weight:normal;font-size:12px}
.k{font-weight:bold;color:var(--dim);font-size:13px}.k.q{color:var(--q)}.stat{font-size:13px;color:var(--dim)}
.c>.md{background:var(--panel);border:1px solid var(--line);padding:8px 12px;border-radius:4px;margin:0 0 14px}.md .t{font:13px/1.6 Consolas,"Noto Sans Mono CJK TC",monospace}pre[hidden]{display:none}
.lim{display:none}form:has(option[value=ai]:checked) .lim{display:inline}.lim input{width:90px}
.exp{font-size:14px;margin:6px 0;border:1px solid var(--line);background:var(--panel);border-radius:4px;padding:4px 10px}.exp summary{cursor:pointer}
.exp form,.bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:6px 0}.exp select,.bar select,.bar input{background:var(--bg);color:var(--fg);border:1px solid var(--line);font-size:13px}
.exp:not([open])~.msgs .pick{display:none}
.folds{position:sticky;top:var(--hh,52px);z-index:1;background:var(--bg);display:flex;gap:8px;align-items:center;padding:6px 0;font-size:13px}
.h .fd{flex:none;width:26px;height:26px;padding:0;border-radius:6px;background:var(--tag);display:inline-flex;align-items:center;justify-content:center}.h .fd:hover,.folds button:hover{border-color:var(--link);color:var(--link)}
.one .fd,html.notools .onet .fd{visibility:hidden}.folds button{font-size:14px;padding:3px 12px;border-radius:6px;display:inline-flex;gap:8px;align-items:center}
.cv{width:7px;height:7px;border:solid;border-width:0 2.5px 2.5px 0;transform:translateY(-2px) rotate(45deg)}.fold .fd .cv,.cv.r{transform:translateX(-2px) rotate(-45deg)}
.pv{display:none}
.fold{border-bottom:1px solid var(--line);padding-bottom:6px;margin-bottom:6px}.fold .pv{display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;overflow:hidden;cursor:pointer;color:var(--dim);font-size:14px;margin:2px 0 0 34px}
.bar{position:sticky;bottom:0;background:var(--panel);border:1px solid var(--line);border-radius:4px;padding:8px 12px;margin-top:12px}.bar[hidden]{display:none}
.deep{display:flex;flex-direction:column}.deep h3,main>h3{margin:22px 0 4px;font-size:16px}.deep h4{margin:12px 0 2px;font-size:14px}
"""

# 在 <head> 先套用偏好，避免頁面閃一下
PREFS = """
(()=>{const c=document.documentElement.classList,s=localStorage;
 c.toggle('dark',s.theme?s.theme==='dark':matchMedia('(prefers-color-scheme: dark)').matches);
 c.toggle('rev',s.order!=='asc');c.toggle('notools',s.tools!=='1');
 c.toggle('mini',s.mini==='1');if(+s.nav)document.documentElement.style.setProperty('--nav',s.nav+'px')})()
"""

JS = """
const C=document.documentElement.classList;
function label(){const o=document.getElementById('ord'),t=document.getElementById('thm'),g=document.getElementById('tg');
 if(o)o.textContent=C.contains('rev')?'↓ 最新在上':'↑ 最舊在上';t.textContent=C.contains('dark')?'☀ 淺色':'☾ 深色';g.checked=!C.contains('notools')}
function flip(cls,key,on,off){const v=C.toggle(cls);localStorage[key]=v?on:off;label();foldFirst()}
// 對話頁的摺疊：預設只展開畫面最上面的 FIRST 則；摺疊的內容用 until-found 隱藏，瀏覽器的頁面搜尋仍找得到並自動展開
const FIRST=__FIRST__,msgs=()=>[...document.querySelectorAll('.msgs .b')];
// 只有一行的訊息（工具呼叫隱藏時只看文字）摺疊後一樣高，所以一律展開、不顯示按鈕
const single=b=>b.classList.contains('one')||C.contains('notools')&&b.classList.contains('onet');
function put(b,open){open=open||single(b);const c=b.querySelector('.c'),f=b.querySelector('.fd');b.classList.toggle('fold',!open);
 if(open)c.removeAttribute('hidden');else c.setAttribute('hidden','until-found');
 f.title=open?'摺疊這一則':'展開這一則';f.setAttribute('aria-label',f.title);f.setAttribute('aria-expanded',open)}
const seen=()=>msgs().filter(b=>!(C.contains('notools')&&b.classList.contains('onlytool')));
function tally(){const t=document.getElementById('tally');if(!t)return;const s=seen();t.textContent=`共 ${s.length} 則，已摺疊 ${s.filter(b=>b.classList.contains('fold')).length} 則`}
function tog(e){const b=e.closest('.b'),open=b.classList.contains('fold');put(b,open);tally();if(open)reveal(b)}
// 展開後捲動：放得下就置中，放不下就把開頭對齊到固定列下方，從頭往下讀
function reveal(b){const bar=document.querySelector('header').offsetHeight+document.querySelector('.folds').offsetHeight,room=innerHeight-bar,r=b.getBoundingClientRect();
 scrollBy({top:r.top-bar-(r.height<room?(room-r.height)/2:0),behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'auto':'smooth'})}
function foldAll(open){msgs().forEach(b=>put(b,open));tally()}
function foldFirst(){const s=seen();if(C.contains('rev'))s.reverse();s.forEach((b,i)=>{if(i<FIRST||single(b))put(b,true)});tally()}
function foldInit(){msgs().forEach(b=>put(b,[...b.querySelectorAll('mark')].some(m=>!(C.contains('notools')&&m.closest('.t')))));foldFirst();
 addEventListener('beforematch',e=>{const b=e.target.closest('.b');if(b){put(b,true);tally()}})}
function cp(text,btn){const ok=()=>{const o=btn.textContent;btn.textContent='已複製';setTimeout(()=>btn.textContent=o,1200)};
 if(navigator.clipboard&&isSecureContext){navigator.clipboard.writeText(text).then(ok)}
 else{const a=document.createElement('textarea');a.value=text;document.body.appendChild(a);a.select();document.execCommand('copy');a.remove();ok()}}
function src(b){const p=b.querySelector('pre').cloneNode(true);if(C.contains('notools'))p.querySelectorAll('.t').forEach(t=>t.remove());return p.textContent.trim()}
function cpb(btn){const b=btn.closest('.b');cp(b.dataset.h+'\\n'+src(b),btn)}
function cpall(btn){const rev=C.contains('rev'),out=[];let gs=[...document.querySelectorAll('.g')];if(rev)gs.reverse();
 for(const g of gs){let bs=[...g.querySelectorAll('.b')].filter(b=>b.offsetParent);if(!bs.length)continue;if(rev)bs.reverse();
  out.push(g.querySelector('.day').textContent);for(const b of bs)out.push(b.dataset.h,src(b)+'\\n')}
 cp(out.join('\\n'),btn)}
const hh=()=>document.documentElement.style.setProperty('--hh',document.querySelector('header').offsetHeight+'px');
addEventListener('resize',hh);
function pref(name,on){document.cookie=name+'='+(on?1:0)+';path=/;max-age=31536000;samesite=strict';location.reload()}
async function syncNow(btn){const old=btn.textContent;btn.disabled=true;btn.textContent='同步中…';let say;
 try{const r=await fetch('/sync',{method:'POST'}),d=await r.json();if(r.ok&&d.changed){location.reload();return}say=r.ok?'已是最新':d.error}
 catch(e){say='同步失敗：連不到服務'}
 btn.textContent=say;setTimeout(()=>{btn.textContent=old;btn.disabled=false},2500)}
// 左側邊欄：拖曳分隔線調整寬度，拖到很窄就收合成圖示；NAV：展開時的最小與最大寬度、低於多少收合
const NAV={min:140,max:640,snap:96};
function navInit(){const n=document.querySelector('nav'),s=document.getElementById('split'),b=document.getElementById('fold');let from=0,want=0,tick=0;
 const width=()=>parseInt(getComputedStyle(document.documentElement).getPropertyValue('--nav'))||260;
 const set=w=>document.documentElement.style.setProperty('--nav',Math.round(Math.max(NAV.min,Math.min(NAV.max,innerWidth*.6,w)))+'px');
 const draw=()=>{const m=C.contains('mini');b.textContent=m?'»':'«';b.title=m?'展開側邊欄':'收合成圖示';b.setAttribute('aria-label',b.title);
  s.setAttribute('aria-valuenow',m?52:width())};
 const save=()=>{localStorage.mini=C.contains('mini')?1:0;localStorage.nav=width();draw()};
 const size=w=>{C.toggle('mini',w<NAV.snap);if(w>=NAV.snap)set(w)};
 const fold=()=>{C.toggle('mini');save()};
 b.onclick=s.ondblclick=fold;
 s.onpointerdown=e=>{if(e.button)return;e.preventDefault();s.focus({preventScroll:true});s.setPointerCapture(e.pointerId);s.classList.add('drag');from=width();want=0};
 s.onpointermove=e=>{if(!s.classList.contains('drag'))return;want=e.clientX-n.getBoundingClientRect().left;
  if(!tick)tick=requestAnimationFrame(()=>{tick=0;if(want)size(want)})};
 s.onlostpointercapture=()=>{s.classList.remove('drag');if(tick){cancelAnimationFrame(tick);tick=0}if(!want)return;size(want);want=0;if(C.contains('mini'))set(from);save()};
 s.onkeydown=e=>{const d={ArrowLeft:-20,ArrowRight:20}[e.key],m=C.contains('mini');if(e.key==='Enter')return fold();if(!d)return;e.preventDefault();
  if(m){if(d>0)fold();return}if(width()+d<NAV.min)return fold();set(width()+d);save()};
 draw();tipInit(n);
 // 換頁後維持捲動位置；正在看的對話不在畫面內時捲過去
 n.scrollTop=sessionStorage.navTop||0;addEventListener('pagehide',()=>sessionStorage.navTop=n.scrollTop);
 const on=n.querySelector('a.on');if(on){const a=on.getBoundingClientRect(),r=n.getBoundingClientRect();if(a.top<r.top||a.bottom>r.bottom)n.scrollTop+=a.top-r.top-r.height/2}}
// 側邊欄的提示卡：完整標題、更新時間、開始日期、專案
function tipInit(n){const t=document.createElement('div'),h=document.createElement('b'),d=document.createElement('div');t.id='tip';t.hidden=true;t.append(h,d);document.body.append(t);let wait=0;
 const hide=()=>{clearTimeout(wait);t.hidden=true};
 const show=a=>{h.textContent=a.dataset.t;d.textContent=a.dataset.i;t.hidden=false;const r=a.getBoundingClientRect();
  t.style.left=n.getBoundingClientRect().right+10+'px';t.style.top=Math.max(4,Math.min(r.top,innerHeight-t.offsetHeight-8))+'px'};
 const over=e=>{const a=e.target.closest('a[data-t]');if(!a)return hide();clearTimeout(wait);if(t.hidden)wait=setTimeout(show,150,a);else show(a)};
 n.addEventListener('mouseover',over);n.addEventListener('mouseleave',hide);n.addEventListener('scroll',hide);n.addEventListener('click',hide);
 n.addEventListener('focusin',e=>{if(e.target.matches(':focus-visible'))over(e)});n.addEventListener('focusout',hide)}
label();hh();
""".replace("__FIRST__", str(OPEN_FIRST))

# 放在頁尾：串流輸出時，頁首的按鈕要先能用，捲到第一個標記則要等內容都到了
TAIL_JS = """
const m=[...document.querySelectorAll('.b mark')].filter(e=>e.offsetParent).map(e=>[e.getBoundingClientRect().top,e]).sort((a,b)=>a[0]-b[0]).map(e=>e[1])[0];if(m)m.scrollIntoView({block:'center'});
// 對話頁：勾選訊息，送出時只帶看得到的勾選
const X=document.getElementById('exp1');
if(X){const picks=()=>[...document.querySelectorAll('.msgs .pick:checked')].filter(b=>b.offsetParent),n=document.getElementById('picked');
 const show=()=>{const k=picks().length;n.textContent=k?`只匯出勾選的 ${k} 則`:'沒有勾選：匯出整段對話'};
 addEventListener('change',show);document.getElementById('tg').addEventListener('change',()=>setTimeout(show));
 document.getElementById('unpick').onclick=()=>{document.querySelectorAll('.msgs .pick').forEach(b=>b.checked=false);show()};
 X.onsubmit=()=>{X.elements.pick.value=picks().map(b=>b.value).join(',')};show()}
// 匯出整個專案或月份：選項改變時顯示份量
const R=document.getElementById('rng');
if(R){const f=document.getElementById('expr'),n=document.getElementById('size');let turn=0;
 const size=async()=>{if(!R.open)return;const me=++turn;n.textContent='計算中…';const q=new URLSearchParams(new FormData(f));
  try{const d=await(await fetch('/scope?'+q)).json();if(me===turn)n.textContent=d.sessions?`${d.sessions} 段對話、${d.messages} 則訊息、約 ${d.chars.toLocaleString()} 字`:'沒有符合的對話'}
  catch(e){if(me===turn)n.textContent=''}};
 R.ontoggle=size;f.onchange=size}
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
        lines += [heading(block), shown(block["text"]), ""]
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
        f'<select name="p" title="專案；沒有輸入關鍵字時，選了就列出該專案的對話" class="proj" onchange="if(!form.q.value.trim())form.submit()"><option value="">全部專案</option>{folders}</select>'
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
    masked, pretty = getattr(_view, "mask", True), getattr(_view, "md", True)
    return f"""<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc_text(title)}</title>
<style>{CSS}{mdhtml.CSS}</style><script>{PREFS}</script></head><body>
<header><a href="/"><b>對話紀錄</b></a><form action="/">
<input type="search" name="q" value="{esc(query)}" placeholder="搜尋{scope}對話…">
{search_options(month, sort, deep, proj, items)}<button>搜尋</button></form>{order}
<label><input type="checkbox" id="tg" onchange="flip('notools','tools','','1')"> 工具呼叫</label>
<label title="API key、token、密碼等以 … 取代，複製的內容也一樣；不影響檔案"><input type="checkbox" onchange="pref('mask',this.checked)"{" checked" if masked else ""}> 遮蔽金鑰</label>
<label title="回答依 Markdown 排版；提問維持原樣，複製的內容仍是原文"><input type="checkbox" onchange="pref('md',this.checked)"{" checked" if pretty else ""}> Markdown</label>
<button id="sync" onclick="syncNow(this)" title="立即更新筆記與搜尋（平常每小時自動更新一次）">↻ 同步</button>
<button id="thm" onclick="flip('dark','theme','dark','light')"></button>
<small title="來源 jsonl → 精簡檔/備份的最後同步時間">{esc(synced)}</small>{alerts}</header>
<script>{JS}</script>
<div class="wrap"><nav><button id="fold"></button>{nav}</nav><div id="split" role="separator" aria-orientation="vertical" aria-label="側邊欄寬度" aria-valuemin="52" aria-valuemax="640" tabindex="0" title="拖曳調整寬度，雙擊收合或展開"></div><script>navInit()</script><main>{body}</main></div>
<script>{TAIL_JS}</script></body></html>"""


def session_icon(item):
    """側邊欄的對話圖示：標題開頭的一個中文字或兩個英文字母，顏色依專案固定。"""
    words = re.search(r"[A-Za-z0-9]{1,2}|[^\W_]", shown(item["title"]))
    text = words[0][:1].upper() + words[0][1:] if words else "?"
    return f'<i style="--h:{zlib.crc32(item["proj"].encode()) % 360}" aria-hidden="true">{esc(text)}</i>'


def age_label(mtime, now=None):
    """側邊欄的分組：今天、昨天、過去 7 天，更早的依月份。"""
    today = datetime.fromtimestamp(now or time.time()).date()
    day = datetime.fromtimestamp(mtime).date()
    days = (today - day).days
    return "今天" if days <= 0 else "昨天" if days == 1 else "過去 7 天" if days < 7 else f"{day:%Y.%m}"


def nav_html(items, proj="", current=""):
    """側邊欄：依最後更新排序的對話標題。proj：只列這個專案；current：正在看的對話。細節由 tipInit 在滑鼠停留時顯示。"""
    found = [s for s in items if not proj or s["proj"] == proj]
    keep = f"&p={quote(proj)}" if proj else ""
    current = re.sub(r"-sub\.md$", ".md", current)
    rows = [
        f'<a href="/" class="{"" if proj or current else "on"}" aria-label="全部對話">'
        f'<i class="all" aria-hidden="true">全</i><span>全部對話</span><small>{len(items)}</small></a>'
    ]
    group = ""
    for index, item in enumerate(found):
        rel = item["rel"]
        if index >= NAV_MAX and rel != current:  # 正在看的對話一定要列出
            continue
        if (label := age_label(item["mtime"])) != group:
            group = label
            rows.append(f'<div class="grp">{label}</div>')
        title = esc_text(item["title"])
        source = "Codex · " if origin_tag(rel) else ""
        rows.append(
            f'<a class="{"on" if rel == current else ""}" href="/v?f={quote(rel)}{keep}" aria-label="{title}" data-t="{title}" '
            f'data-i="更新：{stamp(item["mtime"])}\n開始：{Path(rel).name[:10].replace("-", ".")}\n專案：{source}{esc(project_name(item["proj"]))}">'
            f"{session_icon(item)}<span>{title}</span></a>"
        )
    if len(found) > NAV_MAX:
        more = f"更多對話（共 {len(found)} 段）"
        rows.append(f'<a href="/?n={len(found)}{keep}" aria-label="{more}"><i class="all" aria-hidden="true">…</i><span>{more}</span></a>')
    return "\n".join(rows)


def listing(items, proj, limit):
    shown = [s for s in items if not proj or s["proj"] == proj]
    out, day, keep = [], "", f"&p={quote(proj)}" if proj else ""
    for item in shown[:limit]:
        if stamp(item["mtime"], "%Y.%m.%d") != day:
            day = stamp(item["mtime"], "%Y.%m.%d")
            out.append(f'<div class="day">{day}</div>')
        tag = "" if proj else f'<span class="p">{esc(project_name(item["proj"]))}</span>'
        out.append(
            f'<div class="row"><span class="dim">{stamp(item["mtime"], "%H:%M")}</span> '
            f'{pick_box(item["rel"])}{origin_tag(item["rel"])}<a href="/v?f={quote(item["rel"])}{keep}">{esc_text(item["title"])}</a>{tag}</div>'
        )
    if len(shown) > limit:
        more = f"/?n={limit * 3}" + (f"&p={quote(proj)}" if proj else "")
        out.append(f'<p><a href="{more}">顯示更多（共 {len(shown)} 段）</a></p>')
    return "\n".join([range_form(items, proj), *out, export_bar()]) if out else "<p>還沒有匯出的對話。</p>"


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
        '<label class="lim" title="超過時在訊息之間切開，打包成 zip">每份最多 '
        f'<input type="number" name="limit" value="{bundle.AI_LIMIT}" min="{bundle.AI_MIN}" max="{bundle.AI_MAX}" step="1000"> 字</label>'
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


def span(item):
    """一段對話涵蓋的月份範圍（開始、最後更新）。"""
    return Path(item["rel"]).name[:7], stamp(item["mtime"], "%Y-%m")


def range_form(items, proj):
    """列表上方：匯出整個專案或月份；先顯示份量再下載。"""
    names = "".join(
        f'<option value="{esc(p["name"])}"{" selected" if p["name"] == proj else ""}>{esc(project_name(p["name"]))}</option>'
        for p in projects(items)
    )
    found = sorted({m for item in items for m in span(item) if re.fullmatch(r"\d{4}-\d\d", m)}, reverse=True)
    months = "".join(f'<option value="{m}">{m}</option>' for m in found)
    return (
        '<details class="exp" id="rng"><summary>匯出整個專案或月份</summary><form id="expr" method="post" action="/export">'
        '<input type="hidden" name="scope" value="1">'
        f'<select name="p" title="專案"><option value="">全部專案</option>{names}</select>'
        f'<select name="m" title="只匯出這個月的訊息"><option value="">全部月份</option>{months}</select>'
        f'{export_options()}<b id="size"></b><small class="dim">分享前請再檢查是否有金鑰</small></form></details>'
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


def preview(text):
    """摺疊時顯示的開頭幾句：略過工具呼叫（整則都是工具呼叫時例外）與 Markdown 記號。"""
    rows = [r for r in text.split("\n") if r.strip()]
    rows = [r for r in rows if not r.startswith(TOOL)] or rows
    words = " ".join(re.sub(r"^[\s#>]+|^\s*(?:[-*+]|\|[-:| ]+)\s+|\*\*|`", "", r) for r in rows[:20])
    words = " ".join(words.split())
    return words[:PREVIEW].rstrip() + "…" if len(words) > PREVIEW else words


def one_line(rows):
    """不需要摺疊的訊息加上的 class：one 全部只有一行；onet 不計工具呼叫時只有一行。一行以 ONE_LINE 個半形字寬為限。"""
    rows = [r for r in rows if r.strip()]
    words = [r for r in rows if not r.startswith(TOOL)]
    for name, found in (("one", rows), ("onet", words)):
        if len(found) <= 1 and sum(2 if ord(c) > 0x2E7F else 1 for r in found for c in r) <= ONE_LINE:
            return f" {name}"
    return ""


def view(path, query):
    title, blocks = parse(path)
    pattern = re.compile(re.escape(esc(query)), re.I) if query else None
    rel = path.relative_to(ROOT).as_posix()
    head = (
        f"<h2>{esc_text(title)}</h2>{parent_html(raw_rel(rel))}<p class='dim'>{esc(project_name(path.parent.name))} · "
        f"<button onclick='cpall(this)'>複製全部</button> <a href='/txt?f={quote(rel)}'>純文字</a></p>"
        # 預設收合，展開與否記在瀏覽器；展開時訊息旁才有勾選框
        + '<details class="exp info" ontoggle="localStorage.paths=this.open?1:0"><summary>檔案路徑、匯出與相關訊息</summary>'
        + paths_html(path)
        + '<form id="exp1" method="post" action="/export"><b>匯出</b>'
        f'<input type="hidden" name="f" value="{esc(rel)}"><input type="hidden" name="pick">'
        f'{export_options(bool(subagent_notes(rel)))}<button type="button" id="unpick">清除勾選</button>'
        '<b id="picked"></b><small class="dim">勾選下方的訊息可只匯出那幾則；分享前請再檢查是否有金鑰</small></form></details>'
        "<script>document.querySelector('.info').open=localStorage.paths==='1'</script>"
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
        pretty = ""
        if getattr(_view, "md", True) and block["who"] == "A":  # 排版後的內容另外放一份，原文留給複製用
            pretty = mdhtml.message(shown(block["text"]), TOOL)
            pretty = f'<div class="md">{mdhtml.highlight(pretty, pattern) if pattern else pretty}</div>'
        header = heading(block)
        tags = "".join(f'<span class="tag" title="貼上內容的 id">貼上 #{esc(t)}</span>' for t in block["tags"])
        origin = (
            f'<a href="{raw_link(rel, block["line"])}" title="原始紀錄第 {block["line"]} 行：含工具輸出等完整內容">原始</a>'
            if block["line"]
            else ""
        )
        groups[-1][1].append(
            f'<div class="b{" onlytool" if only_tool else ""}{one_line(rows)}" data-h="{esc(header)}">'
            f'<div class="h{" q" if block["who"].startswith("Q") else ""}"><button class="fd" onclick="tog(this)"><i class="cv"></i></button><input type="checkbox" class="pick" value="{index}" title="匯出這一則">{esc(header)} {tags}'
            f'<button onclick="cpb(this)">複製</button>{origin}</div>'
            f'<div class="pv" onclick="tog(this)" title="展開這一則">{esc(preview(shown(block["text"])))}</div>'
            f'<div class="c"><pre{" hidden" if pretty else ""}>{"".join(body).rstrip()}</pre>{pretty}</div></div>'
        )
    msgs = "".join(
        f'<section class="g"><div class="day">{day.replace("-", ".")}</div><div class="items">{"".join(items)}</div></section>'
        for day, items in groups
    )
    folds = (
        '<div class="folds"><button onclick="foldAll(true)"><i class="cv"></i>全部展開</button>'
        '<button onclick="foldAll(false)"><i class="cv r"></i>全部摺疊</button><span id="tally" class="dim"></span></div>'
    )
    return title, f'{head}{folds}<div class="msgs">{msgs}</div><script>foldInit()</script>'


def with_subagents(paths, args):
    """依第一則訊息的時間排序；args 的 sub=1 時，每段主對話後面接它的子代理。"""
    out = []
    for path in sorted(paths, key=first_stamp):
        out.append(path)
        if args.get("sub") == "1":
            out += [ROOT / rel for rel in subagent_notes(path.relative_to(ROOT).as_posix())]
    return list(dict.fromkeys(out))


def scope_groups(args):
    """整個專案（p）或月份（m）的筆記；月份先用對話的起訖篩一次，實際的訊息由 in_month 決定。"""
    proj, month = args.get("p", ""), args.get("m", "")
    rows = [i for i in sessions() if not proj or i["proj"] == proj]
    if month:
        rows = [i for i in rows if span(i)[0] <= month <= span(i)[1]]
    return with_subagents([ROOT / i["rel"] for i in rows], args)


def in_month(blocks, month):
    """只留指定月份的訊息；沒有指定時是 None（全部）。"""
    return {n for n, b in enumerate(blocks) if b["date"][:7] == month} if month else None


def scope_size(args):
    level = args.get("level") if args.get("level") in bundle.LEVELS else "key"
    total = {"sessions": 0, "messages": 0, "chars": 0}
    for path in scope_groups(args):
        blocks = parse(path)[1]
        if rows := bundle.select(blocks, level, in_month(blocks, args.get("m", ""))):
            total["sessions"] += 1
            total["messages"] += len(rows)
            total["chars"] += sum(len(b["text"]) for b in rows)
    return total


def sync_now():
    """立即執行一次匯出（與每小時的排程相同），回傳 (狀態碼, 結果)。用另一個行程，記憶體用完就歸還。"""
    if not SYNC.acquire(blocking=False):
        return 409, {"error": "正在同步，請稍候"}
    try:
        done = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().with_name("export_chats.py"))],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=SYNC_WAIT,
        )
    except subprocess.TimeoutExpired:
        return 504, {"error": "同步逾時，請查看 export.log"}
    finally:
        SYNC.release()
    try:
        with (DATA / "export.log").open("a", encoding="utf-8") as log:
            log.write(done.stdout + done.stderr)
    except OSError:
        pass
    match = re.search(r"更新 (\d+) 個檔案", done.stdout)
    if done.returncode or not match:
        return 500, {"error": "同步失敗，請查看 export.log"}
    return 200, {"changed": int(match[1])}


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
        path = urlparse(self.path).path
        if path not in ("/export", "/sync"):
            return self.send(404, "not found", "text/plain")
        size = self.headers.get("Content-Length") or "0"
        if not size.isdigit() or int(size) > EXPORT_BODY:
            left = min(int(size), EXPORT_BODY * 8) if size.isdigit() else 0
            while left > 0 and (piece := self.rfile.read(min(left, 1 << 16))):  # 先收完，瀏覽器才看得到訊息
                left -= len(piece)
            return self.send(413, "勾選的內容太多", "text/plain")
        raw = self.rfile.read(int(size)).decode("utf-8", "replace")
        if path == "/sync":
            code, result = sync_now()
            return self.send(code, json.dumps(result, ensure_ascii=False), "application/json")
        return self.export({k: v[0] for k, v in parse_qs(raw).items()})

    def export(self, args):
        """表單 f：一段對話，或以換行分隔的多段對話；pick：只匯出這幾則（限單段對話）；
        scope=1：改用 p（專案）與 m（月份）決定範圍。"""
        pick, whole = args.get("pick", ""), args.get("scope") == "1"
        if whole:
            chosen = scope_groups(args)
        else:
            rels = list(dict.fromkeys(args.get("f", "").split()))
            paths = [safe_file(rel) for rel in rels]
            if not paths or None in paths:
                return self.send(404, "找不到對話", "text/plain")
            if len(paths) > EXPORT_MAX:
                return self.send(413, f"一次最多匯出 {EXPORT_MAX} 段對話", "text/plain")
            if pick and (len(paths) > 1 or not re.fullmatch(r"\d{1,6}(,\d{1,6})*", pick)):
                return self.send(400, "勾選的訊息格式不正確", "text/plain")
            chosen = with_subagents(paths, args)
        picked = {int(n) for n in pick.split(",")} if pick and not whole else None
        level = args.get("level") if args.get("level") in bundle.LEVELS else "key"
        fmt = args.get("fmt") if args.get("fmt") in bundle.FORMATS else "md"
        limit = int(args["limit"]) if re.fullmatch(r"\d{1,9}", args.get("limit", "")) else bundle.AI_LIMIT
        title = args.get("title", "")
        if whole and not title:
            title = " ".join(filter(None, (project_name(args.get("p", "")) or "全部專案", args.get("m", "")))) + " 對話整理"
        many = whole or len(chosen) > 1
        writer = bundle.Writer(fmt, level, args.get("mask") != "0", title, many, limit)
        try:
            for number, path in enumerate(chosen):
                name, blocks = parse(path)
                name = f"子代理：{name}" if path.stem.endswith("-sub") else name
                keep = in_month(blocks, args.get("m", "")) if whole else picked if number == 0 else None
                writer.add(name, project_name(path.parent.name), blocks, keep)
            if not writer.toc:
                return self.send(400, "選到的內容沒有文字可以匯出；可改選「完整」", "text/plain")
            return self.download(*writer.output())
        finally:
            writer.close()

    def download(self, name, kind, chunks):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        plain = "export" + Path(name).suffix
        self.send_header("Content-Disposition", f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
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
        cookie = self.headers.get("Cookie", "")
        _view.mask = not re.search(r"(?:^|;\s*)mask=0(?:;|$)", cookie)
        _view.md = not re.search(r"(?:^|;\s*)md=0(?:;|$)", cookie)
        if url.path == "/healthz":
            return self.send(200, "ok", "text/plain")
        if url.path == "/scope":
            return self.send(200, json.dumps(scope_size(args)), "application/json")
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
            nav = nav_html(items, proj, md_for(rel) or "")
            return self.send(200, page(title, body, nav, query, rel.split("/")[0], **opts))
        if url.path in ("/v", "/txt"):
            path = safe_file(args.get("f", ""))
            if not path:
                return self.send(404, "not found", "text/plain")
            if url.path == "/txt":
                return self.send(200, as_text(*parse(path)), "text/plain")
            title, body = view(path, query)
            nav = nav_html(items, proj, path.relative_to(ROOT).as_posix())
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
