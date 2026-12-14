"""把筆記整理成一份可下載的文件：選擇詳細程度、勾選訊息、合併多段對話。

- 重點：提問＋每一輪的最後回答；一般：再加中間說明；完整：再加工具呼叫摘要（等於筆記）
- Markdown 會處理內文的標題、HTML 標籤與沒關閉的程式碼區塊，避免打亂整份文件
- 內容寫進暫存檔再送出，記憶體用量不隨匯出的段數增加；資料目錄不留副本
"""

import re
import tempfile

from redact import mask as redact_count

LEVELS = {"key": "重點", "normal": "一般", "full": "完整"}
FORMATS = {"md": "Markdown", "txt": "純文字"}
NAMES = {"Q": "問", "Q+": "問（中途插話）", "Q答": "問（回答提問）", "A": "答", "系統": "系統"}
TOOL = "⚙ "  # 工具呼叫摘要行的開頭
NO_ANSWER = "（沒有文字回答）"
FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r"^( {0,3})(#{1,6})(?=\s|$)")
UNDERLINE = re.compile(r"^ {0,3}(=+|-+)\s*$")
TOKEN = re.compile(r"\\.|`+|<(?=[A-Za-z/!?])(?!https?://)")  # 已跳脫的字元、反引號、HTML 標籤的開頭
UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')


def prose_runs(text):
    """被工具呼叫隔開的各段文字（不含空白段）。"""
    runs, current = [], []
    for line in [*text.split("\n"), TOOL]:
        if line.startswith(TOOL):
            if found := "\n".join(current).strip("\n"):
                runs.append(found)
            current = []
        else:
            current.append(line)
    return [r for r in runs if r.strip()]


def select(blocks, level="key", picked=None):
    """依詳細程度與勾選的訊息（blocks 的位置）挑出內容，回傳新的區塊清單。

    一輪是兩次提問之間的所有回答；對話被壓縮時，一輪可能有好幾個回答區塊，重點只留最後一段文字。
    """
    turn, rows = 0, []
    for index, block in enumerate(blocks):
        if block["who"].startswith("Q"):
            turn += 1
        if picked is None or index in picked:
            rows.append((turn, block))
    if level == "full":
        return [block for _, block in rows]
    out, answers = [], {}
    for turn, block in rows:
        if block["who"] != "A":
            if block["who"].startswith("Q") or level == "normal":
                out.append(block)
            continue
        runs = prose_runs(block["text"])
        if level == "normal":
            if runs:
                out.append({**block, "text": "\n\n".join(runs)})
            continue
        if turn not in answers:
            answers[turn] = len(out)
            out.append({**block, "text": runs[-1] if runs else NO_ANSWER})
        elif runs:  # 同一輪後面的區塊有文字，取代前面的
            out[answers[turn]] = {**block, "text": runs[-1]}
    return out


def tool_line(line):
    name, _, hint = line[len(TOOL) :].partition(" ")
    if not hint:
        return f"- {TOOL}{name}"
    ticks = "`" * (max((len(m) for m in re.findall(r"`+", hint)), default=0) + 1)
    pad = " " if "`" in hint else ""
    return f"- {TOOL}{name} {ticks}{pad}{hint}{pad}{ticks}"


def safe_inline(line):
    """程式碼以外的 HTML 標籤加上跳脫，否則沒關閉的註解或標籤會吃掉後面的內容。"""
    out, at = [], 0
    while match := TOKEN.search(line, at):
        out.append(line[at : match.start()])
        token, at = match[0], match.end()
        if token == "<":
            token = "\\<"
        elif token[0] == "`":  # 行內程式碼：到相同數量的反引號為止，裡面不動
            if close := re.compile(rf"(?<!`)`{{{len(token)}}}(?!`)").search(line, at):
                token, at = line[match.start() : close.end()], close.end()
        out.append(token)
    return "".join(out) + line[at:]


