"""Markdown 轉 HTML：網頁顯示與 HTML 匯出共用，只用標準函式庫。

支援對話裡常見的寫法：標題、段落、清單（巢狀、核取方塊）、表格、引用、程式碼、粗體、斜體、刪除線、連結。
安全：所有文字都先跳脫，再由這裡加上固定的標籤，所以內文的 HTML 只會顯示成文字；
只有 http、https、mailto 會變成連結；圖片只顯示成連結，不自動載入外部網址。
"""

import html
import re

MAX_DEPTH = 12  # 清單、引用的巢狀上限，避免惡意內容造成過深的遞迴
LONG_LINE = 20_000  # 更長的一行（例如壓縮過的程式碼）不處理粗斜體
FENCE = re.compile(r"^( *)(`{3,}|~{3,})\s*(.*)$")
HEADING = re.compile(r"^ {0,3}(#{1,6})(?:\s+(.*?))?(?:\s+#+)?\s*$")
RULE = re.compile(r"^ {0,3}(?:(?:\* *){3,}|(?:- *){3,}|(?:_ *){3,})$")
UNDERLINE = re.compile(r"^ {0,3}(=+|-+)\s*$")
QUOTE = re.compile(r"^ {0,3}> ?")
ITEM = re.compile(r"^( *)([-*+]|\d{1,9}[.)])(?:( +)(.*)|)$")
TABLE_LINE = re.compile(r"^ {0,3}\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
TOKEN = re.compile(
    r"\\(?P<escaped>[!-/:-@\[-`{-~])"
    r"|(?P<ticks>`+)"
    r"|!?\[(?P<label>(?:[^\[\]\n]|\[[^\[\]\n]*\]){0,600})\]\(\s*(?:<(?P<angle>[^<>\n]*)>|(?P<url>[^\s<>()]*(?:\([^\s<>()]*\)[^\s<>()]*)*))"
    r"(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'))?\s*\)"
    r"|<(?P<auto>(?:https?://|mailto:)[^\s<>]+)>"
    r"|(?P<bare>https?://[^\s<>\"'`|，。、；：！？（）「」『』【】]+)"
)
SAFE_URL = re.compile(r"^(?:https?://|mailto:)", re.I)
HOLD = re.compile("\0(\\d+)\0")
EMPHASIS = (  # 內容長度有上限，避免大量落單的 * 拖慢
    (re.compile(r"\*\*(?=\S)(.{1,2000}?)(?<=\S)\*\*(?!\*)"), r"<strong>\1</strong>"),
    (re.compile(r"(?<!\w)__(?=\S)(.{1,2000}?)(?<=\S)__(?!\w)"), r"<strong>\1</strong>"),
    (re.compile(r"(?<![\w*])\*(?=[^\s*])([^*]{1,1000}?)(?<=\S)\*(?![\w*])"), r"<em>\1</em>"),
    (re.compile(r"(?<![\w])_(?=[^\s_])([^_]{1,1000}?)(?<=\S)_(?!\w)"), r"<em>\1</em>"),
    (re.compile(r"~~(?=\S)(.{1,1000}?)(?<=\S)~~"), r"<del>\1</del>"),
)
BREAK = re.compile(r"&lt;br\s*/?&gt;", re.I)
SPLIT_TAGS = re.compile(r"(<[^>]*>)")


def link(url, label):
    """label 是已處理好的 HTML；不能安全開啟的網址（相對路徑、javascript: 等）只保留文字，網址放在提示。"""
    if SAFE_URL.match(url):
        return f'<a href="{html.escape(url)}" target="_blank" rel="noopener noreferrer">{label}</a>'
    return f'<span class="ref" title="{html.escape(url)}">{label}</span>'


def inline(text, links=True):
    """一段文字的行內格式。程式碼、連結先換成佔位符，剩下的文字跳脫後才處理粗斜體。"""
    held, out, at = [], [], 0

    def hold(piece):
        held.append(piece)
        return f"\0{len(held) - 1}\0"

    while match := TOKEN.search(text, at):
        out.append(html.escape(text[at : match.start()]))
        at = match.end()
        if match["escaped"]:
            out.append(hold(html.escape(match["escaped"])))
        elif match["ticks"]:
            size = len(match["ticks"])
            close = re.compile(rf"(?<!`)`{{{size}}}(?!`)").search(text, at)
            if not close:
                out.append(match["ticks"])
                continue
            code = text[at : close.start()].replace("\n", " ")
            if code.startswith(" ") and code.endswith(" ") and code.strip():
                code = code[1:-1]
            out.append(hold(f"<code>{html.escape(code)}</code>"))
            at = close.end()
        elif match["label"] is not None:
            url = (match["angle"] or match["url"] or "").strip()
            label = inline(match["label"], links=False) or html.escape(url)
            out.append(hold(link(url, label) if links else label))
        else:
            url = match["auto"] or match["bare"]
            if match["bare"]:  # 句尾的標點不算網址
                kept = url.rstrip(".,;:!?*_~]")
                if kept.endswith(")") and kept.count("(") < kept.count(")"):
                    kept = kept[:-1]
                at -= len(url) - len(kept)
                url = kept
            out.append(hold(link(url, html.escape(url)) if links else html.escape(url)))
    out.append(html.escape(text[at:]))
    done = "".join(out)
    if len(done) <= LONG_LINE:
        for pattern, change in EMPHASIS:
            done = pattern.sub(change, done)
    done = BREAK.sub("<br>", done)
    return HOLD.sub(lambda m: held[int(m[1])], done)


def cells(line):
    line = line.strip().removeprefix("|")
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)]


