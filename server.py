#!/usr/bin/env python3
"""webcli: a small web terminal for the claude / codex / agy CLIs on this dev box.

Each session is a CLI running in a PTY owned by this server, so closing or
reloading the browser tab does not kill it. Output is kept in a ring buffer
and replayed when a browser (re)attaches.

Listens on 127.0.0.1 only; open it through code-server's port proxy:
    https://<dev-box-web-url>/proxy/7788/
"""
import argparse
import asyncio
import fcntl
import glob
import ipaddress
import json
import mimetypes
import os
import pty
import re
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import termios
import time
import urllib.parse
import uuid

import tornado.httpclient
import tornado.httputil
import tornado.ioloop
import tornado.iostream
import tornado.routing
import tornado.web
import tornado.websocket

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # started with python3 -I
import browser_desktop  # noqa: E402
import history  # noqa: E402
import monitor  # noqa: E402
import persona_diag  # noqa: E402

ROOT = os.path.realpath(os.environ.get("WEBCLI_ROOT") or os.path.expanduser("~"))
HOME = os.path.realpath(os.environ.get("WEBCLI_HOME") or os.path.expanduser("~"))
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.environ.get("WEBCLI_STATE") or os.path.join(HERE, "state.json")  # tests use their own
BUFFER_LIMIT = 4 * 1024 * 1024  # bytes of scrollback replayed on attach
REPLAY_CHUNK = 64 * 1024  # chunk initial buffer replay so large buffers never stall clients
UPLOAD_DIR = os.environ.get("WEBCLI_UPLOAD_DIR") or os.path.join(HERE, "uploads")
UPLOAD_LIMIT = 100 * 1024 * 1024
PERSONA_HOME = os.environ.get("WEBCLI_PERSONA_HOME") or HOME
PERSONA_HUB_URL = os.environ.get("WEBCLI_PERSONA_HUB_URL", "").rstrip("/")
PERSONA_APP_PREFIX = "/persona-app"
PERSONA_SESSION = r"persona-[A-Za-z0-9_-]{1,64}"
PERSONA_WORKSPACE = r"w[A-Za-z0-9]+"
PERSONA_TERMINAL = r"[A-Za-z0-9_-]{1,80}"
PERSONA_PANE_URL = PERSONA_WORKSPACE + r"(?::|%3[aA])p[A-Za-z0-9]+"
PERSONA_RENAME = {
    "workspace": PERSONA_WORKSPACE,
    "tab": PERSONA_WORKSPACE + r":t[A-Za-z0-9]+",
    "agent": PERSONA_WORKSPACE + r":p[A-Za-z0-9]+",
}


def _cmd_env(env_key, default):
    raw = os.environ.get(env_key, "").strip()
    return shlex.split(raw) if raw else list(default)


# Override any CLI launcher via WEBCLI_CLAUDE_CMD / WEBCLI_CODEX_CMD / WEBCLI_AGY_CMD / WEBCLI_SHELL_CMD.
KINDS = {
    "claude": {"label": "Claude Code", "argv": _cmd_env("WEBCLI_CLAUDE_CMD", ["claude"]), "continue": ["-c"], "resume": ["--resume"]},
    "codex": {"label": "Codex", "argv": _cmd_env("WEBCLI_CODEX_CMD", ["codex"]), "continue": ["resume", "--last"], "resume": ["resume"]},
    "agy": {"label": "Antigravity", "argv": _cmd_env("WEBCLI_AGY_CMD", ["agy"]), "continue": ["-c"], "resume": ["--conversation"]},
    "shell": {"label": "Shell", "argv": _cmd_env("WEBCLI_SHELL_CMD", ["bash", "-l"]), "continue": [], "resume": None},
}

# Variables of the agent that started this server; children must not inherit them.
SCRUB_PREFIXES = ("CLAUDE", "ANTHROPIC_", "CODEX_", "ANTIGRAVITY_", "PERSONA_", "TMUX")


def child_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith(SCRUB_PREFIXES)}
    env.update(
        TERM="xterm-256color",
        COLORTERM="truecolor",
        LANG="C.UTF-8",
        LC_ALL="C.UTF-8",
        HOME=HOME,
        WEBCLI="1",
        WEBCLI_ROOT=ROOT,
        WEBCLI_HOME=HOME,
    )
    extra_bins = [p for p in (f"{HOME}/bin", f"{HOME}/.local/bin") if os.path.isdir(p)]
    base_path = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["PATH"] = ":".join(extra_bins + [base_path]) if extra_bins else base_path
    return env


def safe_cwd(path):
    """Resolve a requested working directory; it must exist under ROOT."""
    path = os.path.realpath(os.path.expanduser(path or ROOT))
    if path != ROOT and not path.startswith(ROOT + "/"):
        raise ValueError(f"cwd must be under {ROOT}")
    if not os.path.isdir(path):
        raise ValueError(f"not a directory: {path}")
    return path


class State:
    """Small persistent UI state: recent working directories."""

    def __init__(self):
        self.recent = []
        self.folded = {}  # kind -> [conversation ids the user folded away]
        try:
            with open(STATE_FILE) as f:
                d = json.load(f)
            self.recent = d.get("recent", [])[:12]
            self.folded = {k: list(v) for k, v in d.get("folded", {}).items() if k in KINDS}
        except (OSError, ValueError, AttributeError):
            pass

    def save(self):
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"recent": self.recent, "folded": self.folded}, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)

    def touch(self, cwd):
        self.recent = [cwd] + [c for c in self.recent if c != cwd][:11]
        self.save()

    def fold(self, kind, key, folded):
        ids = [i for i in self.folded.get(kind, []) if i != key]
        if folded:
            ids.insert(0, key)
        self.folded[kind] = ids[:2000]
        self.save()


def _proc_table():
    """Return {pid: (ppid, pgid, sid, starttime)} for live processes in /proc."""
    table = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open(f"/proc/{pid}/stat") as f:
                raw = f.read()
            fields = raw.rsplit(")", 1)[1].split()
            table[pid] = (int(fields[1]), int(fields[2]), int(fields[3]), int(fields[19]))
        except (OSError, IndexError, ValueError):
            continue
    return table


def _read_cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
    except OSError:
        return []


def _tmux_bin():
    found = shutil.which("tmux")
    if found:
        return found
    for p in (f"{HOME}/bin/tmux", f"{HOME}/opt/tmux/root/usr/bin/tmux", "/usr/local/bin/tmux", "/usr/bin/tmux"):
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return "tmux"


def _tmux_session_from_args(args):
    if not args or os.path.basename(args[0]) != "tmux":
        return None
    for i, a in enumerate(args[1:], 1):
        if a in ("-s", "-t") and i + 1 < len(args):
            name = args[i + 1].lstrip("=").split(":", 1)[0]
            if re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name):
                return name
    return None


def _tmux_pane_pids(session_name):
    try:
        proc = subprocess.run(
            [_tmux_bin(), "list-panes", "-t", f"={session_name}", "-F", "#{pane_pid}"],
            capture_output=True, text=True, timeout=3,
        )
        if proc.returncode != 0:
            return []
        return [int(line.strip()) for line in proc.stdout.splitlines() if line.strip().isdigit()]
    except (OSError, subprocess.SubprocessError):
        return []


def _tmux_session_for_pid(pid):
    try:
        proc = subprocess.run(
            [_tmux_bin(), "list-panes", "-a", "-F", "#{session_name}\t#{pane_pid}"],
            capture_output=True, text=True, timeout=3,
        )
        if proc.returncode != 0:
            return None
        for line in proc.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and parts[1].isdigit() and int(parts[1]) == pid:
                return parts[0]
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _claude_session_pids(conv_id, live_pids=None):
    if not conv_id:
        return []
    pids = []
    try:
        entries = list(os.scandir(history.CLAUDE_LIVE))
    except OSError:
        return []
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        stem = entry.name[:-5]
        if live_pids is not None and stem.isdigit() and int(stem) not in live_pids:
            continue
        try:
            with open(entry.path) as f:
                d = json.load(f)
            if d.get("sessionId") == conv_id and str(d.get("pid", "")).isdigit():
                pids.append(int(d["pid"]))
        except (OSError, ValueError, TypeError):
            continue
    return pids


def _is_tmux_server(pid):
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip() == "tmux: server"
    except OSError:
        return False


def _other_session_guards(skip_sid=None):
    """PIDs and PGIDs belonging to other live webcli sessions that must never be signalled."""
    pids = {1, os.getpid()}
    pgids = {1, os.getpgrp()}
    for sid, s in list(Hub.sessions.items()):
        if sid == skip_sid or not s.alive:
            continue
        pids.add(s.pid)
        try:
            pgids.add(os.getpgid(s.pid))
        except OSError:
            pass
    return pids, pgids


