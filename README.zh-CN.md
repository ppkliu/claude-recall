# claude-recall

[English](README.md) | [繁體中文](README.zh-TW.md) | **简体中文**

**轻量的 Claude Code 与 Codex CLI 对话本地备份与网页阅读器。**

不用数据库、不上云、不怕记录过期。`claude-recall` 把 Claude Code 与 Codex CLI 的对话记录整理成纯文本笔记，让你在自己的电脑上用浏览器阅读、搜索和复制。

---

## 为什么做这个

Claude Code 把每段对话以 JSON lines 存在 `~/.claude/projects/`。其中大部分是工具输出、请求记录和每行重复的元数据，真正的对话反而难以阅读；旧对话过了清理期限还会被删除。`claude-recall` 保留一份安静好读的副本，同时完整备份原始文件。

## 功能

- **轻量、零依赖**：单一容器，只用 Python 标准库，程序本身约用 20MB 内存。
- **精简而非单纯压缩**：作者电脑上 810MB 的原始记录整理后约 12MB 纯文本。保留的内容有：
  - 你的消息、中途插话、回答提问的内容
  - AI 回复
  - 每次工具调用一行摘要

  工具输出、图片和思考内容不放进笔记。
- **完整备份，按月份分段**：
  - 本月每段对话存一个 `.gz`。
  - 每月初把已结束的月份打包成一个 `.tar.xz`，逐个文件比对 SHA-256 后才移开 `.gz`。
  - 作者的 806MB 记录只占 166MB。
  - 两种格式 Windows 11 文件资源管理器都能直接打开，笔记也随时可以从备份重建。
- **纯文本笔记格式**：每条开头都有日期与时间，例如 `2026.12.14 12:41 Q:`、`2026.12.14 12:42 A:`，像个人的 `.txt` 笔记。
- **以复制为主**：每段一键复制、复制整段对话，或打开纯文本版。
- **浏览**：
  - 侧边栏按最后活动时间列出对话标题，鼠标悬停时显示完整标题、更新时间、开始日期与项目。页首的项目菜单可只看一个项目。
  - 侧边栏可拖动分隔线调整宽度，最小收合成一排图标，宽度会记住。
  - 对话内默认最新消息在上，按钮可切换。
  - 打开对话时只展开最上面 20 条，其余折叠成日期时间与开头几句；可逐条或全部展开、折叠。
  - 每段对话会显示原始文件、笔记、备份的路径与同步时间，可展开或收合。
  - 每条消息都链接到它在原始记录中的位置，点击后服务器才解压那一段，可以看到笔记没保留的工具输出。
- **搜索**：SQLite FTS5 trigram 索引，中英文子串都能搜，结果与逐条比对相同。可按月份、项目筛选，按时间或相关度排序（BM25，提问与最终回答的权重较高）。
- **深度搜索**：扫描原始备份，找出笔记没保留的内容，例如命令输出和错误信息。索引结果先出现（毫秒级），接着深度搜索依「思考与摘要 → 工具调用 → 工具输出与子代理」三段补上；提问与回答已由索引列出，不再重复。每段里最新的命中排在最前面。工具调用只比对参数值，所以 `timeout` 这类参数名称不算命中。系统附件与重复注入的文字会被排除。扫描由一个小型 Rust 程序负责（`core/`，在 Docker 镜像内编译），没有时改用 Python。
- **搜索文字库**：Rust 核心为每段对话另存一份过滤后、zstd 压缩的文字（806 MB 的记录约 23 MB）。深度搜索全部月份约 0.1–0.4 秒（扫描原始记录约 1.3 秒），第一段约 0.1 秒就出现；原始内容页约 20 毫秒打开。文字库是衍生数据：记录有变动的对话，在下次导出重建前改读备份。
- **遮蔽密钥**：页面、复制与纯文本版都会遮住常见格式的 API key、token 与密码，页首可关闭。不会改动文件；少见的格式可能遮不到。
- **整理后导出**：把一段对话、整个项目或某个月份下载成 Markdown、纯文本或单一 HTML 文件（可打印成 PDF），可以只留提问与最后回答，也可以保留全部。能只勾选几条消息，或从不同的搜索结果勾选多段对话，合并成一份有目录的文档。默认遮蔽密钥。
- **AI 摘要用导出**：附上摘要指示，太长时按你设置的字数切成多份。内容不会自动传出去，由你贴给想用的 AI。
- **Markdown 显示**：回答会排版，包含表格、列表与代码块；复制的仍是原文。页首可以关闭。
- **同步按钮**：立即更新笔记与搜索，不必等每小时的计划任务。
- **深色模式**：默认跟随系统，可手动切换。
- **自动同步**：笔记与搜索索引每小时同步，完整备份每天 03:30，每月初打包已结束的月份。
- **本地、私密**：网页只监听 localhost，数据不进 Git。

