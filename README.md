<p align="center">
  <img src="assets/banner.svg" alt="webcli — Persistent Browser Terminal Hub for AI Coding Agents & Local LaTeX IDE" width="100%">
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MITNC--1.1-red.svg" alt="License: MITNC-1.1"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-3776ab.svg" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/backend-Tornado%20%2B%20PTY-10a37f.svg" alt="Tornado + PTY">
  <img src="https://img.shields.io/badge/frontend-Zero%20Build%20(xterm.js%20%2B%20CodeMirror%20%2B%20PDF.js)-4c8df6.svg" alt="Zero Build Frontend">
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
</p>

**webcli** is a lightweight, self-hosted browser workspace for running persistent AI coding CLI agents (**Claude Code**, **Codex**, **Antigravity**, and plain shells) on a Linux dev box or container — bundled with a built-in **File Browser**, **PDF Compiler**, **Local Overleaf LaTeX IDE (with bidirectional SyncTeX)**, and **Pod / GPFS Resource Monitor**.

---

## Features

- **Persistent PTY Sessions** — Every CLI runs inside a server-owned PTY with a 4 MiB ring buffer. Close or refresh your browser anytime; sessions stay alive and scrollback replays smoothly when you reconnect.
- **Unified Multi-Agent Sidebar** — Organizes **Claude Code**, **Codex**, **Antigravity**, and **Shell** into folders with live sessions, external terminal sessions, folded conversations, and read-only CLI history discovery (`claude --resume` / `codex resume` / `agy --conversation`).
- **One-Click Fold & Clean Process-Tree Termination** — Folding a conversation moves it into the resumable list while cleanly terminating its entire process tree (including detached subagents and tmux panes).
- **Clipboard Screenshots & Drag-and-Drop Uploads** — Paste screenshots (`Cmd/Ctrl+V`), drag files onto the terminal, or click Upload. Files save to `uploads/<date>/` and paths are inserted straight into the active CLI (automatically turning images into `[Image #1]` attachments in Claude Code / Codex).
- **Clickable Terminal File Paths** — File paths printed in terminal output (`.pdf`, `.png`, `.md`, `.html`, etc.) are clickable and open directly in a new tab with sandboxed headers; hidden directories (`.ssh`, `.secrets`, etc.) are strictly blocked.
- **Built-in File Browser (`Alt+O`)** — Browse workspace directories, sort by name or modification time, recursively search subdirectories, preview text/code/images/PDFs inline, copy or insert paths into the active terminal, or jump directly to PDF compilation / Overleaf.
- **Streaming PDF Compiler (`Alt+P`)** — Auto-detects `.tex` (prioritizing `main.tex` / `\documentclass`), `.md`, and `.html` sources; compiles via **Tectonic** / `latexmk` / `xelatex` / `pdflatex` or headless **Chromium**, streams live compiler logs, lets you send errors directly to the active agent to fix, and previews the compiled PDF side-by-side.
- **Local Overleaf LaTeX IDE (`/overleaf.html`)** — Full three-pane LaTeX IDE backed directly by local files (no Docker or MongoDB required):
  - Project file tree + section outline + file upload / create / rename / delete
  - CodeMirror 5 editor with syntax highlighting, `\cite{}` / `\ref{}` autocomplete, save-to-compile, inline error markers, and external-edit conflict protection (safe alongside AI agents editing the same repo)
  - PDF.js continuous multi-page viewer + **bidirectional SyncTeX** (Source → PDF highlight, double-click PDF → exact `.tex` line)
