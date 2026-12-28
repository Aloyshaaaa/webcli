"""Isolated Persona fixture for Playwright E2E tests (never touches real ~/.persona or herdr)."""
import json
import os
from pathlib import Path
import socket
import sys

SESSION = "persona-e2e"
PANE_1 = "w1A:p1"
TERM_1 = "term_12345"
PANE_2 = "w1A:p2"
TERM_2 = "term_67890"
LINK_TOKEN = "fixture-link-6789"
LAUNCH_KEY = "fixture-launch-1234"
CLAUDE_TOKEN = "fixture-claude-5678"
OUTPUT = "只读终端样例 <b>文本</b>"


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def make_persona(home):
    home = Path(home)
    config = home / ".persona"
    commands = config / "bin"
    commands.mkdir(parents=True)
    script = f"#!{sys.executable}\n" + Path(__file__).read_text(encoding="utf-8")
    for name in ("herdr", "persona-node"):
        exe = commands / name
        exe.write_text(script, encoding="utf-8")
        exe.chmod(0o700)
    sock = home / f".config/herdr/sessions/{SESSION}/herdr.sock"
    sock.parent.mkdir(parents=True)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(sock))
    save(config / "link.status.json", {
        "state": "connected", "mode": "passive", "hub_name": "测试 Hub", "machine": "devbox-fixture",
        "last_seen": "2026-12-16T12:00:00Z", "version": "0.9.5", "token": LINK_TOKEN,
        "attention": {"needs_you": 2, "web_url": f"https://example.test/{LINK_TOKEN}"},
    })
    save(config / "link.json", {"token": LINK_TOKEN})
    (config / "launch.key").write_text(LAUNCH_KEY, encoding="utf-8")
    claude = home / ".claude"
    claude.mkdir()
    save(claude / "settings.json", {"env": {"ANTHROPIC_AUTH_TOKEN": CLAUDE_TOKEN}})
    save(config / "snapshot.json", {
        "workspaces": [{"workspace_id": "w1A", "label": "产品工作区", "number": 1, "secret": LINK_TOKEN}],
        "tabs": [{"workspace_id": "w1A", "tab_id": "w1A:t1", "label": "需求规划", "number": 1}],
        "agents": [
            {
                "workspace_id": "w1A", "tab_id": "w1A:t1", "pane_id": PANE_1, "terminal_id": TERM_1,
                "agent": "claude", "agent_status": "idle", "cwd": "/tmp/demo",
                "terminal_title_stripped": "整理需求", "name": "planner", "focused": False,
                "tokens": {"persona_todo": "梳理面板交互", "persona_todo_ref": LAUNCH_KEY},
            },
            {
                "workspace_id": "w1A", "tab_id": "w1A:t1", "pane_id": PANE_2, "terminal_id": TERM_2,
                "agent": "codex", "agent_status": "working", "cwd": "/tmp/demo",
                "terminal_title_stripped": "检查界面", "name": "reviewer", "focused": True,
            },
        ],
    })
    return sock


def _main():
    home = Path(os.environ["HOME"])
    config = home / ".persona"
    tool = Path(sys.argv[0]).name
    args = sys.argv[1:]
    if tool == "persona-node":
        print(json.dumps({
            "ok": True,
            "checks": [
                {"name": "node.sock", "status": "ok", "detail": LINK_TOKEN},
                {"name": "herdr", "status": "warn", "detail": CLAUDE_TOKEN},
            ],
        }, ensure_ascii=False))
        return
    if args[:2] == ["--session", SESSION]:
        args = args[2:]
    snap_path = config / "snapshot.json"
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    if args == ["api", "snapshot"]:
        print(json.dumps({"result": {"snapshot": snap}}, ensure_ascii=False))
        return
    if args[:2] == ["agent", "read"]:
        pane = args[2]
        sys.stdout.write(
            f"\x1b[32m{OUTPUT} ({pane})\x1b[0m\n"
            f"{LINK_TOKEN}\n{LAUNCH_KEY}\nAuthorization: Bearer {CLAUDE_TOKEN}\n"
        )
        return
    if args[:2] == ["agent", "rename"] and len(args) == 4:
        for a in snap["agents"]:
            if a["pane_id"] == args[2]:
                a["name"] = args[3]
        save(snap_path, snap)
        print(json.dumps({"result": {"ok": True}}))
        return
    if args[:2] == ["tab", "rename"] and len(args) == 4:
        for t in snap["tabs"]:
            if t["tab_id"] == args[2]:
                t["label"] = args[3]
        save(snap_path, snap)
        print(json.dumps({"result": {"ok": True}}))
        return
    if args[:2] == ["workspace", "rename"] and len(args) == 4:
        for w in snap["workspaces"]:
            if w["workspace_id"] == args[2]:
                w["label"] = args[3]
        save(snap_path, snap)
        print(json.dumps({"result": {"ok": True}}))
        return
    if args[:2] == ["agent", "focus"] and len(args) == 3:
        for a in snap["agents"]:
            a["focused"] = a["pane_id"] == args[2]
        save(snap_path, snap)
        print(json.dumps({"result": {"ok": True}}))
        return
    if args[:2] == ["agent", "prompt"] and len(args) == 4:
        print(json.dumps({"result": {"submitted": True}}))
        return
    if args[:2] == ["pane", "close"] and len(args) == 3:
        snap["agents"] = [a for a in snap["agents"] if a["pane_id"] != args[2]]
        save(snap_path, snap)
        print(json.dumps({"result": {"closed": True}}))
        return
    print(json.dumps({"error": {"code": "unknown_command", "message": " ".join(args)}}), file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    _main()