## 快速开始（Docker）

```bash
git clone git@github.com:ppkliu/claude-recall.git
cd claude-recall
mkdir -p ~/claude-recall-data && chmod 700 ~/claude-recall-data
docker compose up -d --build
```

打开 <http://localhost:8787>。

### Codex CLI 对话（可选）

在 `compose.yml` 旁边建立 `.env`，再执行一次 `docker compose up -d`：

```bash
CODEX_DIR=/home/you/.codex/sessions
CODEX_TITLES=/home/you/.codex/session_index.jsonl
```

只会只读挂载这两个路径；`~/.codex` 的其他内容含登录数据，不会进到容器。Codex 的对话按工作目录归到同一个项目，并加上 `Codex` 标签。脚本执行的 `codex exec` 与自动权限审查不是对话，而且可能很大，默认不收；设 `CODEX_ALL=1` 可以收录。

### 数据目录

建议先自己创建数据目录，权限才由你决定。目录不存在时，Docker 会用 root 创建；只要是空的，容器首次启动时会改成正确的所有者。目录无法写入时，页首会提示；用户 ID 不是 1000 的人，请在 `.env` 设置 `UID` 与 `GID`。

### 另一块硬盘的第二份备份（可选）

对话记录和备份通常在同一块磁盘。想在别处再放一份，先在另一块物理硬盘建立目录，写进 `.env`，再执行 `docker compose up -d`：

```bash
MIRROR_DIR=/mnt/other-disk/claude-recall-backup
```

每天复制三次 `raw/` 与 `md/`，并比对 SHA-256。页首会显示上次复制的时间，失败时也会提示。要立即复制，执行 `docker exec -u 1000 claude-recall python3 /app/mirror.py`。这份副本没有加密，可能含密钥，不要放进云端同步文件夹。

还原时，把 `raw/` 与 `md/` 复制回空的数据目录再启动容器，搜索索引与文本库会自动重建。

## 不用 Docker

需要 Python 3.9 以上。搜索索引需要 SQLite 3.34 以上；SQLite 较旧时，搜索会退回逐个文件扫描。

```bash
python3 export_chats.py          # 笔记写到 ~/claude-recall-data
python3 export_chats.py --raw    # 另外写 gzip 备份
python3 server.py                # http://127.0.0.1:8787
```

`export_chats.py --rebuild` 会忽略时间戳，重新生成全部笔记与搜索索引。`python3 raw_store.py pack` 会立即打包所有已结束的月份。`python3 raw_store.py text` 为没有或已过期的对话建立搜索文字库（`--rebuild` 全部重建），需要 Rust 核心。`python3 raw_store.py verify` 以 SHA-256 验证所有归档；`python3 raw_store.py clean-bak` 列出可以删除的已打包 `.gz`，加 `--yes` 才会删除。

没有 Rust 核心也能深度搜索，但没有文字库，一律扫描原始备份。想使用时，用稳定版 Rust 编译（`cd core && cargo build --release`），再把 `RECALL_CORE` 指到 `core/target/release/recall-core`。

测试使用临时目录，不会碰到你的数据：

```bash
python3 -m unittest discover -s tests
```

## 配置

