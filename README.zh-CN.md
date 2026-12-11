# claude-recall

[English](README.md) | [繁體中文](README.zh-TW.md) | **简体中文**

**轻量的 Claude Code 对话本地备份与网页阅读器（Codex 支持规划中）。**

不用数据库、不上云、不怕记录过期。`claude-recall` 把 Claude Code 的对话记录整理成纯文本笔记，让你在自己的电脑上用浏览器阅读、搜索和复制。

---

## 为什么做这个

Claude Code 把每段对话以 JSON lines 存在 `~/.claude/projects/`。其中大部分是工具输出、请求记录和每行重复的元数据，真正的对话反而难以阅读；旧对话过了清理期限还会被删除。`claude-recall` 保留一份安静好读的副本，同时完整备份原始文件。

## 功能

- **轻量、零依赖**：单一容器，只用 Python 标准库，内存约 18MB。
- **精简而非单纯压缩**：作者电脑上 810MB 的原始记录整理后约 12MB 纯文本。保留的内容有：
  - 你的消息、中途插话、回答提问的内容
  - AI 回复
  - 每次工具调用一行摘要

  工具输出、图片和思考内容不放进笔记。
- **完整备份**：每个原始 `.jsonl` 都存一份 gzip（同样 810MB 压成 283MB），笔记随时可以从备份重建。
- **纯文本笔记格式**：日期行，接着 `Q 12:41:`、`A 12:41:`，像个人的 `.txt` 笔记。
- **以复制为主**：每段一键复制、复制整段对话，或打开纯文本版。
- **浏览**：
  - 项目按最近使用排序，对话按最后活动时间排序。
  - 对话内默认最新消息在上，按钮可切换。
  - 每段对话会显示原始文件、笔记、备份的路径与同步时间。
- **搜索**：可搜全部或单个项目，高亮关键字并自动滚动到第一个匹配位置。
- **深色模式**：默认跟随系统，可手动切换。
- **自动同步**：笔记每小时同步，完整备份每天 03:30。
- **本地、私密**：网页只监听 localhost，数据不进 Git。

## 快速开始（Docker）

```bash
git clone git@github.com:ppkliu/claude-recall.git
cd claude-recall
mkdir -p ~/claude-recall-data && chmod 700 ~/claude-recall-data
docker compose up -d --build
```

打开 <http://localhost:8787>。

首次启动前请先自己创建数据目录。目录不存在时，Docker 会用 root 创建，容器就无法写入。

## 不用 Docker

需要 Python 3.9 以上。

```bash
python3 export_chats.py          # 笔记写到 ~/claude-recall-data
python3 export_chats.py --raw    # 另外写 gzip 备份
python3 server.py                # http://127.0.0.1:8787
```

`export_chats.py --rebuild` 会忽略时间戳，重新生成全部笔记。

## 配置

| 变量 | 默认值 | 用途 |
|---|---|---|
| `CHAT_DATA` | `~/claude-recall-data` | 主机上的数据目录（Compose） |
| `PORT` | `8787` | 主机上的端口（Compose） |
| `TZ` | `Asia/Taipei` | 时间显示与定时任务使用的时区 |
| `UID` / `GID` | `1000` | 容器写出文件的所有者 |
| `CHAT_SRC` | `~/.claude/projects` | 来源记录（不用 Docker 时） |
| `CHAT_OUT` | `~/claude-recall-data` | 输出目录（不用 Docker 时） |

## 数据结构

```
~/claude-recall-data/
  md/<项目>/<日期>_<session>.md       精简笔记
  raw/<项目>/<session>.jsonl.gz       原始记录完整备份
  state.json                         最后同步时间
  export.log                         导出记录
  INDEX.md                           所有对话的清单
```

Claude Code 删除原始对话后，笔记和备份仍会保留。

## 同步时间

| 项目 | 更新时机 | 最长延迟 |
|---|---|---|
| 笔记 | 容器启动时，之后每小时 | 约 1 小时 |
| 完整备份 | 每天 03:30 | 约 24 小时 |

定时任务配置在 [`crontab`](crontab)。

## 安全

对话中可能粘贴过密钥或密码。

- 端口只开在 `127.0.0.1`，请勿对外开放。
- 数据目录保持 `chmod 700`。
- `.gitignore` 排除所有数据文件，而且数据目录本来就在 repo 之外。

## 路线图

- [x] Claude Code 对话备份、精简与本地网页阅读
- [ ] 支持 OpenAI Codex CLI 对话
- [ ] 按月份分段的 zstd 压缩：搜索时只解压需要的月份（备份预计从 283MB 降到 140–150MB）

设计文档（繁体中文）：[docs/PLAN.md](docs/PLAN.md)、[docs/TODO.md](docs/TODO.md)。

## 说明

本项目为个人独立开发，与 Anthropic、OpenAI 无关。

## 许可证

本项目采用 [Apache License 2.0](LICENSE) 许可。