def is_table(lines, at):
    return (
        at + 1 < len(lines)
        and "|" in lines[at]
        and TABLE_LINE.match(lines[at + 1]) is not None
        and len(cells(lines[at])) == len(cells(lines[at + 1]))
    )


def starts_block(lines, at):
    """這一行會不會結束前面的段落。"""
    line = lines[at]
    if fence_open(line) or HEADING.match(line) or RULE.match(line) or QUOTE.match(line) or is_table(lines, at):
        return True
    item = ITEM.match(line)  # 有內容的項目才能打斷段落；編號清單要從 1 開始
    return bool(item and item[4] and (not item[2][0].isdigit() or item[2][:-1] == "1"))


def fence_open(line):
    """程式碼區塊的開頭；``` 後面又有反引號的是行內程式碼。"""
    match = FENCE.match(line)
    return match if match and not (match[2][0] == "`" and "`" in match[3]) else None


def indent_of(line):
    return len(line) - len(line.lstrip(" "))


def table(lines, at, out):
    aligns = []
    for cell in cells(lines[at + 1]):
        side = "center" if cell.startswith(":") and cell.endswith(":") else "right" if cell.endswith(":") else ""
        aligns.append(f' class="{side}"' if side else "")
    rows = [cells(lines[at])]
    at += 2
    while at < len(lines) and lines[at].strip() and (("|" in lines[at]) or not starts_block(lines, at)):
        if fence_open(lines[at]) or HEADING.match(lines[at]) or QUOTE.match(lines[at]):
            break
        rows.append(cells(lines[at]))
        at += 1
    out.append("<div class=\"tb\"><table>")
    for number, row in enumerate(rows):
        row = (row + [""] * len(aligns))[: len(aligns)]
        tag = "td" if number else "th"
        out.append("<tr>" + "".join(f"<{tag}{a}>{inline(c)}</{tag}>" for c, a in zip(row, aligns)) + "</tr>")
    out.append("</table></div>")
    return at


def listing(lines, at, out, depth):
    """一份清單；回傳清單之後的行號。"""
    first = ITEM.match(lines[at])
    ordered, base = first[2][0].isdigit(), len(first[1])
    kind = first[2][-1]
    items, loose, blank = [], False, False
    while at < len(lines):
        match = ITEM.match(lines[at])
        if not match or match[2][-1] != kind or RULE.match(lines[at]) or abs(len(match[1]) - base) > 3:
            break
        loose = loose or blank
        space = len(match[3] or " ")
        width = len(match[1]) + len(match[2]) + (space if space <= 4 else 1)
        body = [(" " * (space - 1) if space > 4 else "") + (match[4] or "")]
        at, blank, fence = at + 1, False, FENCE.match(match[4] or "")
        fence = fence[2] if fence else ""
        while at < len(lines):
            line = lines[at]
            if not line.strip():
                body.append("")
                at, blank = at + 1, True
                continue
            inside = indent_of(line) >= width
            if not inside and (blank or fence or ITEM.match(line) or starts_block(lines, at)):
                break
            text = line[width:] if inside else line.lstrip(" ")
            if mark := FENCE.match(text):
                if not fence:
                    fence = mark[2]
                elif mark[2].startswith(fence) and not mark[3]:
                    fence = ""
            if blank and not fence:
                loose = loose or indent_of(text) == 0
            body.append(text)
            at, blank = at + 1, False
        items.append(body)
    start = int(first[2][:-1]) if ordered else 1
    tag = "ol" if ordered else "ul"
    out.append(f"<{tag}" + (f' start="{start}"' if start != 1 else "") + ">")
    for body in items:
        box = ""
        if mark := re.match(r"\[([ xX])\] +", body[0]):
            box = "☑ " if mark[1] != " " else "☐ "
            body[0] = body[0][mark.end() :]
        out.append("<li>" + box + "".join(blocks(body, depth + 1, tight=not loose)) + "</li>")
    out.append(f"</{tag}>")
    return at


