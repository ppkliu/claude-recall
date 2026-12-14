# claude-recall

[English](README.md) | **繁體中文** | [简体中文](README.zh-CN.md)

**輕量的 Claude Code 與 Codex CLI 對話本機備份與網頁閱讀器。**

不用資料庫、不上雲、不怕紀錄過期。`claude-recall` 把 Claude Code 與 Codex CLI 的對話紀錄整理成純文字筆記，讓您在自己的電腦上用瀏覽器閱讀、搜尋和複製。

---

## 為什麼做這個

Claude Code 把每段對話以 JSON lines 存在 `~/.claude/projects/`。其中大部分是工具輸出、請求記錄和每行重複的中繼資料，真正的對話反而難以閱讀；舊對話過了清除期限還會被刪掉。`claude-recall` 保留一份安靜好讀的副本，同時完整備份原始檔。

## 功能

- **輕量、零依賴**：單一容器，只用 Python 標準函式庫，程式本身約用 20MB 記憶體。
- **精簡而非單純壓縮**：作者電腦上 810MB 的原始紀錄整理後約 12MB 純文字。保留的內容有：
  - 您的訊息、中途插話、回答提問的內容
  - AI 回覆
  - 每次工具呼叫一行摘要

  工具輸出、圖片和思考內容不放進筆記。
- **完整備份，依月份分段**：
  - 本月每段對話存一個 `.gz`。
  - 每月初把已結束的月份打包成一個 `.tar.xz`，逐檔比對 SHA-256 後才移開 `.gz`。
  - 作者的 806MB 紀錄只占 166MB。
  - 兩種格式 Windows 11 檔案總管都能直接開，筆記也隨時可以從備份重建。
- **純文字筆記格式**：每則開頭都有日期與時間，例如 `2026.12.14 12:41 Q:`、`2026.12.14 12:42 A:`，像個人的 `.txt` 筆記。
- **以複製為主**：每段一鍵複製、複製整段對話，或打開純文字版。
- **瀏覽**：
  - 側邊欄依最後活動時間列出對話標題，滑鼠停留時顯示完整標題、更新時間、開始日期與專案。頁首的專案選單可只看一個專案。
  - 側邊欄可拖曳分隔線調整寬度，最小收合成一排圖示，寬度會記住。
  - 對話內預設最新訊息在上，按鈕可切換。
  - 打開對話時只展開最上面 20 則，其餘摺疊成日期時間與開頭幾句；可逐則或全部展開、摺疊。
  - 每段對話會顯示原始檔、筆記、備份的路徑與同步時間，可展開或收合。
  - 每則訊息都連到它在原始紀錄的位置，點選後伺服器才解開那一段，可以看到筆記沒保留的工具輸出。
- **搜尋**：SQLite FTS5 trigram 索引，中英文子字串都能搜，結果與逐筆比對相同。可依月份、專案篩選，依時間或相關度排序（BM25，提問與最終回答的權重較高）。
- **深度搜尋**：掃描原始備份，找出筆記沒保留的內容，例如指令輸出和錯誤訊息。索引結果先出現（毫秒級），接著深度搜尋依「思考與摘要 → 工具呼叫 → 工具輸出與子代理」三段補上；提問與回答已由索引列出，不再重複。每段裡最新的命中排在最前面。工具呼叫只比對參數值，所以 `timeout` 這類參數名稱不算命中。系統附件與重複注入的文字會被排除。掃描由一支小型 Rust 程式負責（`core/`，在 Docker 映像內編譯），沒有時改用 Python。
- **搜尋文字庫**：Rust 核心為每段對話另存一份過濾後、zstd 壓縮的文字（806 MB 的紀錄約 23 MB）。深度搜尋全部月份約 0.1–0.4 秒（掃描原始紀錄約 1.3 秒），第一段約 0.1 秒就出現；原始內容頁約 20 毫秒開啟。文字庫是衍生資料：紀錄有變動的對話，在下次匯出重建前改讀備份。
- **遮蔽金鑰**：畫面、複製與純文字版都會遮住常見格式的 API key、token 與密碼，頁首可關閉。不會改動檔案；少見的格式可能遮不到。
- **整理後匯出**：把一段對話、整個專案或某個月份下載成 Markdown、純文字或單一 HTML 檔（可列印成 PDF），可以只留提問與最後回答，也可以保留全部。能只勾選幾則訊息，或從不同的搜尋結果勾選多段對話，合併成一份有目錄的文件。預設遮蔽金鑰。
- **AI 摘要用匯出**：附上摘要指示，太長時依您設定的字數切成多份。內容不會自動傳出去，由您貼給想用的 AI。
- **Markdown 顯示**：回答會排版，包含表格、清單與程式碼區塊；複製的仍是原文。頁首可以關閉。
- **同步按鈕**：立即更新筆記與搜尋，不必等每小時的排程。
- **深色模式**：預設跟隨系統，可手動切換。
- **自動同步**：筆記與搜尋索引每小時同步，完整備份每天 03:30，每月初打包已結束的月份。
- **本機、私密**：網頁只聽 localhost，資料不進 Git。

