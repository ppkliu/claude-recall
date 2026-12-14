# claude-recall

**English** | [繁體中文](README.zh-TW.md) | [简体中文](README.zh-CN.md)

**A lightweight, local web reader and archiver for Claude Code and Codex CLI sessions.**

Keep your AI coding conversations without a database, cloud sync, or expiring history. `claude-recall` distills Claude Code and Codex CLI session logs into plain-text notes that you can browse, search, and copy in your browser, on your own machine.

---

## Why

Claude Code stores every session as JSON lines under `~/.claude/projects/`. Most of that data is tool output, request records, and per-line metadata, so the conversation itself is hard to read, and old sessions are deleted after the cleanup period. `claude-recall` keeps a quiet, readable copy, plus a full backup of the raw files.

## Features

- **Lightweight, no dependencies**: one container, Python standard library only. The program itself uses about 20 MB of memory.
- **Distilled, not just compressed**: on the author's machine, 810 MB of raw logs became about 12 MB of plain text. It keeps your messages, mid-task interjections, answers to the assistant's questions, the assistant's replies, and one line per tool call. Tool output, images, and thinking blocks are left out of the notes.
- **Full raw backup, split by month**: the current month keeps one `.gz` per session. At the start of each month, the finished months are packed into one `.tar.xz` per month, and every file is checked by SHA-256 before the `.gz` files are moved aside. The author's 806 MB of logs take 166 MB. Both formats open in Windows 11 File Explorer, and notes can be rebuilt from the backup at any time.
- **Plain-text note format**: every message starts with its date and time, as in `2026.12.14 12:41 Q:` and `2026.12.14 12:42 A:`, like a personal `.txt` log.
- **Built for copying**: copy one block, the whole thread, or open the plain-text version.
- **Browsing**:
  - The sidebar lists conversation titles by last activity. Hover over one to see its full title, last update, start date and project. Use the project menu in the header to show one project only.
  - Drag the divider to resize the sidebar, or collapse it to a strip of icons. The width is remembered.
  - Inside a session, newest messages come first by default, with a button to switch.
  - A session opens with the first 20 messages expanded. The rest are folded to their date, time and opening words. Expand or fold them one by one, or all at once.
  - Each session shows the paths of its raw log, its notes file, and its backup, with their sync times, in a section you can expand or collapse.
  - Every message links to its place in the raw log. The server decompresses only that part when you click it, so you can see the tool output the notes leave out.
- **Search**: a SQLite FTS5 trigram index, so Chinese and English substrings both work, with the same results as a full scan. Filter by month or project, and sort by time or by relevance (BM25, with prompts and final answers weighted higher).
- **Deep search**: scan the raw backups for what the notes leave out, such as command output and error messages. Index results appear first, in milliseconds. Deep search then fills in three sections, in this order: thinking and summaries, tool calls, and tool output with subagents. Prompts and answers are left out of these sections because the index already lists them. Within each section, the newest hits come first. Tool calls match on parameter values only, so a parameter name such as `timeout` is not a hit. System attachments and repeated injected text are filtered out. The scanner is a small Rust program (`core/`, built inside the Docker image), with a pure-Python fallback.
- **Search text store**: the Rust core keeps a filtered, zstd-compressed copy of each session's text (about 23 MB for 806 MB of logs). Deep search across all months takes about 0.1–0.4 s, against about 1.3 s for scanning the raw logs, and its first section appears in about 0.1 s. Raw view opens in about 20 ms. The store is derived data: a session whose log has changed is read from the backup until the next export rebuilds it.
- **Secrets masked**: API keys, tokens and passwords in common formats are masked on the page, in copied text and in the plain-text view. A checkbox in the header turns it off. Files are never changed, and unusual formats can slip through.
- **Organized export**: download a session, a project or a month as Markdown, plain text or a single HTML file (print it to get a PDF), keeping only prompts and final answers or everything. Pick single messages, or tick sessions across searches and merge them into one document with a table of contents. Secrets are masked by default.
- **Export for AI summaries**: adds a summary prompt and splits long conversations into parts below a size you choose. Nothing is sent anywhere; you paste the files into the AI of your choice.
- **Markdown view**: answers are rendered with tables, lists and code blocks. Copying still gives the original text. A checkbox in the header turns it off.
- **Sync button**: updates notes and search right away instead of waiting for the hourly run.
- **Dark mode**: follows the system setting by default, with a toggle.
- **Runs on its own**: notes and the search index sync every hour, the full backup runs daily at 03:30, and finished months are packed at the start of each month.
- **Local and private**: the web page listens on localhost only, and your data never enters Git.

