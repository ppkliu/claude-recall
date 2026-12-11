# claude-recall

[English](README.md) | **繁體中文** | [简体中文](README.zh-CN.md)

**輕量的 Claude Code 對話本機備份與網頁閱讀器（Codex 支援規劃中）。**

不用資料庫、不上雲、不怕紀錄過期。`claude-recall` 把 Claude Code 的對話紀錄整理成純文字筆記，讓您在自己的電腦上用瀏覽器閱讀、搜尋和複製。

---

## 為什麼做這個

Claude Code 把每段對話以 JSON lines 存在 `~/.claude/projects/`。其中大部分是工具輸出、請求記錄和每行重複的中繼資料，真正的對話反而難以閱讀；舊對話過了清除期限還會被刪掉。`claude-recall` 保留一份安靜好讀的副本，同時完整備份原始檔。

## 功能

- **輕量、零依賴**：單一容器，只用 Python 標準函式庫，記憶體約 18MB。
- **精簡而非單純壓縮**：作者電腦上 810MB 的原始紀錄整理後約 12MB 純文字。保留的內容有：
  - 您的訊息、中途插話、回答提問的內容
  - AI 回覆
  - 每次工具呼叫一行摘要

  工具輸出、圖片和思考內容不放進筆記。
- **完整備份**：每個原始 `.jsonl` 都存一份 gzip（同樣 810MB 壓成 283MB），筆記隨時可以從備份重建。
- **純文字筆記格式**：日期列，接著 `Q 12:41:`、`A 12:41:`，像個人的 `.txt` 筆記。
- **以複製為主**：每段一鍵複製、複製整段對話，或打開純文字版。
- **瀏覽**：
  - 專案依最近使用排序，對話依最後活動時間排序。
  - 對話內預設最新訊息在上，按鈕可切換。
  - 每段對話會顯示原始檔、筆記、備份的路徑與同步時間。
- **搜尋**：可搜全部或單一專案，標示關鍵字並自動捲到第一個符合的位置。
- **深色模式**：預設跟隨系統，可手動切換。
- **自動同步**：筆記每小時同步，完整備份每天 03:30。
- **本機、私密**：網頁只聽 localhost，資料不進 Git。

## 快速開始（Docker）

```bash
git clone git@github.com:ppkliu/claude-recall.git
cd claude-recall
mkdir -p ~/claude-recall-data && chmod 700 ~/claude-recall-data
docker compose up -d --build
```

打開 <http://localhost:8787>。

第一次啟動前請先自己建立資料目錄。目錄不存在時，Docker 會用 root 建立，容器就無法寫入。

## 不用 Docker

需要 Python 3.9 以上。

```bash
python3 export_chats.py          # 筆記寫到 ~/claude-recall-data
python3 export_chats.py --raw    # 另外寫 gzip 備份
python3 server.py                # http://127.0.0.1:8787
```

`export_chats.py --rebuild` 會忽略時間戳，重新產生全部筆記。

## 設定

| 變數 | 預設值 | 用途 |
|---|---|---|
| `CHAT_DATA` | `~/claude-recall-data` | 主機上的資料目錄（Compose） |
| `PORT` | `8787` | 主機上的連接埠（Compose） |
| `TZ` | `Asia/Taipei` | 時間顯示與排程使用的時區 |
| `UID` / `GID` | `1000` | 容器寫出檔案的擁有者 |
| `CHAT_SRC` | `~/.claude/projects` | 來源紀錄（不用 Docker 時） |
| `CHAT_OUT` | `~/claude-recall-data` | 輸出目錄（不用 Docker 時） |

## 資料結構

```
~/claude-recall-data/
  md/<專案>/<日期>_<session>.md       精簡筆記
  raw/<專案>/<session>.jsonl.gz       原始紀錄完整備份
  state.json                         最後同步時間
  export.log                         匯出紀錄
  INDEX.md                           所有對話的清單
```

Claude Code 刪掉原始對話後，筆記和備份仍會保留。

## 同步時間

| 項目 | 更新時機 | 最長落後 |
|---|---|---|
| 筆記 | 容器啟動時，之後每小時 | 約 1 小時 |
| 完整備份 | 每天 03:30 | 約 24 小時 |

排程設定在 [`crontab`](crontab)。

## 安全

對話中可能貼過金鑰或密碼。

- 連接埠只開在 `127.0.0.1`，請勿對外開放。
- 資料目錄維持 `chmod 700`。
- `.gitignore` 排除所有資料檔，而且資料目錄本來就在 repo 之外。

## 路線圖

- [x] Claude Code 對話備份、精簡與本機網頁閱讀
- [ ] 支援 OpenAI Codex CLI 對話
- [ ] 依月份分段的 zstd 壓縮：搜尋時只解開需要的月份（備份預估從 283MB 降到 140–150MB）

設計文件：[docs/PLAN.md](docs/PLAN.md)、[docs/TODO.md](docs/TODO.md)。

## 說明

本專案為個人獨立開發，與 Anthropic、OpenAI 無關。

## 授權

本專案採用 [Apache License 2.0](LICENSE) 授權。
