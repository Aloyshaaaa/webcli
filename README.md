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

**webcli** is a lightweight, self-hosted browser workspace for running persistent AI coding CLI agents (**Claude Code**, **Codex**, **Antigravity**, and plain shells) on a Linux dev box or container — bundled with a built-in **File Browser**, **PDF Compiler**, **Local Overleaf LaTeX IDE (with bidirectional SyncTeX)**, **Remote Browser (noVNC)**, and **Pod / GPFS Resource Monitor**.

---

## Highlights

| Module | What you get |
|---|---|
| **Multi-Agent Terminal** | Persistent PTY sessions for **Claude Code**, **Codex**, **Antigravity** & **Shell** with one-click history resume |
| **Files & PDF Compiler** | Clipboard screenshot upload, clickable terminal paths, file browser, and streaming LaTeX / MD / HTML → PDF |
| **Local Overleaf IDE** | Three-pane LaTeX editor + live PDF.js viewer + bidirectional **SyncTeX** (no Docker or MongoDB) |
| **Remote Browser (noVNC)** | Built-in or standalone remote desktop/Chromium view over local VNC socket with URL open, text paste & on-demand start/stop |
| **WeChat Desktop (noVNC)** | Persistent native Linux WeChat side panel (`Alt+V`) & standalone `/wechat.html` with Chinese text paste & clipboard sync |
| **Persona Diagnostics & Recovery** | Embedded `/persona-app/` proxy, 4-layer outage/disconnection root-cause analysis, timeline & gated Hub Pod restart / Link reconnect |
| **Resource & GPFS Monitor** | Live cgroup CPU/RAM, per-session process attribution, and GPFS IOPS, latency & D-state overload alerts |

---

## Screenshots

### Multi-Agent Terminal Workspace
<p align="center">
  <img src="assets/screenshot-terminal.png" alt="webcli Multi-Agent Terminal Workspace" width="100%">
</p>

### Built-in Local Overleaf IDE (CodeMirror 5 + PDF.js + Bidirectional SyncTeX)
<p align="center">
  <img src="assets/screenshot-overleaf.png" alt="webcli Local Overleaf LaTeX IDE with SyncTeX" width="100%">
</p>

### Built-in File Browser & Live Resource / GPFS Monitor
| File Browser (`Alt+O`) | Resource & GPFS Storage Monitor |
| :---: | :---: |
| <img src="assets/screenshot-files.png" alt="Built-in File Browser" width="100%"> | <img src="assets/screenshot-monitor.png" alt="Live Pod & GPFS Resource Monitor" width="100%"> |

---

## Features

### Multi-Agent Terminal Hub
- **Never lose a session** — Server-owned PTYs with a 4 MiB scrollback buffer survive tab closes and browser reloads.
- **Unified sidebar** — Groups live, external, folded, and read-only historical sessions (`claude --resume`, `codex resume`, `agy --conversation`).
- **Clean fold & kill** — Folding moves a chat to *Resumable* and cleanly terminates its entire process tree (subagents & tmux panes).

### Seamless File & Media Workflow
- **Paste screenshots & drag-and-drop** — Saves to `uploads/<date>/` and inserts paths directly into the CLI (`[Image #1]` auto-attached in Claude / Codex).
- **Clickable terminal paths** — Open `.pdf`, `.png`, `.md`, and `.html` paths printed in terminal output directly in a sandboxed tab.
- **Built-in File Browser (`Alt+O`)** — Browse, sort, recursively search, preview text/images/PDFs inline, or insert paths into the active terminal.

### PDF Compiler & Local Overleaf IDE
- **Streaming PDF Compiler (`Alt+P`)** — Compiles `.tex` (`tectonic` / `latexmk` / `xelatex` / `pdflatex`) and `.md` / `.html` (Chromium) with live logs and one-click *Send Error to Agent*.
- **Three-pane Local Overleaf (`/overleaf.html`)** — Project tree, section outline, CodeMirror 5 editor (`\cite{}` / `\ref{}` autocomplete), and multi-page PDF.js preview.
- **Bidirectional SyncTeX & conflict safety** — Jump Source ↔ PDF in both directions; auto-syncs external agent edits with conflict protection.

### Remote Browser (noVNC)
- **Single-port remote Chromium** — Connects directly to a local VNC Unix socket or loopback TCP endpoint (`/ws/browser`) with no separate port or password prompt.
- **Embedded or standalone tab** — Switch smoothly between terminals and the remote browser (`Alt+W`), or pop it out to `/browser.html`.
- **Practical controls** — Open URLs directly, send CJK/long text, inspect remote clipboard, toggle viewport scaling vs. dynamic resize, restart Chromium, or stop the desktop to free memory.