## Quick start (Docker)

```bash
git clone git@github.com:ppkliu/claude-recall.git
cd claude-recall
mkdir -p ~/claude-recall-data && chmod 700 ~/claude-recall-data
docker compose up -d --build
```

Open <http://localhost:8787>.

### Codex CLI sessions (optional)

Create a `.env` file next to `compose.yml`, then run `docker compose up -d` again:

```bash
CODEX_DIR=/home/you/.codex/sessions
CODEX_TITLES=/home/you/.codex/session_index.jsonl
```

Only these two paths are mounted, read-only. The rest of `~/.codex` holds login data and stays outside the container. Codex sessions join the project of their working directory and carry a `Codex` tag. Scripted `codex exec` runs and automatic approval reviews are skipped by default, because they are not conversations and can be large; `CODEX_ALL=1` includes them.

### Data directory

It is best to create the data directory yourself, so you control its permissions. If it is missing, Docker creates it as root, and the container corrects the owner on first start as long as it is empty. The page header warns when the directory is not writable; if your user ID is not 1000, set `UID` and `GID` in `.env`.

### Second copy on another disk (optional)

Session logs and their backups usually sit on the same disk. To keep a second copy elsewhere, create a directory on another physical disk and add it to `.env`, then run `docker compose up -d`:

```bash
MIRROR_DIR=/mnt/other-disk/claude-recall-backup
```

`raw/` and `md/` are copied three times a day and checked with SHA-256. The page header shows the last copy and warns when it fails. To copy now, run `docker exec -u 1000 claude-recall python3 /app/mirror.py`. The copy is not encrypted and may contain API keys, so keep it out of cloud-synced folders.

To restore, copy `raw/` and `md/` back into an empty data directory and start the container. The search index and text store are rebuilt automatically.

## Without Docker

Requires Python 3.9 or later. The search index needs SQLite 3.34 or later; with an older SQLite, search falls back to scanning the notes.

```bash
python3 export_chats.py          # write notes to ~/claude-recall-data
python3 export_chats.py --raw    # also write the gzip backup
python3 server.py                # http://127.0.0.1:8787
```

`export_chats.py --rebuild` regenerates every note and the search index, ignoring timestamps. `python3 raw_store.py pack` packs every finished month now. `python3 raw_store.py text` builds the search text store for sessions that are missing or out of date (`--rebuild` rebuilds all of it); it needs the Rust core. `python3 raw_store.py verify` checks every archive against its SHA-256 list, and `python3 raw_store.py clean-bak` lists the packed `.gz` files that are safe to delete (`--yes` deletes them).

Deep search works without the Rust core, but without the text store it always scans the raw backups. To use it, build it with stable Rust (`cd core && cargo build --release`) and point `RECALL_CORE` at `core/target/release/recall-core`.

Tests use temporary directories and never touch your data:

```bash
python3 -m unittest discover -s tests
```

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `CHAT_DATA` | `~/claude-recall-data` | Data directory on the host (Compose) |
| `PORT` | `8787` | Port on the host (Compose) |
| `TZ` | `Asia/Taipei` | Time zone for timestamps and the schedule |
| `UID` / `GID` | `1000` | Owner of the files the container writes |
| `CHAT_SRC` | `~/.claude/projects` | Source logs (when run without Docker) |
| `CODEX_DIR` / `CODEX_TITLES` | not set | Codex CLI session directory and title list on the host (Compose) |
| `CODEX_ALL` | not set | `1` also includes `codex exec` runs and approval reviews |
| `MIRROR_DIR` | not set | Directory on another disk for the second copy (Compose) |
| `ALLOWED_HOSTS` | not set | Extra host names the page may be opened with, comma separated (for a reverse proxy). `localhost` and IP addresses always work |
| `CODEX_SRC` | `~/.codex/sessions` | Codex CLI sessions (when run without Docker; used automatically if present) |
| `CHAT_OUT` | `~/claude-recall-data` | Output directory (when run without Docker) |
| `DEEP_WORKERS` | `3` | Months scanned at the same time by deep search |
| `DEEP_CONCURRENT` | `2` | Deep searches allowed at the same time; the rest wait in a queue |
| `RECALL_CORE` | `bin/recall-core` | Path to the Rust core; set `RECALL_NO_CORE=1` to use the Python scanner |
| `RECALL_TEXT_LEVEL` | `19` | zstd level of the search text store |
| `RECALL_TEXT_WORKERS` | `1` | Threads that build the text store; each needs about 40 MB at level 19 |

## Data layout

```
~/claude-recall-data/
  md/<project>/<date>_<session>.md       distilled notes
  raw/<project>/<session>.jsonl.gz       raw backup, current month
  raw/archive/<YYYY-MM>.tar.xz           raw backup, finished months
  raw/archive/<YYYY-MM>-codex.tar.xz     the same for Codex CLI sessions
  raw/archive/manifest.json              which session is in which archive, with SHA-256
  search.db                              search index (rebuildable from md/)
  text/<project>/<session>.jsonl.rtx     search text store (rebuildable from raw/)
  bak/raw/                               .gz files already packed; see clean-bak
  state.json                             last sync times
  export.log                             export history
  INDEX.md                               list of every session
```

Notes and backups are never deleted, even after Claude Code removes the original session.

## Sync schedule

| Item | Updated | Maximum delay |
|---|---|---|
| Notes, search index, search text store | at container start, then every hour | about 1 hour |
| Raw backup | daily at 03:30 | about 24 hours |
| Monthly archive | 1st–7th of each month at 04:30 | finished months only; packed months are skipped |
| Archive check (SHA-256) | 15th of each month at 04:30 | about 1 month |
| Second copy (optional) | 05:00, 13:00, 21:00; checked on the 15th at 05:45 | about 8 hours |

The page header shows a warning when a sync is overdue or an archive fails its check.

The schedule lives in [`crontab`](crontab). A session that continues after its month was packed keeps a fresh `.gz` in the current month.

## Opening backups on Windows

- `.gz` and `.tar.xz` open directly in Windows 11 23H2 or later File Explorer.
- On Windows 10, use 7-Zip.
- The `.tar.xz` files are compressed as one stream. Opening a large month takes a few seconds.

## Security

Conversations can contain pasted keys and passwords.

- The port is published on `127.0.0.1` only. Do not expose it to a network.
- Keep the data directory at `chmod 700`.
- `.gitignore` excludes all data files. The data directory sits outside the repository anyway.

## Roadmap

- [x] Claude Code session backup, distillation, and local web reader
- [x] OpenAI Codex CLI session support
- [x] Monthly `.tar.xz` archives, SQLite search index, deep search in raw backups, raw view on demand
- [x] Deep search across all months: parallel, newest first, streamed to the page, Rust core
- [x] Search text store and results in sections, newest first
- [x] Deep search: project filter and paging in the web page

Design notes (Traditional Chinese): [docs/PLAN.md](docs/PLAN.md), [docs/TODO.md](docs/TODO.md), [docs/PHASE2_RESULT.md](docs/PHASE2_RESULT.md).

## Note

This is an independent project and is not affiliated with Anthropic or OpenAI.

## License

Licensed under the [Apache License 2.0](LICENSE).
