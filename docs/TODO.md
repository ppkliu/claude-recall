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

## 第二階段：冷熱分層備份＋SQLite 搜尋（評估見 [PHASE2_EVAL.md](PHASE2_EVAL.md)）

- [x] 第一版評估：zstd（2026-12-11）
- [x] 第二版評估：Windows 可開啟格式（gz／zip／tar.xz）實測、SQLite FTS5 實測、SWOT（2026-12-11）
- [x] 每月打包工具：上個月 `.gz` → `raw/archive/<YYYY-MM>.tar.xz`（cron 每月 1 日）
- [x] 打包後逐檔比對 SHA-256，一致才把 `.gz` 移到 `bak/`
- [x] 已打包的對話又更新時，本月照常產生新的 `.gz`
- [x] 打包時容器記憶體上限調到 192MB
- [x] `search.db`：FTS5 trigram `detail=none`、WAL，匯出時逐檔增量更新
- [x] 網頁搜尋改用 SQLite（LIKE），加上月份與專案篩選；沒有索引時退回逐檔掃描
- [x] 搜尋方案評估：二字詞索引、ripgrep、FTS5、BM25、類似專案（[SEARCH_EVAL.md](SEARCH_EVAL.md)）
- [x] 搜尋結果「時間／相關度」排序（命中結果上以 Python 算 BM25）
- [x] 匯出時記錄每則訊息的原始行號；對話頁加「查看原始內容」（後台串流解壓、分頁顯示）
- [x] 指定月份的深度搜尋：串流解壓原始備份，過濾系統附件，只解析命中行
- [x] 對話頁的備份路徑支援「`<月份>.tar.xz` 內的檔案」
- [x] README／PLAN 更新備份格式，說明 Windows 10 的開啟方式（7-Zip）
- [x] 實作結果分析（[PHASE2_RESULT.md](PHASE2_RESULT.md)）；修正舊版 SQLite 兩字中文查詢回 0 筆的問題
- [x] 端對端測試 `tests/test_recall.py`（9 項，SQLite 3.37／3.54 皆通過）
- [x] 深度搜尋涵蓋全部月份：由近到遠平行掃描，邊找邊顯示；搜尋頁先顯示索引結果
- [x] Rust 核心 `recall-core`（Docker 兩階段建置），Python 只當介面；沒有核心時退回 Python 行程
- [x] 改用內附 xz 5.8 的 `liblzma` crate（`xz2` 內附的 5.2 解壓較慢）
- [ ] 使用者確認封存檔後，刪除 `~/claude-recall-data/bak/raw/`（約 239MB）
- [ ] 深度搜尋：網頁加上專案篩選與分頁（程式已支援專案參數）
- [ ] 觀察 2027-01-01 第一次自動打包的 `export.log`（`verified: true`）
- [ ] ~~zstd、zip LZMA／bzip2、原始檔存進 SQLite、FTS5 預設斷詞與 contentless~~（實測不符需求，放棄）

## 第三階段：可選

- [ ] 多區塊 `.tar.xz`（約 32MB 一塊），讓最大的月份也能多核心解壓（需重新打包，先評估）
- [ ] 資料量大到搜尋變慢時，為每月建 SQLite FTS5 trigram 索引
- [ ] 子代理對話連到所屬的主對話頁
- [ ] 單元測試：匯出規則、路徑防護、`pasted_content` 處理
- [ ] 確認 WSL 開機時 Docker 自動啟動
