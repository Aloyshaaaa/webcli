"""Read-only view of each CLI's saved conversations, plus which ones are running now.

Sources (never written to):
  claude  ~/.claude/projects/*/<session-id>.jsonl   live: ~/.claude/sessions/<pid>.json
  codex   ~/.codex/state_5.sqlite (threads)        live: process holds its rollout-*.jsonl open
  agy     ~/.gemini/antigravity-cli/conversation_summaries.db
                                                   live: process holds conversations/<id>.db open
Only interactive conversations are listed (no `claude -p`, `codex exec`, Persona or subagent runs).
"""
import datetime
import glob
import json
import os
import re
import sqlite3

HOME = os.path.realpath(os.environ.get("WEBCLI_HOME") or os.path.expanduser("~"))
CLAUDE_PROJECTS = f"{HOME}/.claude/projects"
CLAUDE_LIVE = f"{HOME}/.claude/sessions"
CODEX_DB = f"{HOME}/.codex/state_5.sqlite"
AGY_DB = f"{HOME}/.gemini/antigravity-cli/conversation_summaries.db"

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ROLLOUT_RE = re.compile(r"/rollout-[^/]*?(" + UUID_RE.pattern + r")\.jsonl$")
AGY_CONV_RE = re.compile(r"/antigravity-cli/conversations/(" + UUID_RE.pattern + r")\.db$")
LIMIT = 300  # per CLI, newest first

_claude_cache = {}  # path -> (mtime, size, meta)


def _clean(text, n=90):
    text = re.sub(r"<[^<>]{1,300}>", " ", text or "")  # <pasted_content ...>, <system-reminder> ...
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _prompt_text(msg):
    """Readable text of a user message, or None for tool results and harness notes."""
    content = msg.get("content")
    if isinstance(content, list):
        content = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str) or not content.strip():
        return None
    s = content.strip()
    m = re.search(r"<command-name>(.*?)</command-name>", s, re.S)
    if m:
        args = re.search(r"<command-args>(.*?)</command-args>", s, re.S)
        args = args.group(1).strip() if args else ""
        # bare commands such as /model or /clear say nothing about the conversation
        return f"{m.group(1).strip()} {args}" if args else None
    if s.startswith(("<local-command", "<bash-", "<system-reminder", "[Request interrupted", "<task-notification")):
        return None
    return s


def _claude_meta(path):
    st = os.stat(path)
    hit = _claude_cache.get(path)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    meta = {"cwd": None, "first": None, "title": None, "cli": False}
    with open(path, "rb") as f:
        head = f.read(256 * 1024)
        f.seek(max(0, st.st_size - 512 * 1024))
        tail = f.read() if st.st_size > len(head) else b""
    for line in head.split(b"\n"):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") != "user":
            continue
        meta["cwd"] = meta["cwd"] or d.get("cwd")
        meta["cli"] = meta["cli"] or d.get("entrypoint") == "cli"
        if not d.get("isMeta") and not d.get("isSidechain"):
            text = _prompt_text(d.get("message") or {})
            if text:
                meta["first"] = text
                break
    for line in (head + b"\n" + tail).split(b"\n"):
        if b'"custom-title"' in line or b'"ai-title"' in line or b'"agent-name"' in line:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            t = d.get("customTitle") or d.get("aiTitle") or d.get("agentName")
            if t and (d.get("type") != "ai-title" or not (meta["title"] and meta.get("custom"))):
                meta["title"] = t
                meta["custom"] = d.get("type") != "ai-title"
    _claude_cache[path] = (st.st_mtime, st.st_size, meta)
    return meta


def claude_history():
    out = []
    for path in glob.glob(f"{CLAUDE_PROJECTS}/*/*.jsonl"):
        sid = os.path.basename(path)[:-6]
        if not UUID_RE.fullmatch(sid):
            continue
        try:
            meta = _claude_meta(path)
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if not meta["cli"] or not meta["first"]:
            continue  # headless runs, or opened without a single prompt
        out.append({"id": sid, "title": _clean(meta["title"] or meta["first"]), "cwd": meta["cwd"], "updated": mtime})
    return out


def _ro(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)


