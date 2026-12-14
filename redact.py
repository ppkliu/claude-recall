"""遮蔽畫面上的金鑰與密碼：只改顯示與複製的內容，不動任何檔案。

- 有固定開頭的金鑰（sk-、ghp_、AKIA…）、JWT、Bearer、網址裡的密碼、私鑰區塊
- 名稱以 key／token／secret／password 結尾的設定值；值必須同時有英文與數字，
  避免誤遮 `token = request.headers`、`password: string` 這類程式碼
- 全是英文字母的密碼（例如 password=postgres）不會遮，這是避免誤遮的取捨
"""

import re

PREFIXED = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"(?P<sk>sk-|ragflow-)(?=[A-Za-z_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z0-9_]{16})[A-Za-z0-9_-]{20,}"
    r"|(?P<fixed>gh[pousr]_|github_pat_|glpat-|hf_|npm_|xox[abprs]-|AIza)[A-Za-z0-9_-]{16,}"
    r"|(?P<aws>AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])"
    r"|(?P<jwt>eyJ)[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]+)?"
    r")"
)
PEM = re.compile(r"(-----BEGIN [A-Z ]*PRIVATE KEY-----).*?(-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
URL = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@\"'<>]*:)([^\s/@\"'<>${}\\\[\]]{3,})(?=@)", re.I)
BEARER = re.compile(r"(\bBearer\s+)(?=[A-Za-z._~+/-]*\d)([A-Za-z0-9._~+/-]{16,}=*)", re.I)
ASSIGN = re.compile(
    r"((?:api[_-]?key|access[_-]?key|private[_-]?key|secret(?:[_-]?key)?|token|passwd|password|pwd)"
    r"(?:\\?[\"'])?[ \t]*[:=][ \t]*(?:\\?[\"'])?)"
    r"(?=[^\s\"'\\,;]*\d)(?=[^\s\"'\\,;]*[A-Za-z])"
    r"([A-Za-z0-9_+/=!@#%^&*~-]{8,})(?![A-Za-z0-9_.(\[])",
    re.I,
)
# 搜尋片段從金鑰中間切開時看不到開頭，只剩「…」後面一長串
CUT = re.compile(r"^(…)(?=[A-Za-z_-]*\d)(?=[\d_-]*[A-Za-z])([A-Za-z0-9_-]{24,})")


def short(value):
    """長的值留末 4 碼供辨認；短的全部遮住。"""
    return f"…{value[-4:]}" if len(value) >= 20 else "••••"


def _prefixed(match):
    prefix = next(g for g in match.groups() if g)
    return prefix + short(match[0][len(prefix) :])


def mask(text):
    """回傳 (遮蔽後的文字, 遮蔽了幾處)。"""
    total = 0
    for pattern, change in (
        (PEM, r"\1 …已遮蔽… \2"),
        (PREFIXED, _prefixed),
        (URL, lambda m: m[1] + "••••"),
        (BEARER, lambda m: m[1] + short(m[2])),
        (ASSIGN, lambda m: m[1] + short(m[2])),
        (CUT, lambda m: m[1] + short(m[2])[1:]),
    ):
        text, found = pattern.subn(change, text)
        total += found
    return text, total


def redact(text):
    return mask(text)[0]