def _collect_kill_targets(root_pids, kind=None, conv_id=None, skip_sid=None):
    """Collect all descendant PIDs, PGIDs, and tmux sessions owned by root_pids."""
    table = _proc_table()
    guard_pids, guard_pgids = _other_session_guards(skip_sid)

    seeds = {p for p in root_pids if p in table and p not in guard_pids}
    tmux_sessions = set()

    if kind == "claude" and conv_id:
        for cpid in _claude_session_pids(conv_id, live_pids=table):
            if cpid in table and cpid not in guard_pids:
                seeds.add(cpid)
                ppid = table[cpid][0]
                if _is_tmux_server(ppid):
                    tname = _tmux_session_for_pid(cpid)
                    if tname:
                        tmux_sessions.add(tname)

    def expand(initial):
        children = {}
        for p, (ppid, _, _, _) in table.items():
            children.setdefault(ppid, []).append(p)
        visited = set()
        stack = list(initial)
        while stack:
            p = stack.pop()
            if p in visited or p in guard_pids or p not in table or _is_tmux_server(p):
                continue
            visited.add(p)
            for ch in children.get(p, ()):
                if ch not in visited:
                    stack.append(ch)
        return visited

    collected = expand(seeds)
    # Inspect tmux clients in the tree so we kill the tmux session and its pane subtrees too.
    for p in list(collected):
        tname = _tmux_session_from_args(_read_cmdline(p))
        if tname:
            tmux_sessions.add(tname)

    pane_seeds = set()
    for tname in tmux_sessions:
        for ppid in _tmux_pane_pids(tname):
            if ppid in table and ppid not in guard_pids:
                pane_seeds.add(ppid)
    if pane_seeds:
        collected |= expand(pane_seeds)

    # Also catch any detached siblings still sharing a collected pgid or sid.
    tree_pgids = {table[p][1] for p in collected if table[p][1] not in guard_pgids}
    tree_sids = {table[p][2] for p in collected if table[p][2] not in guard_pgids}
    extra = {
        p for p, (_, pg, sd, _) in table.items()
        if p not in collected and p not in guard_pids and not _is_tmux_server(p)
        and (pg in tree_pgids or sd in tree_sids)
    }
    if extra:
        collected |= expand(extra)

    targets = {p: table[p][3] for p in collected if p in table}
    pgids = {table[p][1] for p in targets if table[p][1] not in guard_pgids}
    return targets, pgids, tmux_sessions