def codex_history():
    db = _ro(CODEX_DB)
    try:
        rows = db.execute(
            "select id, cwd, coalesce(nullif(name,''), nullif(title,''), first_user_message, preview), "
            "coalesce(nullif(updated_at_ms,0), updated_at*1000) from threads "
            "where archived = 0 and source = 'cli' order by 4 desc limit ?", (LIMIT,)).fetchall()
    finally:
        db.close()
    return [{"id": i, "title": _clean(t) or "(无标题)", "cwd": c, "updated": u / 1000} for i, c, t, u in rows if t]


def _agy_time(s):
    m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(\.\d+)?(.*)", s or "")
    if not m:
        return 0
    frac = (m.group(2) or ".0")[:7]
    tz = m.group(3).strip() or "+00:00"
    return datetime.datetime.fromisoformat(m.group(1) + frac + tz).timestamp()


def agy_history():
    db = _ro(AGY_DB)
    try:
        rows = db.execute(
            "select conversation_id, coalesce(nullif(title,''), preview), workspace_uris, last_modified_time "
            "from conversation_summaries where nesting_depth = 0 "
            "and coalesce(parent_conversation_id,'') = '' order by last_modified_time desc limit ?", (LIMIT,)).fetchall()
    finally:
        db.close()
    out = []
    for cid, title, uris, mod in rows:
        try:
            cwd = json.loads(uris or "[]")[0].removeprefix("file://")
        except (ValueError, IndexError, AttributeError):
            cwd = None
        if title:
            out.append({"id": cid, "title": _clean(title), "cwd": cwd, "updated": _agy_time(mod)})
    return out


def _proc_tree():
    parent = {}
    for p in os.listdir("/proc"):
        if not p.isdigit():
            continue
        try:
            with open(f"/proc/{p}/stat") as f:
                stat = f.read()
            parent[int(p)] = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
    return parent


def _owner(pid, parent, roots):
    """The webcli session id whose PTY process is an ancestor of pid (or None)."""
    seen = 0
    while pid and seen < 64:
        if pid in roots:
            return roots[pid]
        pid = parent.get(pid)
        seen += 1
    return None


def live_conversations(roots):
    """{(kind, conv_id): owner} for running CLIs; owner is a webcli session id or "pid:<n>"."""
    parent = _proc_tree()
    found = {}
    try:
        entries = list(os.scandir(CLAUDE_LIVE))
    except OSError:
        entries = []
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        stem = entry.name[:-5]
        # Filename is <pid>.json; skip dead PIDs before opening files on GPFS.
        if stem.isdigit() and int(stem) not in parent:
            continue
        try:
            with open(entry.path) as f:
                d = json.load(f)
            pid = int(d["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if pid in parent and d.get("kind", "interactive") == "interactive" and d.get("sessionId"):
            found[("claude", d["sessionId"])] = _owner(pid, parent, roots) or f"pid:{pid}"
    for pid in parent:
        try:
            exe = os.path.basename(os.readlink(f"/proc/{pid}/exe"))
        except OSError:
            continue
        if exe not in ("codex", "agy"):
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = f.read().split(b"\0")
        except OSError:
            continue
        # headless runs (agy -p, codex exec / app-server) are not conversations you can join
        if {b"-p", b"--print", b"--prompt", b"exec", b"app-server"} & set(args[1:]):
            continue
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            m = ROLLOUT_RE.search(target) if exe == "codex" else AGY_CONV_RE.search(target)
            if m:
                key = (exe, m.group(1))
                owner = _owner(pid, parent, roots)
                if owner or key not in found:
                    found[key] = owner or f"pid:{pid}"
    return found


def scan(roots):
    """roots: {pty_pid: webcli_session_id}. Returns lists per CLI, newest first."""
    result = {}
    for kind, fn in (("claude", claude_history), ("codex", codex_history), ("agy", agy_history)):
        try:
            items = fn()
        except (OSError, sqlite3.Error) as e:
            items = []
            result[kind + "_error"] = str(e)
        items.sort(key=lambda x: x["updated"], reverse=True)
        result[kind] = items[:LIMIT]
    live = live_conversations(roots)
    for kind in ("claude", "codex", "agy"):
        for item in result[kind]:
            item["live"] = live.get((kind, item["id"]))
    # conversations each webcli session is showing right now
    result["attached"] = {owner: {"kind": k, "id": cid} for (k, cid), owner in live.items() if not owner.startswith("pid:")}
    return result