- **Live Resource & Storage Monitor** — Real-time cgroup CPU & memory meters, sparklines, grouped process breakdown (click a process to jump to its session), plus **GPFS / clustered storage monitoring** (VFS throughput/IOPS, PSI pressure, D-state kernel wait channels, metadata & 4 KiB write+fsync latency probes, capacity/inodes, and overload alerts).
- **Optional Persona Integration** — Built-in HTTP + WebSocket reverse proxy (`/persona-app/`) and local node/herdr diagnostics modal when Persona is installed on the host.
- **Zero Frontend Build Step** — Pure Python (`tornado` + stdlib) backend and vendored static assets (`xterm.js 6`, `CodeMirror 5`, `PDF.js 4`). Works offline and behind reverse proxies (e.g., `code-server`'s `/proxy/7788/`).

---

## Quick Start

### 1. Install dependencies

Requires **Python 3.10+** (Linux recommended; uses `pty` and `/proc` for process/resource inspection).

```bash
git clone https://github.com/Aloyshaaaa/webcli.git
cd webcli
pip install -r requirements.txt
```

### 2. Configure (optional)

Copy `.env.example` to `.env` if you want to customize the workspace root, CLI wrapper scripts, or ports:

```bash
cp .env.example .env
```

### 3. Start the server

```bash
./webcli.sh start    # start in background on 127.0.0.1:7788
./webcli.sh status   # check status
./webcli.sh restart  # restart
./webcli.sh stop     # stop
```

Or run directly in the foreground:

```bash
python3 -I server.py --host 127.0.0.1 --port 7788
```

Then open **http://127.0.0.1:7788/** in your browser (or `http://<your-code-server>/proxy/7788/` when behind code-server).

---

## Remote Access via SSH Tunnel (macOS / Linux)

`webcli` intentionally binds to `127.0.0.1` only. To access a remote dev box from your laptop, use `mac-webcli.sh`:

```bash
WEBCLI_SSH_HOST="user@your-dev-box" \
WEBCLI_SSH_PORT=22 \
WEBCLI_REMOTE_DIR="~/webcli" \
./mac-webcli.sh
```

It opens an SSH local port forward (`-L 7788:127.0.0.1:7788`), starts `webcli` remotely if needed, and automatically opens `http://localhost:7788/` in your browser. Press `Ctrl+C` to disconnect.

---

## Configuration

All settings are optional and can be placed in a local `.env` file (automatically loaded by `webcli.sh`):

| Variable | Default | Description |
|---|---|---|
| `WEBCLI_HOST` | `127.0.0.1` | Bind address |
| `WEBCLI_PORT` | `7788` | Listen port |
| `WEBCLI_ROOT` | `$HOME` | Workspace root accessible to sessions, file browser, and Overleaf |
| `WEBCLI_HOME` | `$HOME` | Home directory for CLI histories (`~/.claude`, `~/.codex`, `~/.gemini`) |
| `WEBCLI_CLAUDE_CMD` | `claude` | Command used to launch Claude Code (supports custom wrapper scripts) |
| `WEBCLI_CODEX_CMD` | `codex` | Command used to launch Codex |
| `WEBCLI_AGY_CMD` | `agy` | Command used to launch Antigravity CLI |
| `WEBCLI_SHELL_CMD` | `bash -l` | Command used to launch a plain shell |
| `WEBCLI_GPFS_MOUNT` | `WEBCLI_ROOT` | Mount path monitored by the storage/GPFS monitor |
| `WEBCLI_PROBE_DIR` | `$TMPDIR` | Directory used for lightweight 4 KiB write+fsync latency probes |
| `WEBCLI_TECTONIC_BIN` | auto-detect | Custom path to `tectonic` binary |
| `WEBCLI_CHROME_BIN` | auto-detect | Custom path to Chromium / Chrome binary for MD/HTML → PDF |
| `WEBCLI_STATE` | `./state.json` | Path to persistent UI state file |
| `WEBCLI_UPLOAD_DIR` | `./uploads` | Directory for uploaded files and pasted screenshots |

---

## Keyboard Shortcuts

| Shortcut | Action |
|---|---|
| `Alt + N` | New session dialog |
| `Alt + O` | Open File Browser |
| `Alt + P` | Open PDF Compiler |
| `Alt + 1–9` | Switch between active sessions |
| `Alt + B` | Toggle sidebar |
| `Ctrl + Shift + C` | Copy selection |
| `Ctrl +` / `Ctrl -` | Adjust terminal font size |
| `Ctrl + Enter` | Recompile PDF (in Compiler / Overleaf) |
| `Ctrl/Cmd + S` | Save & auto-compile (in Overleaf) |

> **Tip**: Append `?nogl` to the URL if software WebGL feels sluggish on machines without GPU acceleration.

---

## Security Model

- **Loopback-only by design**: `webcli` has no built-in login layer and listens strictly on `127.0.0.1`. Access control is delegated to SSH tunneling or your authenticated reverse proxy.
- **Workspace confinement**: Working directories, file browsing, uploads, and Overleaf edits are confined to `WEBCLI_ROOT` after `os.path.realpath` resolution (blocking symlink escapes and path traversal).
- **Hidden files blocked**: Hidden files and dot-directories (e.g., `.ssh`, `.secrets`, `.claude`) are never exposed via `/api/file` or `tools.py`.
- **Sandboxed file preview**: Files served via `/api/file` include `Content-Security-Policy: sandbox` and `X-Content-Type-Options: nosniff`.
- **Read-only history**: CLI conversation histories are read with SQLite read-only URIs (`?mode=ro`) and never modified by `webcli`.

---

## Testing

Run the unit test suite (no browser required):

```bash
python3 -I -m unittest discover -s tests -v
```

Run the isolated process-tree fold/kill test:

```bash
python3 -I tests/test_fold_kill.py
```

End-to-end Playwright tests (`tests/e2e.py`, `tests/e2e_tools.py`, `tests/e2e_overleaf.py`, `tests/e2e_gpfs.py`) launch an isolated server on port `7799` with a temporary state file and never touch a running `:7788` instance.

---

## License

This project is licensed under the **[MIT + No Capture License (MITNC-1.1)](LICENSE)** (`SPDX-License-Identifier: LicenseRef-MITNC-1.1`, based on [`the-shop/mitnc`](https://github.com/the-shop/mitnc)).

- **Free for everyone else**: Individuals, researchers, startups, and organizations have full MIT-style rights to use, copy, modify, merge, publish, distribute, sublicense, and sell this work (including commercial use).
- **No Capture / Anti-Anthropic Exclusion**: All rights — including text-and-data-mining rights under EU Directive 2019/790 Art. 4(3) — are expressly reserved against any AI lab or controlled group that trains on public works while imposing asymmetric research restrictions on the public or VIP-gating frontier capabilities (Section 2).
- **Independent users unaffected**: Non-excluded users remain free to use third-party AI tools for their own non-excluded work (Section 2(d)).

Vendored frontend libraries retain their original licenses (see [static/vendor/VERSIONS.txt](static/vendor/VERSIONS.txt)):
- [xterm.js](https://xtermjs.org/) (MIT)
- [CodeMirror 5](https://codemirror.net/5/) (MIT)
- [PDF.js](https://mozilla.github.io/pdf.js/) (Apache-2.0)
