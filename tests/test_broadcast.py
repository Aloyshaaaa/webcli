"""Unit tests for webcli one-click resource broadcast (server.py + tools.py)."""
import json
import os
import socket
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import tornado.testing

HERE = Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import server  # noqa: E402
import tools  # noqa: E402


class FakeSession:
    def __init__(self, sid, kind="claude", name="demo", alive=True):
        self.id = sid
        self.kind = kind
        self.name = name
        self.alive = alive
        self.writes = []

    def write(self, data):
        self.writes.append(data)


class BroadcastHandlerTest(tornado.testing.AsyncHTTPTestCase):
    def setUp(self):
        self._orig_sessions = dict(server.Hub.sessions)
        self._orig_state = server.Hub.state
        server.Hub.state = types.SimpleNamespace(recent=[], folded={})
        super().setUp()

    def tearDown(self):
        server.Hub.sessions = self._orig_sessions
        server.Hub.state = self._orig_state
        super().tearDown()

    def get_app(self):
        return server.make_app()

    def _post(self, body):
        return self.fetch(
            "/api/broadcast",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps(body, ensure_ascii=False),
        )

    def test_meta_advertises_broadcast(self):
        res = self.fetch("/api/meta")
        self.assertEqual(res.code, 200)
        data = json.loads(res.body)
        self.assertTrue(data.get("broadcast"))

    def test_webcli_validation_and_delivery(self):
        c1 = FakeSession("aaa11111", kind="claude", name="c1", alive=True)
        c2 = FakeSession("bbb22222", kind="codex", name="c2", alive=True)
        sh = FakeSession("ccc33333", kind="shell", name="sh", alive=True)
        tl = FakeSession("ddd44444", kind="__webcli_tool_x", name="__webcli_tool_x", alive=True)
        tl.kind = "claude"
        dead = FakeSession("eee55555", kind="agy", name="dead", alive=False)
        server.Hub.sessions = {s.id: s for s in (c1, c2, sh, tl, dead)}

        # Reject empty & control chars
        self.assertEqual(self._post({"text": "   ", "webcli_ids": ["aaa11111"]}).code, 400)
        self.assertEqual(self._post({"text": "hi\x1b[2J", "webcli_ids": ["aaa11111"]}).code, 400)
        self.assertEqual(self._post({"text": "hi\x03", "webcli_ids": ["aaa11111"]}).code, 400)
        self.assertEqual(self._post({"text": "hi", "webcli_ids": [], "persona_targets": []}).code, 400)

        # Deliver with submit=False (paste only, newlines collapsed)
        res = self._post({
            "text": "line1\n  line2",
            "submit": False,
            "webcli_ids": ["aaa11111", "ccc33333", "ddd44444", "eee55555", "missing0"],
        })
        self.assertEqual(res.code, 200)
        data = json.loads(res.body)
        self.assertEqual(data["sent"], 1)
        self.assertEqual(data["failed"], 4)
        self.assertEqual(c1.writes, ["\x1b[200~line1 line2\x1b[201~".encode("utf-8")])
        self.assertEqual(sh.writes, [])
        self.assertEqual(tl.writes, [])
        self.assertEqual(dead.writes, [])

        # Deliver with submit=True (bracketed paste followed by \r)
        c2_res = self._post({"text": "reduce workers", "submit": True, "webcli_ids": ["bbb22222"]})
        self.assertEqual(c2_res.code, 200)
        self.assertEqual(json.loads(c2_res.body)["sent"], 1)
        # Wait for the 0.16s call_later carriage return
        self.io_loop.call_later(0.25, self.stop)
        self.wait()
        self.assertEqual(
            c2.writes,
            ["\x1b[200~reduce workers\x1b[201~".encode("utf-8"), b"\r"],
        )

    def test_persona_broadcast_working_idle_blocked_and_leading_dash(self):
        calls = []
        snapshot = {
            "workspaces": [],
            "tabs": [],
            "agents": [
                {"pane_id": "w1:p1", "terminal_id": "t1", "agent": "codex", "agent_status": "working"},
                {"pane_id": "w1:p2", "terminal_id": "t2", "agent": "claude", "agent_status": "idle"},
                {"pane_id": "w1:p3", "terminal_id": "t3", "agent": "codex", "agent_status": "blocked"},
            ],
        }

        def fake_run(tool, *args, session=None, socket=None, text=False):
            calls.append((tool, session, args))
            return {"result": {"ok": True}}

        with patch.object(server, "persona_sockets", return_value={"persona-1": "/tmp/fake.sock"}), \
             patch.object(server, "persona_snapshot", return_value=snapshot), \
             patch.object(server, "persona_run", side_effect=fake_run):
            res = self._post({
                "text": "-j1 please",
                "persona_targets": [
                    {"session": "persona-1", "pane_id": "w1:p1", "terminal_id": "t1", "agent": "codex"},
                    {"session": "persona-1", "pane_id": "w1:p2", "terminal_id": "t2", "agent": "claude"},
                    {"session": "persona-1", "pane_id": "w1:p3", "terminal_id": "t3", "agent": "codex"},
                    {"session": "persona-1", "pane_id": "w1:p1", "terminal_id": "stale", "agent": "codex"},
                ],
            })
        self.assertEqual(res.code, 200)
        data = json.loads(res.body)
        self.assertEqual(data["sent"], 2)
        self.assertEqual(data["failed"], 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][2], ("agent", "prompt", "w1:p1", " -j1 please"))
        self.assertEqual(calls[1][2], ("agent", "prompt", "w1:p2", " -j1 please"))