def markdown_body(text, depth, question):
    """內文放進文件時的調整；程式碼區塊內一律不動。

    回答的標題往下降 depth 級；提問是純文字，行首的 # 加上跳脫（可能是指令的註解），並保留換行。
    """
    out, fence = [], ""
    for line in text.split("\n"):
        match = FENCE.match(line)
        if fence:
            out.append(line)
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = ""
            continue
        if match and not (match[1][0] == "`" and "`" in match[2]):
            fence = match[1]
            out.append(line)
            continue
        if line.startswith(TOOL):
            out.append(tool_line(line))
            continue
        if UNDERLINE.match(line) and out and out[-1].strip():
            out.append("")  # 否則上一行會變成標題
        if head := HEADING.match(line):
            mark = "\\" + head[2] if question else "#" * min(6, len(head[2]) + depth)
            line = head[1] + mark + line[head.end() :]
        line = safe_inline(line)
        if question and line.strip():
            line = line.rstrip() + "  "
        out.append(line)
    if fence:
        out.append(fence)
    return "\n".join(out).rstrip()


class Writer:
    """把一或多段對話寫進暫存檔；標頭要等全部處理完才知道遮蔽了幾處，所以最後才組。"""

    def __init__(self, fmt="md", level="key", masked=True, title="", many=False):
        self.fmt, self.level, self.masked, self.title, self.many = fmt, level, masked, title, many
        self.body = tempfile.TemporaryFile("w+", encoding="utf-8", newline="\n")
        self.toc, self.dates, self.hits, self.messages = [], [], 0, 0

    def close(self):
        self.body.close()

    def clean(self, text):
        if not self.masked:
            return text
        text, found = redact_count(text)
        self.hits += found
        return text

    def add(self, title, project, blocks, picked=None):
        """加入一段對話；沒有可匯出的內容時回傳 False。"""
        rows = select(blocks, self.level, picked)
        if not rows:
            return False
        title = " ".join(self.clean(title).split())
        dates = [b["date"] for b in rows if b["date"]]
        self.dates += dates
        self.toc.append((dates[0] if dates else "", title))
        self.messages += len(rows)
        number, md = len(self.toc), self.fmt == "md"
        if self.many:
            head = f"{number}. {title}"
            self.body.write(f"\n## {safe_inline(head)}\n\n專案：{project}\n" if md else f"\n{'=' * 60}\n{head}\n專案：{project}\n")
        else:
            self.title = self.title or title
            self.project = project
        level = 3 if self.many else 2
        day = ""
        for block in rows:
            text = self.clean(block["text"])
            who = NAMES.get(block["who"], block["who"])
            when = f"{block['date']} {block['time']}".strip()
            if md:
                body = markdown_body(text, level, block["who"].startswith("Q"))
                self.body.write(f"\n{'#' * level} {who} {when}".rstrip() + f"\n\n{body}\n")
            else:
                if block["date"] != day:
                    day = block["date"]
                    self.body.write(f"\n{day.replace('-', '.')}\n")
                self.body.write(f"{block['who']} {block['time']}:\n{text}\n\n")
        return True

    def heading(self):
        title = " ".join(self.title.split()) or f"對話整理（{len(self.toc)} 段）"
        if self.masked:
            title = redact_count(title)[0]
        self.title = title
        facts = [f"{len(self.toc)} 段對話" if self.many else f"專案：{self.project}"]
        if self.dates:
            first, last = min(self.dates), max(self.dates)
            facts.append(first if first == last else f"{first} – {last}")
        facts += [f"{LEVELS[self.level]}，{self.messages} 則訊息"]
        facts.append(f"已遮蔽 {self.hits} 處金鑰" if self.masked else "未遮蔽金鑰")
        if self.fmt == "txt":
            lines = [title, " · ".join(facts)]
            if self.many:
                lines += ["", "目錄", *(f"{i}. {day} {name}" for i, (day, name) in enumerate(self.toc, 1))]
            return "\n".join(lines) + "\n"
        lines = [f"# {safe_inline(title)}", "", f"> {' · '.join(facts)}"]
        if self.many:
            lines += ["", "## 目錄", "", *(f"{i}. {safe_inline(f'{day} {name}'.strip())}" for i, (day, name) in enumerate(self.toc, 1))]
        return "\n".join(lines) + "\n"

    def chunks(self):
        """依序產生整份文件的位元組。"""
        yield self.heading().encode("utf-8")
        self.body.seek(0)
        while piece := self.body.read(1 << 16):
            yield piece.encode("utf-8")

    def filename(self):
        """日期_標題.副檔名；去掉 Windows 不允許的字元並限制長度。heading() 之後呼叫。"""
        name = " ".join(UNSAFE.sub(" ", self.title).split())[:60].strip(" .") or "對話"
        day = min(self.dates) + "_" if self.dates else ""
        return f"{day}{name}.{self.fmt}"