def _kill_process_tree(root_pids, kind=None, conv_id=None, skip_sid=None, grace=2.0):
    """Terminate a conversation's entire process tree, spawned agents, and tmux session."""
    targets, pgids, tmux_sessions = _collect_kill_targets(
        root_pids, kind=kind, conv_id=conv_id, skip_sid=skip_sid,
    )
    for pg in pgids:
        for sig in (signal.SIGHUP, signal.SIGTERM):
            try:
                os.killpg(pg, sig)
            except (ProcessLookupError, PermissionError):
                pass
    for p in targets:
        try:
            os.kill(p, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    for tname in tmux_sessions:
        try:
            subprocess.run([_tmux_bin(), "kill-session", "-t", f"={tname}"], capture_output=True, timeout=3)
        except (OSError, subprocess.SubprocessError):
            pass

    if not targets:
        return

    def force_kill():
        table = _proc_table()
        still_alive = {p for p, start in targets.items() if p in table and table[p][3] == start}
        if not still_alive:
            return
        _, guard_pgids = _other_session_guards(skip_sid)
        live_pgids = {table[p][1] for p in still_alive if table[p][1] not in guard_pgids}
        for pg in live_pgids:
            try:
                os.killpg(pg, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        for p in still_alive:
            try:
                os.kill(p, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    try:
        tornado.ioloop.IOLoop.current().call_later(grace, force_kill)
    except RuntimeError:
        pass


class Session:
    def __init__(self, kind, cwd, mode, extra, name, resume=None):
        spec = KINDS[kind]
        argv = list(spec["argv"])
        self.conv_id = None
        if resume:
            argv += spec["resume"] + [resume]
            self.conv_id = resume
        elif mode == "continue":
            argv += spec["continue"]
        elif kind == "claude" and not any(a in ("--session-id", "-r", "--resume", "-c", "--continue") for a in extra):
            self.conv_id = str(uuid.uuid4())  # so the conversation is known before Claude writes anything
            argv += ["--session-id", self.conv_id]
        argv += extra
        self.id = uuid.uuid4().hex[:8]
        self.kind = kind
        self.cwd = cwd
        self.argv = argv
        self.name = name or spec["label"]
        self.custom_name = bool(name)
        self.remove_on_exit = False  # set when the user ends it from the UI
        self.title = ""
        self.created = time.time()
        self.last_output = self.created
        self.exit_code = None
        self.buffer = bytearray()
        self.clients = set()
        self.cols, self.rows = 120, 36

        pid, fd = pty.fork()
        if pid == 0:  # child
            try:
                os.chdir(cwd)
                os.execvpe(argv[0], argv, child_env())
            finally:
                os._exit(127)
        self.pid, self.fd = pid, fd
        os.set_blocking(fd, False)
        self.resize(self.cols, self.rows)
        tornado.ioloop.IOLoop.current().add_handler(fd, self._on_readable, tornado.ioloop.IOLoop.READ)

    @property
    def alive(self):
        return self.exit_code is None

    def info(self):
        return {
            "id": self.id, "kind": self.kind, "name": self.name, "title": self.title,
            "cwd": self.cwd, "cmd": shlex.join(self.argv), "created": self.created,
            "last_output": self.last_output, "alive": self.alive,
            "exit_code": self.exit_code, "clients": len(self.clients),
            "conv_id": Hub.attached.get(self.id, {}).get("id") or self.conv_id,
            "custom_name": self.custom_name,
        }

    def _on_readable(self, fd, events):
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self._finish()
            return
        self.last_output = time.time()
        self.buffer += data
        if len(self.buffer) > BUFFER_LIMIT:
            del self.buffer[: len(self.buffer) - BUFFER_LIMIT]
        for c in list(self.clients):
            c.send_output(data)

    def _finish(self):
        loop = tornado.ioloop.IOLoop.current()
        try:
            loop.remove_handler(self.fd)
        except (KeyError, ValueError):
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            _, status = os.waitpid(self.pid, 0)
            self.exit_code = os.waitstatus_to_exitcode(status)
        except ChildProcessError:
            self.exit_code = -1
        note = f"\r\n\x1b[2m[进程已退出，代码 {self.exit_code}]\x1b[0m\r\n".encode()
        self.buffer += note
        for c in list(self.clients):
            c.send_output(note)
            c.send_json({"t": "exit", "code": self.exit_code})
        if self.remove_on_exit:
            Hub.sessions.pop(self.id, None)
            for c in list(self.clients):
                c.close(4404, "session ended")
        Hub._scan = None
        Hub.broadcast_list()

    def write(self, data):
        if self.alive:
            try:
                os.write(self.fd, data)
            except OSError:
                pass

    def resize(self, cols, rows):
        self.cols, self.rows = max(2, int(cols)), max(2, int(rows))
        if self.alive:
            try:
                fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", self.rows, self.cols, 0, 0))
            except OSError:
                pass

    def kill(self):
        if self.alive:
            conv_id = Hub.attached.get(self.id, {}).get("id") or self.conv_id
            _kill_process_tree([self.pid], kind=self.kind, conv_id=conv_id, skip_sid=self.id)

    def _force_kill(self):
        if self.alive:
            try:
                os.killpg(os.getpgid(self.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


class Hub:
    sessions = {}
    watchers = set()  # websocket clients that want session list updates
    state = None
    attached = {}  # webcli session id -> {"kind", "id"} of the conversation it shows
    stats = None  # latest monitor sample
    _monitor = monitor.Monitor()
    _scan = None  # (time, result)
    _scanning = None  # Future while a scan runs

    @classmethod
    async def history(cls, max_age=3.0):
        if cls._scan and time.time() - cls._scan[0] < max_age:
            return cls._scan[1]
        if cls._scanning is None:
            roots = {s.pid: s.id for s in cls.sessions.values() if s.alive}
            cls._scanning = tornado.ioloop.IOLoop.current().run_in_executor(None, history.scan, roots)
        try:
            result = await cls._scanning
        finally:
            cls._scanning = None
        changed = result["attached"] != cls.attached
        cls.attached = result["attached"]
        cls._scan = (time.time(), result)
        if changed:
            cls.broadcast_list()
        return result

    @classmethod
    def listing(cls):
        return sorted((s.info() for s in cls.sessions.values()), key=lambda i: i["created"])

    @classmethod
    def broadcast_list(cls):
        msg = {"t": "sessions", "sessions": cls.listing()}
        for w in list(cls.watchers):
            w.send_json(msg)


class JsonHandler(tornado.web.RequestHandler):
    def check_xsrf_cookie(self):
        pass  # JSON-only API; cross-site form posts are rejected by the content-type check below

    def body(self):
        if not self.request.headers.get("Content-Type", "").startswith("application/json"):
            raise tornado.web.HTTPError(415)
        try:
            return json.loads(self.request.body or b"{}")
        except ValueError:
            raise tornado.web.HTTPError(400, "bad json")

    def reply(self, obj, status=200):
        self.set_status(status)
        self.set_header("Content-Type", "application/json; charset=utf-8")
        self.set_header("Cache-Control", "no-store")
        self.finish(json.dumps(obj, ensure_ascii=False))


class MetaHandler(JsonHandler):
    def get(self):
        self.reply({
            "kinds": {k: {"label": v["label"], "cmd": shlex.join(v["argv"])} for k, v in KINDS.items()},
            "root": ROOT,
            "home": HOME,
            "app_dir": HERE,
            "tools_path": os.path.join(HERE, "tools.py"),
            "recent": Hub.state.recent,
            "folded": Hub.state.folded,
            "host": os.uname().nodename,
            "persona": True,
            "persona_version": 2,
            "persona_diag": True,
            "persona_web": True,
            "persona_web_path": "persona-app/",
            "broadcast": True,
            "browser": browser_desktop.browser_meta(profile="browser"),
            "wechat": browser_desktop.browser_meta(profile="wechat"),
        })


class SessionsHandler(JsonHandler):
    def get(self):
        self.reply({"sessions": Hub.listing()})

    def post(self):
        b = self.body()
        kind = b.get("kind")
        if kind not in KINDS:
            return self.reply({"error": "unknown kind"}, 400)
        try:
            extra = shlex.split(b.get("args") or "")
            try:
                cwd = safe_cwd(b.get("cwd"))
            except ValueError:
                if not b.get("resume"):
                    raise
                cwd = ROOT  # old conversation from a directory that is gone or outside the workspace
        except ValueError as e:
            return self.reply({"error": str(e)}, 400)
        mode = "continue" if b.get("mode") == "continue" else "new"
        resume = b.get("resume") or None
        if resume and (KINDS[kind]["resume"] is None or not history.UUID_RE.fullmatch(resume)):
            return self.reply({"error": "bad resume id"}, 400)
        s = Session(kind, cwd, mode, extra, (b.get("name") or "").strip()[:60], resume)
        if resume and resume in Hub.state.folded.get(kind, []):
            Hub.state.fold(kind, resume, False)
            for w in list(Hub.watchers):
                w.send_json({"t": "folded", "folded": Hub.state.folded})
        Hub._scan = None  # the new session changes what is live
        Hub.sessions[s.id] = s
        Hub.state.touch(cwd)
        Hub.broadcast_list()
        self.reply(s.info(), 201)


class SessionHandler(JsonHandler):
    def get_session(self, sid):
        s = Hub.sessions.get(sid)
        if not s:
            raise tornado.web.HTTPError(404)
        return s

    def patch(self, sid):
        s = self.get_session(sid)
        name = (self.body().get("name") or "").strip()[:60]
        if name:
            s.name = name
            s.custom_name = True
        Hub.broadcast_list()
        self.reply(s.info())

    def delete(self, sid):
        """Kill a live session; remove an exited one from the list."""
        s = self.get_session(sid)
        if s.alive:
            s.remove_on_exit = True
            s.kill()
        else:
            Hub.sessions.pop(sid, None)
        Hub.broadcast_list()
        self.reply({"ok": True})


class FoldHandler(JsonHandler):
    """Fold a conversation away into 可恢复 (killing its process tree & spawned agents), or bring it back."""

    def _kill_folded(self, kind, key, session_id=None):
        killed = []
        matched = []
        for s in list(Hub.sessions.values()):
            if s.kind != kind:
                continue
            attached_id = Hub.attached.get(s.id, {}).get("id")
            if (
                (session_id and s.id == session_id)
                or key == f"s:{s.id}"
                or (key and (s.conv_id == key or attached_id == key))
            ):
                matched.append(s)
        for s in matched:
            if s.alive:
                s.remove_on_exit = True
                s.kill()
            else:
                Hub.sessions.pop(s.id, None)
            killed.append(s.id)

        # If this conversation is running outside webcli (e.g. another terminal / tmux), kill its tree too.
        if not matched and history.UUID_RE.fullmatch(key):
            roots = {s.pid: s.id for s in Hub.sessions.values() if s.alive}
            live = history.live_conversations(roots)
            owner = live.get((kind, key))
            if owner and owner.startswith("pid:") and owner[4:].isdigit():
                ext_pid = int(owner[4:])
                _kill_process_tree([ext_pid], kind=kind, conv_id=key)
                killed.append(owner)
        return killed

    def post(self):
        b = self.body()
        kind, key = b.get("kind"), str(b.get("id") or "")
        if kind not in KINDS or not re.fullmatch(r"[\w:-]{1,80}", key):
            return self.reply({"error": "bad fold request"}, 400)
        folded = bool(b.get("folded"))
        Hub.state.fold(kind, key, folded)
        killed = []
        if folded and b.get("kill", True):
            sid = b.get("session_id")
            sid = sid if isinstance(sid, str) and re.fullmatch(r"[0-9a-f]{8}", sid) else None
            killed = self._kill_folded(kind, key, sid)
            if killed:
                Hub._scan = None
                Hub.broadcast_list()
        msg = {"t": "folded", "folded": Hub.state.folded, "killed": killed}
        for w in list(Hub.watchers):
            w.send_json({"t": "folded", "folded": Hub.state.folded})
        self.reply(msg)


class HistoryHandler(JsonHandler):
    async def get(self):
        r = await Hub.history(0 if self.get_argument("fresh", "") else 3.0)
        self.reply({k: v for k, v in r.items() if k != "attached"})


class PersonaError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def persona_redactor(*, terminal=False):
    """Strip ANSI/control chars and redact known local credentials before displaying text."""
    config = os.path.join(PERSONA_HOME, ".persona")
    secrets = []
    for path, field in (
        (os.path.join(config, "link.json"), ("token",)),
        (os.path.join(config, "launch.key"), ()),
        (os.path.join(config, "claude-settings.json"), ("env", "ANTHROPIC_AUTH_TOKEN")),
        (os.path.join(PERSONA_HOME, ".claude", "settings.json"), ("env", "ANTHROPIC_AUTH_TOKEN")),
    ):
        try:
            with open(path, encoding="utf-8") as f:
                raw = f.read()
            value = json.loads(raw) if field else raw.strip()
            for key in field:
                value = value.get(key) if isinstance(value, dict) else None
            if isinstance(value, str) and value:
                secrets.extend((value, urllib.parse.quote(value, safe="")))
        except (OSError, ValueError):
            pass
    values = sorted(set(secrets), key=len, reverse=True)
    separator = r"(?:[ \t]*\n[ \t]*)?" if terminal else ""
    pattern = re.compile("|".join(separator.join(map(re.escape, s)) for s in values)) if values else None

    def redact(text):
        text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]", "", text)
        text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]", "", text)
        if pattern:
            text = pattern.sub("[已隐藏]", text)
        text = re.sub(r"(?s)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)", "[已隐藏]", text)
        text = re.sub(
            r"(?im)(\b[\w-]*(?:token|api[_-]?key|launch[_-]?key|secret|password)[\w-]*[\"']?[ \t]*[:=][ \t]*)"
            r"(?:[\"'][^\"'\n]*[\"']|[^\s,;]+)",
            r"\1[已隐藏]", text,
        )
        return re.sub(
            r"(?i)\b(bearer\s+|authorization[\"']?\s*:\s*basic\s+)\S+|(?:\b(?:sk-|ghp_|gho_|github_pat_|xox[bpars]-)[\w-]{10,})"
            r"|(?<=://)[^/\s]+:[^/\s]+(?=@)",
            lambda m: (m[1] or "") + "[已隐藏]", text,
        )

    return redact


def persona_fields(data, keys, kind=str, redact=None):
    if not isinstance(data, dict):
        return {}
    out = {}
    for k in keys.split():
        v = data.get(k)
        if type(v) is kind:
            out[k] = redact(v) if redact and kind is str else v
    return out


def persona_sockets():
    pattern = os.path.join(PERSONA_HOME, ".config/herdr/sessions/persona-*/herdr.sock")
    sockets = {}
    for path in sorted(glob.glob(pattern)):
        session = os.path.basename(os.path.dirname(path))
        try:
            if re.fullmatch(PERSONA_SESSION, session) and stat.S_ISSOCK(os.stat(path).st_mode):
                sockets[session] = path
        except OSError:
            pass
    return sockets


def persona_run(tool, *args, session=None, socket=None, text=False):
    bin_dir = os.path.join(PERSONA_HOME, ".persona", "bin")
    env = {
        "HOME": PERSONA_HOME,
        "XDG_CONFIG_HOME": os.path.join(PERSONA_HOME, ".config"),
        "PATH": f"{bin_dir}:{PERSONA_HOME}/bin:{os.defpath}",
        "LANG": "C.UTF-8",
    }
    argv = [os.path.join(bin_dir, tool)]
    if session:
        argv += ["--session", session]
        env["HERDR_SOCKET"] = socket
    try:
        proc = subprocess.run(argv + list(args), env=env, capture_output=True, timeout=4)
    except FileNotFoundError:
        raise PersonaError(f"未找到 {tool}", 503) from None
    except subprocess.TimeoutExpired:
        raise PersonaError(f"{tool} 请求超时，请刷新确认状态", 504) from None
    except OSError:
        raise PersonaError(f"无法运行 {tool}", 503) from None
    if text and proc.returncode == 0:
        out = proc.stdout
        return out.decode("utf-8", "replace") if isinstance(out, (bytes, bytearray)) else str(out)
    try:
        data = json.loads(proc.stdout or proc.stderr)
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        raise PersonaError(f"{tool} 返回了无法读取的结果") from None

    error = data.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        if code in ("server_not_running", "connection_failed"):
            raise PersonaError("herdr 会话暂不可用", 503)
        if code in ("agent_not_found", "tab_not_found", "workspace_not_found", "pane_not_found"):
            raise PersonaError("对象已离开 herdr，请刷新列表", 404)
        if code == "agent_blocked":
            raise PersonaError("Agent 正在等待确认，请在原终端处理", 409)
    if error or (proc.returncode and not (tool == "persona-node" and data.get("ok") is False)):
        raise PersonaError(f"{tool} 请求失败，请刷新确认状态")
    return data


def persona_overview():
    redact = persona_redactor()
    try:
        with open(os.path.join(PERSONA_HOME, ".persona", "link.status.json"), encoding="utf-8") as f:
            status = json.load(f)
        if not isinstance(status, dict):
            raise ValueError
        link = persona_fields(status, "state mode hub_name machine machine_name last_seen version", redact=redact)
        link.update(persona_fields(status.get("attention"), "needs_you", int))
    except (OSError, ValueError):
        link = {"error": "无法读取 Persona Link 状态"}

    sessions = []
    for name, socket in persona_sockets().items():
        try:
            snapshot = persona_snapshot(name, socket)
            workspaces = [
                {**persona_fields(w, "workspace_id label", redact=redact), **persona_fields(w, "number", int)}
                for w in snapshot["workspaces"]
            ]
            tabs = [
                {**persona_fields(t, "workspace_id tab_id label", redact=redact), **persona_fields(t, "number", int)}
                for t in snapshot["tabs"]
            ]
            agents = []
            for a in snapshot["agents"]:
                agent = persona_fields(a, "workspace_id tab_id pane_id terminal_id agent agent_status "
                                       "name terminal_title_stripped terminal_title cwd", redact=redact)
                agent.update(persona_fields(a, "focused", bool))
                agent.update(persona_fields(a.get("tokens"), "persona_todo persona_tab", redact=redact))
                agents.append(agent)
            sessions.append({"id": name, "workspaces": workspaces, "tabs": tabs, "agents": agents})
        except PersonaError as e:
            sessions.append({"id": name, "error": str(e)})
    return {"link": link, "sessions": sessions}


def persona_snapshot(session, socket):
    data = persona_run("herdr", "api", "snapshot", session=session, socket=socket)
    try:
        snapshot = data["result"]["snapshot"]
        for key in ("workspaces", "tabs", "agents"):
            if not isinstance(snapshot[key], list) or any(not isinstance(item, dict) for item in snapshot[key]):
                raise TypeError
        return snapshot
    except (KeyError, TypeError):
        raise PersonaError("herdr 快照格式无效") from None


def persona_doctor():
    redact = persona_redactor()
    data = persona_run("persona-node", "node", "doctor", "--json")
    if type(data.get("ok")) is not bool or not isinstance(data.get("checks"), list):
        raise PersonaError("Persona Node 体检结果格式无效")
    checks = [
        persona_fields(check, "name status", redact=redact)
        for check in data["checks"] if isinstance(check, dict)
    ]
    statuses = [c.get("status") for c in checks]
    return {
        "ok": data["ok"],
        "total": len(data["checks"]),
        "passed": statuses.count("ok"),
        "warnings": statuses.count("warn"),
        "failed": sum(1 for s in statuses if s not in ("ok", "warn")),
        "checks": checks,
    }


def persona_read(session, pane, terminal):
    socket = persona_sockets().get(session)
    if not socket:
        raise PersonaError("herdr 会话已离线，请刷新列表", 404)
    snapshot = persona_snapshot(session, socket)
    item = next((a for a in snapshot["agents"] if a.get("pane_id") == pane), None)
    if item is None:
        raise PersonaError("Agent 已离开 herdr，请刷新列表", 404)
    if item.get("terminal_id") != terminal:
        raise PersonaError("Agent 已变更，请刷新列表后重试", 409)
    raw = persona_run("herdr", "agent", "read", pane, "--source", "visible", "--format", "text",
                      session=session, socket=socket, text=True)
    return {"output": persona_redactor(terminal=True)(raw)[-64000:]}


def persona_action(session, action, body):
    kind, target, text = body.get("kind"), body.get("id"), body.get("text")
    pattern = PERSONA_RENAME.get(kind) if isinstance(kind, str) else None
    if action in ("focus", "prompt", "close") and kind != "agent":
        pattern = None
    if not pattern or not isinstance(target, str) or not re.fullmatch(pattern, target):
        raise PersonaError("无效的 herdr 对象", 400)
    if action == "close":
        if body.get("confirmed") is not True:
            raise PersonaError("请确认结束 Agent", 400)
    elif action != "focus":
        if not isinstance(text, str) or not text.strip():
            raise PersonaError("请输入内容", 400)
        if re.search(r"[\ud800-\udfff]", text):
            raise PersonaError("内容含有无效字符", 400)
        if action == "prompt":
            if len(text) > 4000 or re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", text):
                raise PersonaError("消息最多 4000 字，且不能包含终端控制字符", 400)
            if text.startswith("-"):
                text = " " + text  # herdr agent prompt parses leading dashes as options
        else:
            text = text.strip()
            if kind == "agent":
                if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", text):
                    raise PersonaError("Agent 名称须以小写字母开头，最多 32 字，只能含小写字母、数字、下划线和连字符", 400)
            elif len(text) > 80 or not text.isprintable():
                raise PersonaError("名称最多 80 字，且不能包含控制字符", 400)
    socket = persona_sockets().get(session)
    if not socket:
        raise PersonaError("herdr 会话已离线，请刷新列表", 404)
    snapshot = persona_snapshot(session, socket)
    collection = {"agent": "agents", "tab": "tabs", "workspace": "workspaces"}[kind]
    key = "pane_id" if kind == "agent" else kind + "_id"
    item = next((i for i in snapshot[collection] if i.get(key) == target), None)
    if item is None or (kind == "agent" and (
        not isinstance(body.get("terminal_id"), str) or
        item.get("terminal_id") != body["terminal_id"] or item.get("agent") != body.get("agent")
    )):
        raise PersonaError("对象已变更，请刷新列表", 404)
    if action == "prompt" and item.get("agent_status") not in ("idle", "done"):
        raise PersonaError("Agent 就绪后才能发送消息", 409)
    if action == "close":
        args = ["pane", "close", target]
    else:
        args = [kind, action, target]
        if action != "focus":
            args.append(text)
    data = persona_run("herdr", *args, session=session, socket=socket)
    if not isinstance(data.get("result"), dict):
        raise PersonaError("herdr 返回结果不完整，请刷新确认状态")
    return {"ok": True}


def persona_broadcast(targets, text):
    clean = re.sub(r"\s*\r?\n\s*", " ", text).strip()
    prompt_text = (" " + clean) if clean.startswith("-") else clean
    sockets = persona_sockets()
    snapshots = {}
    results = []
    sent = 0
    failed = 0
    for t in targets:
        if not isinstance(t, dict):
            failed += 1
            results.append({"ok": False, "source": "persona", "error": "无效目标"})
            continue
        sess = str(t.get("session") or "")
        pane = str(t.get("pane_id") or "")
        term_id = t.get("terminal_id")
        agent = t.get("agent")
        entry = {"source": "persona", "session": sess, "pane_id": pane, "agent": agent or ""}
        if not re.fullmatch(PERSONA_SESSION, sess) or not re.fullmatch(PERSONA_RENAME["agent"], pane):
            failed += 1
            results.append({**entry, "ok": False, "error": "无效的 herdr 目标"})
            continue
        sock_path = sockets.get(sess)
        if not sock_path:
            failed += 1
            results.append({**entry, "ok": False, "error": "herdr 会话已离线"})
            continue
        if sess not in snapshots:
            try:
                snapshots[sess] = persona_snapshot(sess, sock_path)
            except PersonaError as e:
                snapshots[sess] = str(e)
        snap = snapshots[sess]
        if isinstance(snap, str):
            failed += 1
            results.append({**entry, "ok": False, "error": snap})
            continue
        item = next((a for a in snap["agents"] if a.get("pane_id") == pane), None)
        if (
            item is None
            or not isinstance(term_id, str)
            or item.get("terminal_id") != term_id
            or item.get("agent") != agent
        ):
            failed += 1
            results.append({**entry, "ok": False, "error": "Agent 已变更或离开，请刷新列表"})
            continue
        status = item.get("agent_status") or "unknown"
        entry["status"] = status
        if status == "blocked":
            failed += 1
            results.append({**entry, "ok": False, "error": "Agent 正在等待确认，已跳过"})
            continue
        try:
            data = persona_run("herdr", "agent", "prompt", pane, prompt_text,
                               session=sess, socket=sock_path)
            if not isinstance(data.get("result"), dict):
                raise PersonaError("herdr 返回结果不完整，请刷新确认状态")
            sent += 1
            results.append({**entry, "ok": True})
        except PersonaError as e:
            failed += 1
            results.append({**entry, "ok": False, "error": str(e)})
    return {"sent": sent, "failed": failed, "results": results}


class BroadcastHandler(JsonHandler):
    lock = asyncio.Semaphore(2)

    def prepare(self):
        if not ipaddress.ip_address(self.request.remote_ip).is_loopback:
            raise tornado.web.HTTPError(403)

    async def post(self):
        body = self.body()
        if not isinstance(body, dict) or len(self.request.body) > 65536:
            return self.reply({"ok": False, "error": "无效的广播请求"}, 400)
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            return self.reply({"ok": False, "error": "请输入要广播的提醒内容"}, 400)
        if len(text) > 4000:
            return self.reply({"ok": False, "error": "广播内容最多 4000 字"}, 400)
        if re.search(r"[\ud800-\udfff]", text) or re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", text):
            return self.reply({"ok": False, "error": "广播内容包含无效或终端控制字符"}, 400)
        clean = re.sub(r"\s*\r?\n\s*", " ", text).strip()
        submit = body.get("submit", True) is not False
        webcli_ids = body.get("webcli_ids") or []
        persona_targets = body.get("persona_targets") or []
        if not isinstance(webcli_ids, list) or not isinstance(persona_targets, list):
            return self.reply({"ok": False, "error": "无效的目标列表"}, 400)
        if len(webcli_ids) > 64 or len(persona_targets) > 64:
            return self.reply({"ok": False, "error": "单次每类最多广播 64 个目标"}, 400)
        if not webcli_ids and not persona_targets:
            return self.reply({"ok": False, "error": "请至少选择一个 Agent"}, 400)

        sent = 0
        failed = 0
        results = []
        payload = f"\x1b[200~{clean}\x1b[201~".encode("utf-8")
        loop = tornado.ioloop.IOLoop.current()
        for sid in webcli_ids:
            sid_s = str(sid)
            s = Hub.sessions.get(sid_s)
            if s is None:
                failed += 1
                results.append({"ok": False, "source": "webcli", "id": sid_s, "error": "会话不存在"})
                continue
            if not s.alive:
                failed += 1
                results.append({"ok": False, "source": "webcli", "id": sid_s, "error": "会话已退出"})
                continue
            if (s.name or "").startswith("__webcli_tool_") or s.kind not in ("claude", "codex", "agy"):
                failed += 1
                results.append({"ok": False, "source": "webcli", "id": sid_s, "error": "仅支持向 Agent 会话广播"})
                continue
            try:
                s.write(payload)
                if submit:
                    loop.call_later(0.16, lambda sess=s: sess.alive and sess.write(b"\r"))
                sent += 1
                results.append({"ok": True, "source": "webcli", "id": sid_s, "kind": s.kind})
            except OSError:
                failed += 1
                results.append({"ok": False, "source": "webcli", "id": sid_s, "error": "写入终端失败"})

        if persona_targets:
            async with self.lock:
                p_res = await asyncio.to_thread(persona_broadcast, persona_targets, clean)
            sent += p_res["sent"]
            failed += p_res["failed"]
            results.extend(p_res["results"])

        self.reply({"ok": True, "sent": sent, "failed": failed, "results": results})


class PersonaDiagHandler(JsonHandler):
    slots = asyncio.Semaphore(2)

    def prepare(self):
        if not ipaddress.ip_address(self.request.remote_ip).is_loopback:
            raise tornado.web.HTTPError(403)

    async def get(self):
        try:
            async with self.slots:
                result = await asyncio.to_thread(
                    persona_diag.diagnose,
                    persona_home=PERSONA_HOME,
                    hub_url=PERSONA_HUB_URL or None,
                    root=ROOT,
                )
            self.reply(result)
        except persona_diag.PersonaDiagError as e:
            self.reply({"ok": False, "error": str(e)}, e.status)


class PersonaHubActionHandler(JsonHandler):
    lock = asyncio.Semaphore(1)

    def prepare(self):
        if not ipaddress.ip_address(self.request.remote_ip).is_loopback:
            raise tornado.web.HTTPError(403)

    async def post(self):
        body = self.body()
        if not isinstance(body, dict) or len(self.request.body) > 4096:
            return self.reply({"ok": False, "error": "无效的 Persona 恢复请求"}, 400)
        try:
            async with self.lock:
                result = await asyncio.to_thread(
                    persona_diag.hub_action,
                    body.get("action"),
                    pod_name=body.get("pod"),
                    confirmed=body.get("confirmed") is True,
                    persona_home=PERSONA_HOME,
                    root=ROOT,
                )
            self.reply(result)
        except persona_diag.PersonaDiagError as e:
            self.reply({"ok": False, "error": str(e)}, e.status)


class PersonaHandler(JsonHandler):
    # Keep slow Persona calls from competing with the history and monitor jobs.
    slots = asyncio.Semaphore(4)

    def prepare(self):
        if not ipaddress.ip_address(self.request.remote_ip).is_loopback:
            raise tornado.web.HTTPError(403)

    async def call(self, fn, *args):
        try:
            async with self.slots:
                result = await asyncio.to_thread(fn, *args)
            self.reply(result)
        except PersonaError as e:
            self.reply({"error": str(e)}, e.status)

    async def get(self, doctor=None, session=None, action=None, pane=None, terminal=None):
        if action:
            raise tornado.web.HTTPError(405)
        if pane:
            await self.call(persona_read, session, urllib.parse.unquote(pane), terminal)
            return
        await self.call(persona_doctor if doctor else persona_overview)

    async def post(self, doctor=None, session=None, action=None, pane=None, terminal=None):
        if not action:
            raise tornado.web.HTTPError(405)
        body = self.body()
        if not isinstance(body, dict) or len(self.request.body) > 32768:
            return self.reply({"error": "无效的 Persona 请求"}, 400)
        await self.call(persona_action, session, action, body)


HOP_BY_HOP_HEADERS = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade",
})
SAFE_PREFIX_RE = re.compile(r"^(/[A-Za-z0-9._~:@!$&'()*+,;=-]+)*$")
_PERSONA_HUB_CACHE = {"key": None, "url": None, "at": 0.0}


def _valid_prefix(raw):
    if not raw or not isinstance(raw, str):
        return ""
    p = raw.strip().rstrip("/")
    if not p:
        return ""
    if not p.startswith("/") or p.startswith("//") or ".." in p.split("/") or not SAFE_PREFIX_RE.fullmatch(p):
        return ""
    return p


def _persona_outer_prefix(request):
    """Determine the path prefix outside /persona-app (e.g. '' or '/proxy/7788')."""
    hdr = _valid_prefix(request.headers.get("X-Forwarded-Prefix", ""))
    if hdr:
        if hdr == PERSONA_APP_PREFIX:
            return ""
        if hdr.endswith(PERSONA_APP_PREFIX):
            return hdr[: -len(PERSONA_APP_PREFIX)]
        return hdr
    cookie = request.cookies.get("webcli_base")
    if cookie is not None:
        val = _valid_prefix(urllib.parse.unquote(cookie.value))
        if val and val != PERSONA_APP_PREFIX and not val.endswith(PERSONA_APP_PREFIX):
            return val
    ref = request.headers.get("Referer", "")
    if ref:
        try:
            ref_path = urllib.parse.urlsplit(ref).path
        except ValueError:
            ref_path = ""
        idx = ref_path.find(PERSONA_APP_PREFIX)
        if idx > 0:
            val = _valid_prefix(ref_path[:idx])
            if val:
                return val
        m = re.match(r"^(/proxy/\d+)(?:/|$)", ref_path)
        if m:
            return m.group(1)
    return ""


def _strip_webcli_cookie(raw_cookie):
    parts = [p.strip() for p in raw_cookie.split(";") if p.strip()]
    kept = [p for p in parts if not p.startswith("webcli_base=")]
    return "; ".join(kept)


def _rewrite_location(loc, prefix):
    if loc.startswith("/") and not loc.startswith("//"):
        if loc != prefix and not loc.startswith(prefix + "/"):
            return prefix + loc
    return loc


def _rewrite_set_cookie_path(header_val, prefix):
    def repl(m):
        path = m.group(2)
        if not path.startswith("/") or path == prefix or path.startswith(prefix + "/"):
            return m.group(0)
        return m.group(1) + prefix + path

    return re.sub(r"(?i)(;\s*Path=)(/[^;\r\n]*)", repl, header_val)


def _persona_hub_port():
    try:
        with open(os.path.join(ROOT, "persona-hub", "home", ".persona", "hub.json"), encoding="utf-8") as f:
            listen = str(json.load(f).get("listen") or "")
        m = re.search(r":(\d+)$", listen.strip())
        if m:
            return int(m.group(1))
    except (OSError, ValueError, TypeError):
        pass
    return 18660


def persona_hub_upstream():
    """Resolve the internal HTTP base URL for the user's Persona Hub (cached 60s)."""
    override = (PERSONA_HUB_URL or os.environ.get("WEBCLI_PERSONA_HUB_URL", "")).strip().rstrip("/")
    if override:
        return override
    now = time.monotonic()
    key = (PERSONA_HOME, ROOT)
    if _PERSONA_HUB_CACHE["key"] == key and now - _PERSONA_HUB_CACHE["at"] < 60.0 and _PERSONA_HUB_CACHE["url"]:
        return _PERSONA_HUB_CACHE["url"]
    url = None
    try:
        with open(os.path.join(PERSONA_HOME, ".persona", "link.status.json"), encoding="utf-8") as f:
            status = json.load(f)
    except (OSError, ValueError):
        status = {}
    port = _persona_hub_port()
    hub_name = str(status.get("hub_name") or "").strip()
    m = re.match(r"^([a-z0-9][a-z0-9-]*)-[a-z0-9]{5,10}-[a-z0-9]{4,6}$", hub_name)
    if m:
        try:
            with open("/var/run/secrets/kubernetes.io/serviceaccount/namespace", encoding="utf-8") as f:
                ns = f.read().strip()
        except OSError:
            ns = ""
        if ns:
            svc_host = f"{m.group(1)}.{ns}.svc.cluster.local"
            try:
                socket.getaddrinfo(svc_host, port, type=socket.SOCK_STREAM)
                url = f"http://{svc_host}:{port}"
            except OSError:
                pass
    if not url:
        addr = str(status.get("address") or "").strip()
        if addr:
            try:
                ip = ipaddress.ip_address(addr)
                host = f"[{ip}]" if ip.version == 6 else str(ip)
                url = f"http://{host}:{port}"
            except ValueError:
                if re.fullmatch(r"[A-Za-z0-9.-]{1,253}", addr):
                    url = f"http://{addr}:{port}"
    _PERSONA_HUB_CACHE.update(key=key, url=url, at=now)
    return url


def _persona_forward_headers(request, forwarded_prefix, *, for_ws=False):
    headers = tornado.httputil.HTTPHeaders()
    conn_tokens = {
        tok.strip().lower()
        for val in request.headers.get_list("Connection")
        for tok in val.split(",")
        if tok.strip()
    }
    skip = HOP_BY_HOP_HEADERS | conn_tokens | {"host", "content-length"}
    if for_ws:
        skip = skip | {
            "sec-websocket-key", "sec-websocket-version",
            "sec-websocket-extensions", "sec-websocket-protocol",
        }
    for name, val in request.headers.get_all():
        lname = name.lower()
        if lname in skip:
            continue
        if for_ws and lname not in ("authorization", "cookie", "accept-language", "user-agent", "origin") and not lname.startswith(("x-persona-", "x-jarvis-")):
            continue
        if lname == "cookie":
            cleaned = _strip_webcli_cookie(val)
            if cleaned:
                headers.add("Cookie", cleaned)
            continue
        headers.add(name, val)
    # Preserve the browser-visible Host so Persona Hub's same-origin CSRF check
    # (Origin vs Host) succeeds on POST/PUT/DELETE and QR browser login.
    if request.host:
        headers["Host"] = request.host
        headers["X-Forwarded-Host"] = request.host
    headers["X-Forwarded-Prefix"] = forwarded_prefix
    proto = request.headers.get("X-Forwarded-Proto") or request.protocol or "http"
    headers["X-Forwarded-Proto"] = proto
    return headers


class PersonaAppRedirectHandler(tornado.web.RequestHandler):
    def prepare(self):
        if not ipaddress.ip_address(self.request.remote_ip).is_loopback:
            raise tornado.web.HTTPError(403)

    def get(self):
        prefix = _persona_outer_prefix(self.request) + PERSONA_APP_PREFIX
        target = prefix + "/" + (f"?{self.request.query}" if self.request.query else "")
        self.redirect(target, permanent=False)


class PersonaWsMatcher(tornado.routing.Matcher):
    def match(self, request):
        if request.headers.get("Upgrade", "").lower() != "websocket":
            return None
        if request.path.startswith(PERSONA_APP_PREFIX + "/"):
            return {"path_kwargs": {"rest": request.path[len(PERSONA_APP_PREFIX):]}}
        return None


class PersonaHttpProxyHandler(tornado.web.RequestHandler):
    def check_xsrf_cookie(self):
        pass

    def compute_etag(self):
        return None

    def prepare(self):
        if not ipaddress.ip_address(self.request.remote_ip).is_loopback:
            raise tornado.web.HTTPError(403)
        self._client_closed = False

    def on_connection_close(self):
        self._client_closed = True

    @classmethod
    def http_client(cls):
        return tornado.httpclient.AsyncHTTPClient(max_clients=128)

    async def _proxy(self, rest="/"):
        upstream = await asyncio.to_thread(persona_hub_upstream)
        if not upstream:
            self.set_status(503)
            self.set_header("Content-Type", "application/json; charset=utf-8")
            self.finish(json.dumps({"error": "未找到 Persona Hub 地址"}, ensure_ascii=False))
            return

        rest = rest if rest.startswith("/") else "/" + rest
        forwarded_prefix = _persona_outer_prefix(self.request) + PERSONA_APP_PREFIX
        url = upstream + rest + (f"?{self.request.query}" if self.request.query else "")
        method = self.request.method.upper()
        headers = _persona_forward_headers(self.request, forwarded_prefix, for_ws=False)
        body = self.request.body if (self.request.body or method in ("POST", "PUT", "PATCH")) else None

        status_code = None
        status_reason = None
        raw_headers = []
        headers_flushed = False
        no_body = method == "HEAD"

        def flush_headers():
            nonlocal headers_flushed, no_body
            if headers_flushed or self._client_closed:
                return
            headers_flushed = True
            code = status_code or 502
            self.set_status(code, status_reason)
            if code in (204, 304):
                no_body = True
            self.clear_header("Content-Type")
            self.clear_header("Server")
            conn_tokens = set()
            for k, v in raw_headers:
                if k.lower() == "connection":
                    for tok in v.split(","):
                        if tok.strip():
                            conn_tokens.add(tok.strip().lower())
            skip = HOP_BY_HOP_HEADERS | conn_tokens
            for k, v in raw_headers:
                lk = k.lower()
                if lk in skip:
                    continue
                if lk == "location" and 300 <= code < 400:
                    v = _rewrite_location(v, forwarded_prefix)
                elif lk == "set-cookie":
                    v = _rewrite_set_cookie_path(v, forwarded_prefix)
                self.add_header(k, v)

        def on_header(line):
            nonlocal status_code, status_reason
            if self._client_closed:
                return
            if line in ("\r\n", "\n"):
                if status_code is not None and 100 <= status_code < 200:
                    status_code = None
                    status_reason = None
                    raw_headers.clear()
                    return
                flush_headers()
                return
            if status_code is None and line.startswith("HTTP/"):
                parts = line.strip().split(" ", 2)
                if len(parts) >= 2 and parts[1].isdigit():
                    status_code = int(parts[1])
                    status_reason = parts[2] if len(parts) > 2 else None
                return
            if ":" in line:
                k, v = line.split(":", 1)
                raw_headers.append((k.strip(), v.strip()))

        def on_chunk(chunk):
            if self._client_closed or no_body or not chunk:
                return
            if not headers_flushed:
                flush_headers()
            try:
                self.write(chunk)
                fut = self.flush()
                fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            except tornado.iostream.StreamClosedError:
                self._client_closed = True

        req = tornado.httpclient.HTTPRequest(
            url=url,
            method=method,
            headers=headers,
            body=body,
            allow_nonstandard_methods=True,
            follow_redirects=False,
            decompress_response=False,
            connect_timeout=10.0,
            request_timeout=300.0,
            header_callback=on_header,
            streaming_callback=on_chunk,
        )
        try:
            resp = await self.http_client().fetch(req, raise_error=False)
        except Exception as e:
            if not headers_flushed and not self._client_closed:
                self.set_status(502)
                self.set_header("Content-Type", "application/json; charset=utf-8")
                self.finish(json.dumps({"error": f"Persona Hub 代理失败: {e}"}, ensure_ascii=False))
            return

        if self._client_closed:
            return
        if not headers_flushed:
            if resp.code == 599:
                is_timeout = "timeout" in str(resp.error or "").lower()
                self.set_status(504 if is_timeout else 502)
                self.set_header("Content-Type", "application/json; charset=utf-8")
                self.finish(json.dumps({"error": "无法连接到 Persona Hub"}, ensure_ascii=False))
                return
            status_code = resp.code
            flush_headers()
        if not self._finished:
            try:
                self.finish()
            except tornado.iostream.StreamClosedError:
                pass

    get = head = post = put = patch = delete = options = _proxy


class PersonaWsProxyHandler(tornado.websocket.WebSocketHandler):
    async def prepare(self):
        if not ipaddress.ip_address(self.request.remote_ip).is_loopback:
            raise tornado.web.HTTPError(403)
        self._upstream = None
        self._selected_subprotocol = None
        self._pending = []
        self._opened = False
        self._upstream_closed = None

        upstream = await asyncio.to_thread(persona_hub_upstream)
        if not upstream:
            self.set_status(503)
            self.finish("未找到 Persona Hub 地址")
            return

        ws_base = re.sub(r"^http", "ws", upstream, count=1)
        rest = self.request.path[len(PERSONA_APP_PREFIX):] or "/"
        ws_url = ws_base + rest + (f"?{self.request.query}" if self.request.query else "")
        forwarded_prefix = _persona_outer_prefix(self.request) + PERSONA_APP_PREFIX
        headers = _persona_forward_headers(self.request, forwarded_prefix, for_ws=True)
        raw_proto = self.request.headers.get("Sec-WebSocket-Protocol", "")
        subprotocols = [s.strip() for s in raw_proto.split(",") if s.strip()] or None

        req = tornado.httpclient.HTTPRequest(
            url=ws_url,
            headers=headers,
            connect_timeout=10.0,
            request_timeout=30.0,
        )
        try:
            self._upstream = await tornado.websocket.websocket_connect(
                req,
                on_message_callback=self._on_upstream_message,
                subprotocols=subprotocols,
                max_message_size=16 * 1024 * 1024,
            )
            self._selected_subprotocol = getattr(self._upstream, "selected_subprotocol", None)
        except tornado.httpclient.HTTPClientError as e:
            code = e.code if 400 <= e.code < 600 else 502
            self.set_status(code)
            self.finish(e.response.body if e.response and e.response.body else "Persona Hub WebSocket 拒绝连接")
        except Exception:
            self.set_status(502)
            self.finish("无法连接 Persona Hub WebSocket")

    def select_subprotocol(self, subprotocols):
        if self._selected_subprotocol and self._selected_subprotocol in subprotocols:
            return self._selected_subprotocol
        return None

    def open(self, rest="/"):
        self._opened = True
        for msg in self._pending:
            try:
                self.write_message(msg, binary=isinstance(msg, bytes))
            except tornado.websocket.WebSocketClosedError:
                return
        self._pending.clear()
        if self._upstream_closed is not None:
            code, reason = self._upstream_closed
            self._close_client(code, reason)

    def _close_client(self, code=None, reason=None):
        valid_code = code if (isinstance(code, int) and (code == 1000 or 3000 <= code <= 4999)) else None
        try:
            self.close(valid_code, reason)
        except Exception:
            pass

    def _on_upstream_message(self, msg):
        if msg is None:
            code = getattr(self._upstream, "close_code", None)
            reason = getattr(self._upstream, "close_reason", None)
            self._upstream_closed = (code, reason)
            if self._opened:
                self._close_client(code, reason)
            return
        if not self._opened:
            self._pending.append(msg)
            return
        try:
            self.write_message(msg, binary=isinstance(msg, bytes))
        except tornado.websocket.WebSocketClosedError:
            self._close_upstream()

    def on_message(self, message):
        if not self._upstream:
            return
        try:
            self._upstream.write_message(message, binary=isinstance(message, bytes))
        except Exception:
            self._close_client(1011, "upstream write failed")

    def _close_upstream(self):
        up = self._upstream
        self._upstream = None
        if up is not None:
            try:
                up.close(self.close_code if self.close_code == 1000 or (isinstance(self.close_code, int) and 3000 <= self.close_code <= 4999) else None, self.close_reason)
            except Exception:
                pass

    def on_close(self):
        self._close_upstream()


class CompleteHandler(JsonHandler):
    """Directory completion for the cwd field."""

    def get(self):
        q = self.get_argument("q", ROOT)
        base, prefix = (q, "") if q.endswith("/") else os.path.split(q)
        out = []
        try:
            base = safe_cwd(base)
            with os.scandir(base) as it:
                for e in it:
                    if e.name.startswith(prefix) and not e.name.startswith(".") and e.is_dir():
                        out.append(os.path.join(base, e.name))
        except (ValueError, OSError):
            pass
        self.reply({"dirs": sorted(out)[:30]})


class UploadHandler(JsonHandler):
    """Save a file sent by the browser (paste / drop / attach button) and return its path.

    The browser then pastes the path into the CLI: claude and codex turn image paths
    into attachments, and any agent can read other files (PDF etc.) from the path.
    The required X-Filename header makes cross-site requests need a CORS preflight,
    which this server never grants.
    """

    def post(self):
        name = urllib.parse.unquote(self.request.headers.get("X-Filename", ""))
        data = self.request.body
        if not name or not data:
            return self.reply({"error": "empty upload"}, 400)
        base = re.sub(r"[^\w.\-]+", "_", os.path.basename(name)).lstrip(".")[-80:] or "file"
        day = os.path.join(UPLOAD_DIR, time.strftime("%Y%m%d"))
        os.makedirs(day, exist_ok=True)
        path = os.path.join(day, f"{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:4]}-{base}")
        with open(path, "wb") as f:
            f.write(data)
        self.reply({"path": path, "size": len(data)}, 201)


class FileHandler(tornado.web.RequestHandler):
    """Open a file under ROOT in the browser (PDF, images, text...), for clickable paths."""

    def get(self):
        raw = self.get_argument("path", "")
        path = os.path.realpath(raw)
        if not (path == ROOT or path.startswith(ROOT + "/")):
            raise tornado.web.HTTPError(403)
        # Hidden directories hold credentials and agent state (.secrets, .ssh, .claude ...).
        if any(part.startswith(".") for part in path[len(ROOT):].split("/") if part):
            raise tornado.web.HTTPError(403)
        if not os.path.isfile(path):
            raise tornado.web.HTTPError(404)
        mime, _ = mimetypes.guess_type(path)
        if not mime:
            mime = "text/plain"
        if mime.startswith("text/") or mime in ("application/json", "application/x-sh", "application/xml"):
            mime = "text/plain; charset=utf-8"  # show source as text, never render it as a page
        self.set_header("Content-Type", mime)
        self.set_header("X-Content-Type-Options", "nosniff")
        self.set_header("Content-Security-Policy", "sandbox")
        disp = "inline" if mime.split(";")[0] in INLINE_TYPES or mime.startswith(("image/", "text/")) else "attachment"
        self.set_header("Content-Disposition", f"{disp}; filename*=UTF-8''{urllib.parse.quote(os.path.basename(path))}")
        with open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                self.write(chunk)
        self.finish()


INLINE_TYPES = {"application/pdf", "video/mp4", "audio/mpeg", "audio/wav"}


class SocketBase(tornado.websocket.WebSocketHandler):
    # Tornado's default check_origin requires Origin host == Host, which holds
    # behind code-server's proxy and blocks other sites from driving the PTYs.

    def send_json(self, obj):
        try:
            self.write_message(json.dumps(obj, ensure_ascii=False))
        except tornado.websocket.WebSocketClosedError:
            pass


class EventsSocket(SocketBase):
    def open(self):
        Hub.watchers.add(self)
        self.send_json({"t": "sessions", "sessions": Hub.listing()})
        if Hub.stats:
            self.send_json(Hub.stats)

    def on_close(self):
        Hub.watchers.discard(self)


class TermSocket(SocketBase):
    session = None
    sized = False

    def open(self, sid):
        self.session = Hub.sessions.get(sid)
        if not self.session:
            self.close(4404, "no such session")
            return
        self.session.clients.add(self)
        self.send_json({"t": "hello", "session": self.session.info()})
        if self.session.buffer:
            buf = bytes(self.session.buffer)
            for off in range(0, len(buf), REPLAY_CHUNK):
                self.send_output(buf[off : off + REPLAY_CHUNK])
            self.send_json({"t": "replay_done"})
        Hub.broadcast_list()

    def send_output(self, data):
        try:
            self.write_message(data, binary=True)
        except tornado.websocket.WebSocketClosedError:
            pass

    def on_message(self, message):
        s = self.session
        if s is None:
            return
        if isinstance(message, bytes):
            s.write(message)
            return
        try:
            m = json.loads(message)
        except ValueError:
            return
        if m.get("t") == "i":
            s.write(m.get("d", "").encode())
        elif m.get("t") == "r":
            cols, rows = m.get("c", 120), m.get("r", 36)
            if not self.sized:
                # First size from a (re)attached browser: the replayed bytes were drawn at
                # another size, so bounce the size to make the CLI repaint (SIGWINCH).
                self.sized = True
                s.resize(cols, max(2, int(rows) - 1))
                tornado.ioloop.IOLoop.current().call_later(0.08, s.resize, cols, rows)
            else:
                s.resize(cols, rows)
        elif m.get("t") == "title":
            # Keep the latest terminal title without broadcasting the whole session list
            # on every CLI spinner tick (10+ Hz in codex / claude).
            s.title = str(m.get("v", ""))[:120]

    def on_close(self):
        if self.session:
            self.session.clients.discard(self)
            Hub.broadcast_list()


class StaticHandler(tornado.web.StaticFileHandler):
    def set_extra_headers(self, path):
        self.set_header("Cache-Control", "no-cache")

    def compute_etag(self):
        # Stat-based ETag instead of Tornado's process-lifetime hash cache, so edits to
        # static assets take effect on reload without restarting live CLI sessions.
        try:
            st = os.stat(self.absolute_path)
            return f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
        except OSError:
            return None


class BrowserStatusHandler(JsonHandler):
    def initialize(self, profile="browser"):
        self.profile = profile

    def prepare(self):
        if not ipaddress.ip_address(self.request.remote_ip).is_loopback:
            raise tornado.web.HTTPError(403)

    async def get(self):
        try:
            result = await asyncio.to_thread(browser_desktop.browser_status, profile=self.profile)
            self.reply(result)
        except browser_desktop.BrowserError as e:
            self.reply({"ok": False, "error": str(e)}, e.status)


class BrowserActionHandler(JsonHandler):
    locks = {"browser": asyncio.Semaphore(1), "wechat": asyncio.Semaphore(1)}

    def initialize(self, profile="browser"):
        self.profile = profile

    def prepare(self):
        if not ipaddress.ip_address(self.request.remote_ip).is_loopback:
            raise tornado.web.HTTPError(403)

    async def post(self):
        b = self.body()
        if not isinstance(b, dict):
            return self.reply({"ok": False, "error": "无效的远程桌面请求"}, 400)
        action = b.get("action")
        profile = self.profile
        if action in browser_desktop.CONTROL_OPS:
            fn = lambda: browser_desktop.browser_control(action, profile=profile)
        elif action == "open_url" and profile == "browser":
            fn = lambda: browser_desktop.browser_open_url(b.get("url", ""))
        elif action == "type":
            fn = lambda: browser_desktop.browser_type(b.get("text", ""), profile=profile)
        else:
            return self.reply({"ok": False, "error": f"不支持的操作：{action}"}, 400)
        try:
            lock = self.locks.setdefault(profile, asyncio.Semaphore(1))
            async with lock:
                result = await asyncio.to_thread(fn)
            self.reply(result)
        except browser_desktop.BrowserError as e:
            self.reply({"ok": False, "error": str(e)}, e.status)


class BrowserWsHandler(SocketBase):
    """Direct loopback/Unix RFB WebSocket bridge for noVNC."""

    def initialize(self, profile="browser"):
        self.profile = profile

    def get_compression_options(self):
        return None  # VNC encodings are already compressed

    async def prepare(self):
        if not ipaddress.ip_address(self.request.remote_ip).is_loopback:
            raise tornado.web.HTTPError(403)
        self._reader = None
        self._writer = None
        self._pump_task = None
        self._closed = False
        try:
            cfg = browser_desktop.load_config(profile=self.profile)
            endpoint = browser_desktop.parse_rfb_endpoint(cfg["sock"])
            if endpoint[0] == "unix":
                self._reader, self._writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(endpoint[1]), timeout=5.0,
                )
            else:
                _, host, port = endpoint
                self._reader, self._writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port), timeout=5.0,
                )
                sock = self._writer.get_extra_info("socket")
                if sock is not None:
                    try:
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        pass
        except browser_desktop.BrowserError as e:
            self.set_status(e.status)
            self.finish(str(e))
        except (OSError, asyncio.TimeoutError) as e:
            self.set_status(503)
            self.finish(f"无法连接远程桌面 RFB 端点：{e}")

    def open(self):
        if self._reader is None or self._writer is None:
            self.close(1011, "RFB unavailable")
            return
        self._pump_task = asyncio.create_task(self._pump_from_rfb())

    async def _pump_from_rfb(self):
        try:
            while not self._closed:
                data = await self._reader.read(65536)
                if not data:
                    break
                await self.write_message(data, binary=True)
        except (OSError, tornado.websocket.WebSocketClosedError, asyncio.CancelledError):
            pass
        finally:
            self._close_rfb()
            if not self._closed:
                self._closed = True
                try:
                    self.close(1000, "RFB closed")
                except Exception:
                    pass

    async def on_message(self, message):
        if self._writer is None or self._closed:
            return
        if not isinstance(message, (bytes, bytearray)):
            return
        try:
            self._writer.write(message)
            await self._writer.drain()
        except OSError:
            self._close_rfb()
            try:
                self.close(1011, "RFB write failed")
            except Exception:
                pass

    def _close_rfb(self):
        writer = self._writer
        self._writer = None
        self._reader = None
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass

    def on_close(self):
        self._closed = True
        if self._pump_task is not None:
            self._pump_task.cancel()
            self._pump_task = None
        self._close_rfb()


