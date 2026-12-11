# claude-recall

**English** | [繁體中文](README.zh-TW.md) | [简体中文](README.zh-CN.md)

**A lightweight, local web reader and archiver for Claude Code sessions (Codex support planned).**

Keep your AI coding conversations without a database, cloud sync, or expiring history. `claude-recall` distills Claude Code session logs into plain-text notes that you can browse, search, and copy in your browser, on your own machine.

---

## Why

Claude Code stores every session as JSON lines under `~/.claude/projects/`. Most of that data is tool output, request records, and per-line metadata, so the conversation itself is hard to read, and old sessions are deleted after the cleanup period. `claude-recall` keeps a quiet, readable copy, plus a full backup of the raw files.

## Features

- **Lightweight, no dependencies**: one container, Python standard library only. About 18 MB of RAM in use.
- **Distilled, not just compressed**: on the author's machine, 810 MB of raw logs became about 12 MB of plain text. It keeps your messages, mid-task interjections, answers to the assistant's questions, the assistant's replies, and one line per tool call. Tool output, images, and thinking blocks are left out of the notes.
- **Full raw backup**: a gzip copy of every original `.jsonl` (283 MB for the same 810 MB). Notes can be rebuilt from it at any time.
- **Plain-text note format**: a date line, then `Q 12:41:` and `A 12:41:`, like a personal `.txt` log.
- **Built for copying**: copy one block, the whole thread, or open the plain-text version.
- **Browsing**:
  - Projects are sorted by most recent use, sessions by last activity.
  - Inside a session, newest messages come first by default, with a button to switch.
  - Each session shows the paths of its raw log, its notes file, and its backup, with their sync times.
- **Search**: full-text search across all projects or one project, with highlighting and auto-scroll to the first match.
- **Dark mode**: follows the system setting by default, with a toggle.
- **Runs on its own**: notes sync every hour, and the full backup runs daily at 03:30.
- **Local and private**: the web page listens on localhost only, and your data never enters Git.

## Quick start (Docker)

```bash
git clone git@github.com:ppkliu/claude-recall.git
cd claude-recall
mkdir -p ~/claude-recall-data && chmod 700 ~/claude-recall-data
docker compose up -d --build
```

Open <http://localhost:8787>.

Create the data directory yourself before the first start. If it is missing, Docker creates it as root, and the container cannot write to it.

## Without Docker

Requires Python 3.9 or later.

```bash
python3 export_chats.py          # write notes to ~/claude-recall-data
python3 export_chats.py --raw    # also write the gzip backup
python3 server.py                # http://127.0.0.1:8787
```

`export_chats.py --rebuild` regenerates every note and ignores timestamps.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `CHAT_DATA` | `~/claude-recall-data` | Data directory on the host (Compose) |
| `PORT` | `8787` | Port on the host (Compose) |
| `TZ` | `Asia/Taipei` | Time zone for timestamps and the schedule |
| `UID` / `GID` | `1000` | Owner of the files the container writes |
| `CHAT_SRC` | `~/.claude/projects` | Source logs (when run without Docker) |
| `CHAT_OUT` | `~/claude-recall-data` | Output directory (when run without Docker) |

## Data layout

```
~/claude-recall-data/
  md/<project>/<date>_<session>.md       distilled notes
  raw/<project>/<session>.jsonl.gz       full backup of the raw logs
  state.json                             last sync times
  export.log                             export history
  INDEX.md                               list of every session
```

Notes and backups are never deleted, even after Claude Code removes the original session.

## Sync schedule

| Item | Updated | Maximum delay |
|---|---|---|
| Notes | at container start, then every hour | about 1 hour |
| Raw backup | daily at 03:30 | about 24 hours |

The schedule lives in [`crontab`](crontab).

## Security

Conversations can contain pasted keys and passwords.

- The port is published on `127.0.0.1` only. Do not expose it to a network.
- Keep the data directory at `chmod 700`.
- `.gitignore` excludes all data files. The data directory sits outside the repository anyway.

## Roadmap

- [x] Claude Code session backup, distillation, and local web reader
- [ ] OpenAI Codex CLI session support
- [ ] Monthly segmented compression with zstd: decompress only the months a search needs (about 283 MB to 140 to 150 MB for backups)

Design notes (Traditional Chinese): [docs/PLAN.md](docs/PLAN.md), [docs/TODO.md](docs/TODO.md).

## Note

This is an independent project and is not affiliated with Anthropic or OpenAI.

## License

Licensed under the [Apache License 2.0](LICENSE).