def blocks(lines, depth=0, tight=False):
    """一串行 -> HTML 片段清單。tight：緊密的清單項目，段落不加 <p>。"""
    out, at = [], 0
    while at < len(lines):
        line = lines[at]
        if not line.strip():
            at += 1
        elif fence := fence_open(line):
            pad, mark, at, code = len(fence[1]), fence[2], at + 1, []
            while at < len(lines):
                end = FENCE.match(lines[at])
                at += 1
                if end and end[2].startswith(mark) and not end[3]:
                    break
                row = lines[at - 1]
                code.append(row[min(pad, indent_of(row)) :])
            out.append(f"<pre class=\"code\"><code>{html.escape(chr(10).join(code))}</code></pre>")
        elif indent_of(line) >= 4 and not tight and not (at and lines[at - 1].strip()):
            code = []
            while at < len(lines) and (indent_of(lines[at]) >= 4 or not lines[at].strip()):
                code.append(lines[at][4:])
                at += 1
            out.append(f"<pre class=\"code\"><code>{html.escape(chr(10).join(code).rstrip())}</code></pre>")
        elif head := HEADING.match(line):
            size = len(head[1])
            out.append(f"<h{size}>{inline(head[2] or '')}</h{size}>")
            at += 1
        elif RULE.match(line):
            out.append("<hr>")
            at += 1
        elif is_table(lines, at):
            at = table(lines, at, out)
        elif QUOTE.match(line) and depth < MAX_DEPTH:
            body = []
            while at < len(lines) and lines[at].strip():
                if not QUOTE.match(lines[at]) and starts_block(lines, at):
                    break
                body.append(QUOTE.sub("", lines[at], count=1))
                at += 1
            out.append("<blockquote>" + "".join(blocks(body, depth + 1)) + "</blockquote>")
        elif ITEM.match(line) and depth < MAX_DEPTH:
            at = listing(lines, at, out, depth)
        else:
            body = [line.strip()]
            at += 1
            size = 0
            while at < len(lines) and lines[at].strip():
                if mark := UNDERLINE.match(lines[at]):
                    size = 1 if mark[1][0] == "=" else 2
                    at += 1
                    break
                if starts_block(lines, at):
                    break
                body.append(lines[at].strip())
                at += 1
            text = inline("\n".join(body)).replace("\n", "<br>\n")
            out.append(f"<h{size}>{text}</h{size}>" if size else text if tight else f"<p>{text}</p>")
    return out


def render(text):
    return "\n".join(blocks(text.replace("\0", "").expandtabs(4).split("\n")))


def message(text, tool="⚙ "):
    """一則回答：工具呼叫摘要逐行列出（class t，可隱藏），其餘文字當成 Markdown。"""
    out, run = [], []
    for line in [*text.split("\n"), tool]:
        if not line.startswith(tool):
            run.append(line)
            continue
        if "".join(run).strip():
            out.append(render("\n".join(run)))
        run = []
        if line != tool:
            out.append(f'<div class="t">{html.escape(line)}</div>')
    return "\n".join(out)


def highlight(rendered, pattern):
    """在標籤以外的文字標出查詢；pattern 要用跳脫後的查詢建立。"""
    return "".join(
        part if i % 2 else pattern.sub(lambda m: f"<mark>{m[0]}</mark>", part)
        for i, part in enumerate(SPLIT_TAGS.split(rendered))
    )


# 網頁與 HTML 匯出共用的樣式；顏色用 CSS 變數，由使用的頁面定義
CSS = """
.md{font-size:15px;line-height:1.65;word-break:break-word}.md>:first-child{margin-top:0}.md>:last-child{margin-bottom:0}
.md p{margin:8px 0}.md ul,.md ol{margin:6px 0;padding-left:24px}.md li{margin:2px 0}.md li>p{margin:4px 0}
.md h1{font-size:20px}.md h2{font-size:18px}.md h3{font-size:16px}.md h4,.md h5,.md h6{font-size:15px}.md h1,.md h2,.md h3,.md h4,.md h5,.md h6{margin:14px 0 6px;line-height:1.35}
.md code{font:13px/1.5 Consolas,"Noto Sans Mono CJK TC",monospace;background:var(--code);border-radius:3px;padding:1px 4px}
.md pre.code{background:var(--code);border:1px solid var(--line);border-radius:4px;padding:8px 10px;margin:8px 0;overflow-x:auto;white-space:pre;word-break:normal}.md pre.code code{background:none;padding:0}
.md .tb{overflow-x:auto;margin:8px 0}.md table{border-collapse:collapse;font-size:14px}.md th,.md td{border:1px solid var(--line);padding:4px 8px;text-align:left;vertical-align:top}.md th{background:var(--code)}.md .right{text-align:right}.md .center{text-align:center}
.md blockquote{margin:8px 0;padding:0 12px;border-left:3px solid var(--line);color:var(--dim)}.md hr{border:0;border-top:1px solid var(--line);margin:12px 0}.md .ref{border-bottom:1px dotted var(--dim)}
"""