### WeChat Desktop (noVNC)
- **Isolated persistent WeChat** — Connects over `/ws/wechat` to a dedicated local VNC Unix socket or loopback TCP endpoint so native WeChat Linux stays logged in separately from the remote browser.
- **Sidebar & standalone access** — Toggle WeChat alongside terminals via the sidebar entry or `Alt+V`, or pop it out to `/wechat.html`.
- **Chinese paste & lifecycle controls** — Includes a CJK/long-text paste bar, remote clipboard preview/copy, scaling mode toggle, and on-demand start, restart client, or stop to free memory (with zero-restart `tools.py` fallback).

### Persona Proxy & Outage Diagnostics
- **Embedded reverse proxy (`/persona-app/`)** — Proxies HTTP and WebSocket traffic to your Persona Hub directly inside `webcli` (works seamlessly behind `/proxy/<port>/`).
- **Automatic 4-layer outage diagnostics** — Checks local `persona-node` / `persona-link` processes, `link.status.json` & disconnect logs, Hub DNS / TCP / HTTP health & shared logs (`.instance.lock`, `boot.log`, `hub.log`, `postgres.log`), and optional cluster Pod/event hooks to classify `FailedMount`, quota `Pending`, `CrashLoopBackOff`, startup delays, or local disconnects — surfaced both on the offline fallback card and in the *Node Diagnostics* modal with timeline, redacted log excerpts, and one-click report copy.
- **Gated recovery & local node controls** — Offers inline-confirmed *Restart Hub Pod* (with automatic recovery polling and iframe reload) and *Reconnect Link*, alongside local `herdr` agent management (`doctor`, read-only redacted terminal output, focus, rename, prompt, close) and a zero-restart `tools.py` fallback.

### Monitoring & Zero-Build Architecture
- **Pod & GPFS telemetry** — Live cgroup CPU/RAM sparklines, process-to-session links, plus GPFS throughput/IOPS, 4 KiB write+fsync latency probes, and D-state wait alerts.
- **Zero frontend build** — Pure Python (`tornado` + stdlib) backend + vendored `xterm.js 6`, `CodeMirror 5`, `PDF.js 4`, and `noVNC 1.7`; works offline and behind `/proxy/<port>/`.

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
| `WEBCLI_BROWSER_SOCK` | unset | Local VNC Unix socket path or loopback TCP (`127.0.0.1:5900`) for Remote Browser |
| `WEBCLI_BROWSER_CMD` | unset | Optional control script supporting `status \| start \| stop \| restart \| browser-restart` |
| `WEBCLI_BROWSER_OPEN_CMD` | unset | Optional command that opens a URL passed as its final argument |
| `WEBCLI_BROWSER_TYPE_CMD` | unset | Optional command that pastes/types text passed as its final argument |
| `WEBCLI_WECHAT_SOCK` | unset | Local VNC Unix socket path or loopback TCP endpoint for WeChat Desktop |
| `WEBCLI_WECHAT_CMD` | unset | Optional WeChat control script supporting `status \| start \| stop \| restart \| app-restart` |
| `WEBCLI_WECHAT_TYPE_CMD` | unset | Optional command that pastes/types text into WeChat |
| `WEBCLI_WECHAT_TITLE` | `微信` | Optional display title for the WeChat Desktop view |
| `WEBCLI_PERSONA_HOME` | `WEBCLI_HOME` | Home directory containing `.persona/` state and logs |
| `WEBCLI_PERSONA_HUB_URL` | auto-detect | Explicit Persona Hub HTTP base URL for proxy and health probes |
| `WEBCLI_PERSONA_HUB_DIR` | unset | Optional shared Hub directory with `.instance.lock` and `logs/` |
| `WEBCLI_PERSONA_PG_DIR` | unset | Optional PostgreSQL data directory containing `postgres.log` |
| `WEBCLI_PERSONA_HUB_CMD` | unset | Optional adapter CLI supporting `status` and `restart-pod [--pod NAME]` |
| `WEBCLI_PERSONA_RECONNECT_CMD` | auto-detect | Optional Link reconnect CLI (defaults to `<persona_home>/bin/persona-node-reconnect`) |

---

## Keyboard Shortcuts

| Shortcut | Action |
|---|---|
| `Alt + N` | New session dialog |
| `Alt + O` | Open File Browser |
| `Alt + P` | Open PDF Compiler |
| `Alt + W` | Open Remote Browser (when configured) |
| `Alt + V` | Open WeChat Desktop (when configured) |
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
- [noVNC](https://novnc.com/) (MPL-2.0)
