# claude-recall 待辦清單

設計細節見 [PLAN.md](PLAN.md)。

## 已完成（2026-12-11）

- [x] 匯出精簡 Markdown，含中途插話與回答提問
- [x] 增量匯出：精簡檔沿用來源修改時間，沒變就跳過
- [x] `--raw` gzip 備份（串流壓縮）、`--rebuild` 全部重建
- [x] 容器：python:alpine＋crond＋網頁服務，只綁 127.0.0.1，記憶體上限 128MB
- [x] 排程：精簡檔每小時、備份每天 03:30；`state.json` 記錄同步時間
- [x] 網頁：專案依最近使用排序、對話依時間排序、全文搜尋
- [x] 網頁：txt 格式、逐段複製、複製全部、純文字版
- [x] 網頁：時間倒序為預設，可切換
- [x] 網頁：`pasted_content` 的 id 改成標籤，不顯示在文字中
- [x] 網頁：顯示原始、精簡、備份路徑與時間，落後時標示
- [x] 網頁：深色模式
- [x] 程式移到 `sideporj/claude-recall`，資料移到 `~/claude-recall-data`
- [x] 規劃書與待辦清單

## 第一階段：上 git

- [x] `git init`，確認 `.gitignore` 擋住所有資料檔
- [x] README（英文、繁中、簡中）：安裝、啟動、資料位置、安全注意事項
- [ ] 首次 commit 前掃描：金鑰、個人資訊、工具品牌字樣
- [x] 設定 remote：`git@github.com:ppkliu/claude-recall.git`（只 commit，不自動 push）

## 第二階段：分段壓縮（需確認後再做）

- [ ] 確認 `python:3.14-alpine` 內建 `compression.zstd`；改映像檔版本
- [ ] 備份由 gzip 改為逐檔 zstd（`raw/*.jsonl.zst`）
- [ ] 驗證新備份與舊 `.gz` 解開後逐位元組一致，之後把 `.gz` 移到 `bak/`
- [ ] 建立 `catalog.json`：每段對話的專案、標題、起訖時間、月份、檔案位置
- [ ] 實作每月封存：上個月 hot → `cold/<YYYY-MM>/`（md 合併成一個 zst、raw 使用月字典）
- [ ] 封存後被續用的對話保留在 hot
- [ ] 網頁讀取 cold 資料：單一對話只解開自己的檔，搜尋只解開範圍內的月份
- [ ] 搜尋加時間範圍篩選（月份）
- [ ] 量測：備份總大小、單月搜尋耗時、容器記憶體

## 第三階段：可選

- [ ] 資料量大到搜尋變慢時，為每月建 SQLite FTS5 trigram 索引
- [ ] 子代理對話連到所屬的主對話頁
- [ ] 單元測試：匯出規則、路徑防護、`pasted_content` 處理
- [ ] 確認 WSL 開機時 Docker 自動啟動