def make_app():
    static = os.path.join(HERE, "static")
    return tornado.web.Application([
        (r"/api/meta", MetaHandler),
        (r"/api/sessions", SessionsHandler),
        (r"/api/sessions/([0-9a-f]{8})", SessionHandler),
        (r"/api/complete", CompleteHandler),
        (r"/api/upload", UploadHandler),
        (r"/api/history", HistoryHandler),
        (r"/api/broadcast", BroadcastHandler),
        (r"/api/persona/diagnose", PersonaDiagHandler),
        (r"/api/persona/hub-action", PersonaHubActionHandler),
        (r"/api/persona(?:/(?P<doctor>doctor)|/(?P<session>" + PERSONA_SESSION +
         r")/(?:(?P<action>rename|focus|prompt|close)|(?P<pane>" + PERSONA_PANE_URL +
         r")/(?P<terminal>" + PERSONA_TERMINAL + r")))?", PersonaHandler),
        (r"/persona-app", PersonaAppRedirectHandler),
        tornado.routing.Rule(PersonaWsMatcher(), PersonaWsProxyHandler),
        (r"/persona-app(?P<rest>/.*)", PersonaHttpProxyHandler),
        (r"/api/browser/status", BrowserStatusHandler, {"profile": "browser"}),
        (r"/api/browser/action", BrowserActionHandler, {"profile": "browser"}),
        (r"/api/wechat/status", BrowserStatusHandler, {"profile": "wechat"}),
        (r"/api/wechat/action", BrowserActionHandler, {"profile": "wechat"}),
        (r"/api/fold", FoldHandler),
        (r"/api/file", FileHandler),
        (r"/ws/events", EventsSocket),
        (r"/ws/term/([0-9a-f]{8})", TermSocket),
        (r"/ws/browser", BrowserWsHandler, {"profile": "browser"}),
        (r"/ws/wechat", BrowserWsHandler, {"profile": "wechat"}),
        (r"/(.*)", StaticHandler, {"path": static, "default_filename": "index.html"}),
    ], websocket_ping_interval=25, compress_response=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=os.environ.get("WEBCLI_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("WEBCLI_PORT", "7788")))
    a = ap.parse_args()
    Hub.state = State()
    make_app().listen(a.port, a.host, max_body_size=UPLOAD_LIMIT)
    print(f"webcli listening on http://{a.host}:{a.port}/", flush=True)

    def shutdown(*_):
        for s in Hub.sessions.values():
            s.kill()
        tornado.ioloop.IOLoop.current().call_later(0.5, tornado.ioloop.IOLoop.current().stop)

    async def rescan():
        if Hub.watchers:
            await Hub.history(0)

    tornado.ioloop.PeriodicCallback(rescan, 10000).start()

    sampling = False

    async def sample():
        nonlocal sampling
        if not Hub.watchers or sampling:
            return
        sampling = True
        try:
            roots = {s.pid: (s.id, s.name) for s in Hub.sessions.values() if s.alive}
            Hub.stats = await tornado.ioloop.IOLoop.current().run_in_executor(None, Hub._monitor.sample, roots)
        finally:
            sampling = False
        for w in list(Hub.watchers):
            w.send_json(Hub.stats)

    tornado.ioloop.PeriodicCallback(sample, 3000).start()
    signal.signal(signal.SIGTERM, lambda *_: tornado.ioloop.IOLoop.current().add_callback_from_signal(shutdown))
    tornado.ioloop.IOLoop.current().start()


if __name__ == "__main__":
    main()