class ToolsPersonaBroadcastTest(unittest.TestCase):
    def test_tools_persona_broadcast_with_fake_herdr(self):
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="wb-") as tmp:
            base = Path(tmp)
            bin_dir = base / ".persona" / "bin"
            sock_dir = base / ".config" / "herdr" / "sessions" / "persona-test1"
            bin_dir.mkdir(parents=True)
            sock_dir.mkdir(parents=True)
            log_file = base / "prompts.jsonl"

            sock_path = sock_dir / "herdr.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(1)

            fake_herdr = bin_dir / "herdr"
            fake_herdr.write_text(
                f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
if "snapshot" in args:
    print(json.dumps({{"result": {{"snapshot": {{"agents": [
        {{"pane_id": "w1:p1", "terminal_id": "t1", "agent": "codex", "agent_status": "working"}},
        {{"pane_id": "w1:p2", "terminal_id": "t2", "agent": "claude", "agent_status": "idle"}},
        {{"pane_id": "w1:p3", "terminal_id": "t3", "agent": "codex", "agent_status": "blocked"}}
    ]}}}}}}))
elif "prompt" in args:
    idx = args.index("prompt")
    with open({str(log_file)!r}, "a", encoding="utf-8") as f:
        f.write(json.dumps({{"pane": args[idx+1], "text": args[idx+2]}}) + "\\n")
    print(json.dumps({{"result": {{"submitted": True}}}}))
else:
    print(json.dumps({{"error": {{"code": "unknown"}}}}))
    sys.exit(1)
""",
                encoding="utf-8",
            )
            fake_herdr.chmod(0o755)
            try:
                with patch.dict(os.environ, {"WEBCLI_PERSONA_HOME": str(base)}):
                    res = tools.dispatch({
                        "action": "persona_broadcast",
                        "text": "-slow down\nnow",
                        "targets": [
                            {"session": "persona-test1", "pane_id": "w1:p1", "terminal_id": "t1", "agent": "codex"},
                            {"session": "persona-test1", "pane_id": "w1:p2", "terminal_id": "t2", "agent": "claude"},
                            {"session": "persona-test1", "pane_id": "w1:p3", "terminal_id": "t3", "agent": "codex"},
                        ],
                    })
                self.assertTrue(res["ok"])
                self.assertEqual(res["sent"], 2)
                self.assertEqual(res["failed"], 1)
                logged = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(logged, [
                    {"pane": "w1:p1", "text": " -slow down now"},
                    {"pane": "w1:p2", "text": " -slow down now"},
                ])
                with self.assertRaises(tools.ToolError):
                    tools.dispatch({"action": "persona_broadcast", "text": "bad\x1b", "targets": []})
            finally:
                srv.close()


if __name__ == "__main__":
    unittest.main()