## 快速開始（Docker）

```bash
git clone git@github.com:ppkliu/claude-recall.git
cd claude-recall
mkdir -p ~/claude-recall-data && chmod 700 ~/claude-recall-data
docker compose up -d --build
```

打開 <http://localhost:8787>。

### Codex CLI 對話（選用）

在 `compose.yml` 旁邊建立 `.env`，再執行一次 `docker compose up -d`：

```bash
CODEX_DIR=/home/you/.codex/sessions
CODEX_TITLES=/home/you/.codex/session_index.jsonl
```

只會唯讀掛載這兩個路徑；`~/.codex` 的其他內容含登入資料，不會進到容器。Codex 的對話依工作目錄歸到同一個專案，並加上 `Codex` 標籤。腳本執行的 `codex exec` 與自動權限審查不是對話，而且可能很大，預設不收；設 `CODEX_ALL=1` 可以收錄。

### 資料目錄

建議先自己建立資料目錄，權限才由您決定。目錄不存在時，Docker 會用 root 建立；只要是空的，容器第一次啟動時會改成正確的擁有者。目錄無法寫入時，頁首會提示；使用者 ID 不是 1000 的人，請在 `.env` 設定 `UID` 與 `GID`。

### 另一顆硬碟的第二份備份（選用）

對話紀錄和備份通常在同一顆磁碟。想在別處再放一份，先在另一顆實體硬碟建立目錄，寫進 `.env`，再執行 `docker compose up -d`：

```bash
MIRROR_DIR=/mnt/other-disk/claude-recall-backup
```

每天複製三次 `raw/` 與 `md/`，並比對 SHA-256。頁首會顯示上次複製的時間，失敗時也會提示。要立即複製，執行 `docker exec -u 1000 claude-recall python3 /app/mirror.py`。這份複本沒有加密，可能含金鑰，不要放進雲端同步資料夾。

還原時，把 `raw/` 與 `md/` 複製回空的資料目錄再啟動容器，搜尋索引與文字庫會自動重建。

## 不用 Docker

需要 Python 3.9 以上。搜尋索引需要 SQLite 3.34 以上；SQLite 較舊時，搜尋會退回逐檔掃描。

```bash
python3 export_chats.py          # 筆記寫到 ~/claude-recall-data
python3 export_chats.py --raw    # 另外寫 gzip 備份
python3 server.py                # http://127.0.0.1:8787
```

`export_chats.py --rebuild` 會忽略時間戳，重新產生全部筆記與搜尋索引。`python3 raw_store.py pack` 會立即打包所有已結束的月份。`python3 raw_store.py text` 為沒有或已過期的對話建立搜尋文字庫（`--rebuild` 全部重建），需要 Rust 核心。`python3 raw_store.py verify` 以 SHA-256 驗證所有封存檔；`python3 raw_store.py clean-bak` 列出可以刪除的已打包 `.gz`，加 `--yes` 才會刪除。

沒有 Rust 核心也能深度搜尋，但沒有文字庫，一律掃描原始備份。想使用時，用穩定版 Rust 編譯（`cd core && cargo build --release`），再把 `RECALL_CORE` 指到 `core/target/release/recall-core`。

測試使用暫存目錄，不會碰到您的資料：

```bash
python3 -m unittest discover -s tests
```

## 設定