| 变量 | 默认值 | 用途 |
|---|---|---|
| `CHAT_DATA` | `~/claude-recall-data` | 主机上的数据目录（Compose） |
| `PORT` | `8787` | 主机上的端口（Compose） |
| `TZ` | `Asia/Taipei` | 时间显示与定时任务使用的时区 |
| `UID` / `GID` | `1000` | 容器写出文件的所有者 |
| `CHAT_SRC` | `~/.claude/projects` | 来源记录（不用 Docker 时） |
| `CODEX_DIR`／`CODEX_TITLES` | 未设置 | 主机上 Codex CLI 的对话目录与标题清单（Compose） |
| `CODEX_ALL` | 未设置 | 设 `1` 时也收录 `codex exec` 与权限审查 |
| `MIRROR_DIR` | 未设置 | 另一块硬盘上放第二份备份的目录（Compose） |
| `ALLOWED_HOSTS` | 未设置 | 允许用来打开网页的其他网址名称，逗号分隔（使用反向代理时）。`localhost` 与 IP 地址一律可用 |
| `CODEX_SRC` | `~/.codex/sessions` | Codex CLI 的对话（不用 Docker 时；目录存在就自动收录） |
| `CHAT_OUT` | `~/claude-recall-data` | 输出目录（不用 Docker 时） |
| `DEEP_WORKERS` | `3` | 深度搜索同时扫描的月份数 |
| `DEEP_CONCURRENT` | `2` | 同时进行的深度搜索上限，其余排队 |
| `RECALL_CORE` | `bin/recall-core` | Rust 核心的位置；设 `RECALL_NO_CORE=1` 改用 Python |
| `RECALL_TEXT_LEVEL` | `19` | 搜索文字库的 zstd 等级 |
| `RECALL_TEXT_WORKERS` | `1` | 建立文字库的线程数；等级 19 时每个约 40 MB |

## 数据结构

```
~/claude-recall-data/
  md/<项目>/<日期>_<session>.md       精简笔记
  raw/<项目>/<session>.jsonl.gz       原始备份（本月）
  raw/archive/<YYYY-MM>.tar.xz       原始备份（已结束的月份）
  raw/archive/<YYYY-MM>-codex.tar.xz Codex CLI 对话的归档
  raw/archive/manifest.json          哪段对话在哪个归档文件，含 SHA-256
  search.db                          搜索索引（可从 md/ 重建）
  text/<项目>/<session>.jsonl.rtx    搜索文字库（可从 raw/ 重建）
  bak/raw/                           已打包的 .gz，用 clean-bak 清理
  state.json                         最后同步时间
  export.log                         导出记录
  INDEX.md                           所有对话的清单
```

Claude Code 删除原始对话后，笔记和备份仍会保留。

## 同步时间

| 项目 | 更新时机 | 最长延迟 |
|---|---|---|
| 笔记、搜索索引、搜索文字库 | 容器启动时，之后每小时 | 约 1 小时 |
| 完整备份 | 每天 03:30 | 约 24 小时 |
| 每月归档 | 每月 1–7 日 04:30 | 只处理已结束的月份；已归档的略过 |
| 归档验证（SHA-256） | 每月 15 日 04:30 | 约 1 个月 |
| 第二份备份（可选） | 每天 05:00、13:00、21:00；每月 15 日 05:45 验证 | 约 8 小时 |

同步停滞或归档验证失败时，网页顶端会显示提示。

定时任务配置在 [`crontab`](crontab)。月份已打包后才又继续使用的对话，会在本月另存一份新的 `.gz`。

## 在 Windows 打开备份

- `.gz` 和 `.tar.xz` 可以直接用 Windows 11 23H2 以后的文件资源管理器打开。
- Windows 10 请用 7-Zip。
- `.tar.xz` 是整个流一起压缩，打开较大的月份要等几秒。

## 安全

对话中可能粘贴过密钥或密码。

- 端口只开在 `127.0.0.1`，请勿对外开放。
- 数据目录保持 `chmod 700`。
- `.gitignore` 排除所有数据文件，而且数据目录本来就在 repo 之外。

## 路线图

- [x] Claude Code 对话备份、精简与本地网页阅读
- [x] 支持 OpenAI Codex CLI 对话
- [x] 每月 `.tar.xz` 归档、SQLite 搜索索引、原始备份深度搜索、点击才解压的原始内容页
- [x] 深度搜索涵盖全部月份：并行、由近到远、边找边显示，Rust 核心
- [x] 搜索文字库、深度搜索结果分段显示、新的在前
- [x] 深度搜索：网页加上项目筛选与分页

设计文档（繁体中文）：[docs/PLAN.md](docs/PLAN.md)、[docs/TODO.md](docs/TODO.md)、[docs/PHASE2_RESULT.md](docs/PHASE2_RESULT.md)。

## 说明

本项目为个人独立开发，与 Anthropic、OpenAI 无关。

## 许可证

本项目采用 [Apache License 2.0](LICENSE) 许可。