| 變數 | 預設值 | 用途 |
|---|---|---|
| `CHAT_DATA` | `~/claude-recall-data` | 主機上的資料目錄（Compose） |
| `PORT` | `8787` | 主機上的連接埠（Compose） |
| `TZ` | `Asia/Taipei` | 時間顯示與排程使用的時區 |
| `UID` / `GID` | `1000` | 容器寫出檔案的擁有者 |
| `CHAT_SRC` | `~/.claude/projects` | 來源紀錄（不用 Docker 時） |
| `CODEX_DIR`／`CODEX_TITLES` | 未設定 | 主機上 Codex CLI 的對話目錄與標題清單（Compose） |
| `CODEX_ALL` | 未設定 | 設 `1` 時也收錄 `codex exec` 與權限審查 |
| `MIRROR_DIR` | 未設定 | 另一顆硬碟上放第二份備份的目錄（Compose） |
| `ALLOWED_HOSTS` | 未設定 | 允許用來開啟網頁的其他網址名稱，逗號分隔（使用反向代理時）。`localhost` 與 IP 位址一律可用 |
| `CODEX_SRC` | `~/.codex/sessions` | Codex CLI 的對話（不用 Docker 時；目錄存在就自動收錄） |
| `CHAT_OUT` | `~/claude-recall-data` | 輸出目錄（不用 Docker 時） |
| `DEEP_WORKERS` | `3` | 深度搜尋同時掃描的月份數 |
| `DEEP_CONCURRENT` | `2` | 同時進行的深度搜尋上限，其餘排隊 |
| `RECALL_CORE` | `bin/recall-core` | Rust 核心的位置；設 `RECALL_NO_CORE=1` 改用 Python |
| `RECALL_TEXT_LEVEL` | `19` | 搜尋文字庫的 zstd 等級 |
| `RECALL_TEXT_WORKERS` | `1` | 建立文字庫的執行緒數；等級 19 時每個約 40 MB |

## 資料結構

```
~/claude-recall-data/
  md/<專案>/<日期>_<session>.md       精簡筆記
  raw/<專案>/<session>.jsonl.gz       原始備份（本月）
  raw/archive/<YYYY-MM>.tar.xz       原始備份（已結束的月份）
  raw/archive/<YYYY-MM>-codex.tar.xz Codex CLI 對話的封存檔
  raw/archive/manifest.json          哪段對話在哪個封存檔，含 SHA-256
  search.db                          搜尋索引（可從 md/ 重建）
  text/<專案>/<session>.jsonl.rtx    搜尋文字庫（可從 raw/ 重建）
  bak/raw/                           已打包的 .gz，用 clean-bak 清理
  state.json                         最後同步時間
  export.log                         匯出紀錄
  INDEX.md                           所有對話的清單
```

Claude Code 刪掉原始對話後，筆記和備份仍會保留。

## 同步時間

| 項目 | 更新時機 | 最長落後 |
|---|---|---|
| 筆記、搜尋索引、搜尋文字庫 | 容器啟動時，之後每小時 | 約 1 小時 |
| 完整備份 | 每天 03:30 | 約 24 小時 |
| 每月封存 | 每月 1–7 日 04:30 | 只處理已結束的月份；已封存的略過 |
| 封存檔驗證（SHA-256） | 每月 15 日 04:30 | 約 1 個月 |
| 第二份備份（選用） | 每天 05:00、13:00、21:00；每月 15 日 05:45 驗證 | 約 8 小時 |

同步停擺或封存檔驗證失敗時，網頁頂端會顯示提示。

排程設定在 [`crontab`](crontab)。月份已打包後才又續用的對話，會在本月另存一份新的 `.gz`。

## 在 Windows 開啟備份

- `.gz` 和 `.tar.xz` 可以直接用 Windows 11 23H2 以後的檔案總管開啟。
- Windows 10 請用 7-Zip。
- `.tar.xz` 是整個串流一起壓縮，開啟較大的月份要等幾秒。

## 安全

對話中可能貼過金鑰或密碼。

- 連接埠只開在 `127.0.0.1`，請勿對外開放。
- 資料目錄維持 `chmod 700`。
- `.gitignore` 排除所有資料檔，而且資料目錄本來就在 repo 之外。

## 路線圖

- [x] Claude Code 對話備份、精簡與本機網頁閱讀
- [x] 支援 OpenAI Codex CLI 對話
- [x] 每月 `.tar.xz` 封存、SQLite 搜尋索引、原始備份深度搜尋、點選才解壓的原始內容頁
- [x] 深度搜尋涵蓋全部月份：平行、由近到遠、邊找邊顯示，Rust 核心
- [x] 搜尋文字庫、深度搜尋結果分段顯示、新的在前
- [x] 深度搜尋：網頁加上專案篩選與分頁

設計文件：[docs/PLAN.md](docs/PLAN.md)、[docs/TODO.md](docs/TODO.md)、[docs/PHASE2_RESULT.md](docs/PHASE2_RESULT.md)。

## 說明

本專案為個人獨立開發，與 Anthropic、OpenAI 無關。

## 授權

本專案採用 [Apache License 2.0](LICENSE) 授權。
