"""Offline Persona API tests with a local socket and deterministic CLI responses."""
import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import tornado.httpclient
import tornado.httpserver
import tornado.testing
import tornado.web
import tornado.websocket
from tornado.testing import AsyncHTTPTestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server


class PersonaTest(AsyncHTTPTestCase):
    def get_app(self):
        return server.make_app()

    def setUp(self):
        super().setUp()
        scratch = os.path.realpath(tempfile.gettempdir())
        if len(os.fsencode(scratch)) > 48:
            scratch = "/tmp"
        directory = tempfile.TemporaryDirectory(prefix="p", dir=scratch)
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        path = self.home / ".config/herdr/sessions/persona-local/herdr.sock"
        path.parent.mkdir(parents=True)
        self.sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.sock.close)
        self.sock.bind(str(path))
        self.path = path
        self.link = self.home / ".persona/link.status.json"
        self.link.parent.mkdir()
        self.link.write_text(json.dumps({
            "state": "connected", "mode": "passive", "hub_name": "测试 Hub", "machine": "testbox",
            "version": "1.2.3", "token": "fixture-secret",
            "attention": {"needs_you": 2, "web_url": "https://example.org/?token=fixture-secret"},
        }))
        self.agent = {
            "pane_id": "wA:p1", "tab_id": "wA:t1", "workspace_id": "wA", "terminal_id": "term_a",
            "agent": "codex", "agent_status": "idle", "cwd": "/test", "name": "old-name",
            "terminal_title_stripped": "Agent title", "tokens": {"persona_todo": "待办", "persona_todo_ref": "fixture-secret"},
        }
        self.snapshot = {
            "agents": [self.agent], "panes": [{"output": "fixture-secret"}],
            "workspaces": [{"workspace_id": "wA", "label": "开发", "number": 1}],
            "tabs": [{"tab_id": "wA:t1", "workspace_id": "wA", "label": "终端", "number": 1}],
        }
        home = patch.object(server, "PERSONA_HOME", str(self.home))
        cli = patch.object(server.subprocess, "run", side_effect=self.run_cli)
        home.start()
        self.cli = cli.start()
        self.addCleanup(home.stop)
        self.addCleanup(cli.stop)

    def run_cli(self, argv, *, env, capture_output, timeout):
        self.assertEqual(env["HOME"], str(self.home))
        self.assertTrue(capture_output)
        self.assertGreater(timeout, 0)
        if argv[0].endswith("/herdr"):
            self.assertEqual(env["HERDR_SOCKET"], str(self.path))
            self.assertEqual(argv[1:3], ["--session", "persona-local"])
            command = argv[3:]
            if command == ["api", "snapshot"]:
                payload = {"result": {"snapshot": self.snapshot}}
            elif command[:2] == ["agent", "read"]:
                return subprocess.CompletedProcess(
                    argv, 0,
                    b"\x1b[32mhello <b>world</b>\x1b[0m\nAuthorization: Bearer topsecret99\nfixture-secret\n",
                    b"",
                )
            else:
                payload = {"result": {"item": "fixture-secret"}}
        else:
            self.assertEqual(argv[1:], ["node", "doctor", "--json"])
            payload = {
                "ok": True,
                "checks": [
                    {"name": "node.sock", "status": "ok", "detail": "fixture-secret"},
                    {"name": "herdr", "status": "warn", "detail": "fixture-secret"},
                ],
            }
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode(), b"")

    def action(self, name, **body):
        return self.fetch("/api/persona/persona-local/" + name, method="POST",
                          headers={"Content-Type": "application/json"}, body=json.dumps(body))

    def agent_action(self, name, **body):
        identity = {"kind": "agent", "id": "wA:p1", "agent": "codex", "terminal_id": "term_a"}
        return self.action(name, **{**identity, **body})

    def test_overview_and_doctor_only_return_display_fields(self):
        (self.home / ".persona/link.json").write_text(json.dumps({"token": "fixture-secret"}))
        response = self.fetch("/api/persona")
        self.assertEqual(response.code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        data = json.loads(response.body)
        self.assertEqual(data["link"]["state"], "connected")
        self.assertEqual(data["link"]["needs_you"], 2)
        self.assertNotIn(b"fixture-secret", response.body)
        session = data["sessions"][0]
        self.assertEqual(session["workspaces"][0]["label"], "开发")
        self.assertEqual(session["tabs"][0]["label"], "终端")
        self.assertEqual(session["agents"][0]["persona_todo"], "待办")
        self.assertNotIn("panes", session)
        response = self.fetch("/api/persona/doctor")
        self.assertEqual(response.code, 200)
        self.assertNotIn(b"fixture-secret", response.body)
        self.assertEqual(json.loads(response.body), {
            "ok": True, "total": 2, "passed": 1, "warnings": 1, "failed": 0,
            "checks": [
                {"name": "node.sock", "status": "ok"},
                {"name": "herdr", "status": "warn"},
            ],
        })

    def test_terminal_read_strips_ansi_and_redacts_secrets(self):
        (self.home / ".persona/link.json").write_text(json.dumps({"token": "fixture-secret"}))
        response = self.fetch("/api/persona/persona-local/wA:p1/term_a")
        self.assertEqual(response.code, 200)
        data = json.loads(response.body)
        self.assertIn("hello <b>world</b>", data["output"])
        self.assertNotIn("\x1b", data["output"])
        self.assertNotIn("fixture-secret", data["output"])
        self.assertNotIn("topsecret99", data["output"])
        self.assertIn("[已隐藏]", data["output"])
        self.assertEqual(
            self.cli.call_args.args[0][3:],
            ["agent", "read", "wA:p1", "--source", "visible", "--format", "text"],
        )
        # Encoded colon (%3A) through reverse proxies must also resolve cleanly
        self.assertEqual(self.fetch("/api/persona/persona-local/wA%3Ap1/term_a").code, 200)
        # Stale terminal id -> 409; missing pane -> 404
        self.assertEqual(self.fetch("/api/persona/persona-local/wA:p1/term_stale").code, 409)
        self.assertEqual(self.fetch("/api/persona/persona-local/wA:p9/term_a").code, 404)

    def test_unavailable_socket_and_status(self):
        self.path.unlink()
        self.path.touch()  # a leftover regular file is not a socket
        self.link.write_text("[{}]")
        data = json.loads(self.fetch("/api/persona").body)
        self.assertIn("error", data["link"])
        self.assertEqual(data["sessions"], [])
        self.assertEqual(self.agent_action("focus").code, 404)
        self.assertEqual(self.fetch("/api/persona/persona-local/wA:p1/term_a").code, 404)
        self.cli.assert_not_called()

    def test_cli_failures_hide_tool_output(self):
        self.cli.side_effect = FileNotFoundError
        self.assertEqual(self.fetch("/api/persona/doctor").code, 503)
        self.cli.side_effect = subprocess.TimeoutExpired("fixture-secret", 4)
        response = self.fetch("/api/persona/doctor")
        self.assertEqual(response.code, 504)
        self.assertNotIn(b"fixture-secret", response.body)
        self.cli.side_effect = None
        self.cli.return_value = subprocess.CompletedProcess([], 0, b"fixture-secret", b"")
        data = json.loads(self.fetch("/api/persona").body)
        self.assertEqual(data["link"]["state"], "connected")
        self.assertIn("error", data["sessions"][0])
        self.assertEqual(self.agent_action("focus").code, 502)
        self.cli.return_value = subprocess.CompletedProcess([], 1, b"", json.dumps({
            "error": {"code": "server_not_running", "message": "fixture-secret"},
        }).encode())
        response = self.agent_action("focus")
        self.assertEqual(response.code, 503)
        self.assertNotIn(b"fixture-secret", response.body)

    def test_rename_focus_prompt_and_close_use_scoped_argv(self):
        for kind, target, name, argv in [
            ("agent", "wA:p1", "new-name", ["agent", "rename", "wA:p1", "new-name"]),
            ("tab", "wA:t1", "-标签页", ["tab", "rename", "wA:t1", "-标签页"]),
            ("workspace", "wA", "$(literal)", ["workspace", "rename", "wA", "$(literal)"]),
        ]:
            with self.subTest(kind=kind):
                response = self.action("rename", kind=kind, id=target, text=name, terminal_id="term_a", agent="codex")
                self.assertEqual(json.loads(response.body), {"ok": True})
                self.assertEqual(self.cli.call_args.args[0][3:], argv)
        self.assertEqual(self.agent_action("focus").code, 200)
        self.assertEqual(self.cli.call_args.args[0][3:], ["agent", "focus", "wA:p1"])
        message = '-第一行 "$(literal)";\n第二行'
        response = self.agent_action("prompt", text=message)
        self.assertEqual(json.loads(response.body), {"ok": True})
        self.assertEqual(self.cli.call_args.args[0][3:], ["agent", "prompt", "wA:p1", " " + message])
        # Close requires explicit confirmed=True and runs `pane close`
        self.assertEqual(self.agent_action("close").code, 400)
        response = self.agent_action("close", confirmed=True)
        self.assertEqual(response.code, 200)
        self.assertEqual(json.loads(response.body), {"ok": True})
        self.assertEqual(self.cli.call_args.args[0][3:], ["pane", "close", "wA:p1"])

    def test_rejects_non_json_and_bad_inputs(self):
        response = self.fetch("/api/persona/persona-local/prompt", method="POST", body="text=hello")
        self.assertEqual(response.code, 415)
        self.assertEqual(self.agent_action("rename", text="--clear").code, 400)
        self.assertEqual(self.agent_action("prompt", text="hello\x1b").code, 400)
        self.assertEqual(self.agent_action("prompt", text="hello\ud800").code, 400)
        self.assertEqual(self.agent_action("focus", id="--current").code, 400)
        self.assertEqual(self.action("close", kind="workspace", id="wA", confirmed=True).code, 400)
        self.cli.assert_not_called()

    def test_rejects_stale_or_busy_agent(self):
        self.assertEqual(self.agent_action("focus", terminal_id="old").code, 404)
        self.agent["agent_status"] = "working"
        self.assertEqual(self.agent_action("prompt", text="hello").code, 409)
        self.assertEqual(self.cli.call_count, 2)
        self.assertTrue(all(call.args[0][3:] == ["api", "snapshot"] for call in self.cli.call_args_list))


class PersonaProxyTest(AsyncHTTPTestCase):
    """Tests for /persona-app HTTP + WebSocket reverse proxy."""

    def get_app(self):
        return server.make_app()

    def setUp(self):
        super().setUp()
        self.seen_requests = []

        test_case = self

        class MockHubHttp(tornado.web.RequestHandler):
            def check_xsrf_cookie(self):
                pass

            def get(self, rest="/"):
                rest = "/" + rest.lstrip("/")
                prefix = self.request.headers.get("X-Forwarded-Prefix", "")
                test_case.seen_requests.append({
                    "method": "GET",
                    "path": rest,
                    "query": self.request.query,
                    "host": self.request.host,
                    "prefix": prefix,
                    "cookie": self.request.headers.get("Cookie", ""),
                })
                if rest == "/":
                    self.set_header("Content-Type", "text/html; charset=utf-8")
                    self.finish(f'<!doctype html><base href="{prefix}/" /><title>Persona Mock</title>')
                elif rest == "/api/v1/health":
                    self.set_header("Content-Type", "application/json")
                    self.finish(json.dumps({"ok": True, "version": "0.20.0", "hub_name": "mock-hub"}))
                elif rest == "/redir":
                    self.redirect("/inbox?tab=1")
                elif rest == "/login-cookie":
                    self.add_header("Set-Cookie", "persona_admin=abc; Path=/admin; HttpOnly")
                    self.add_header("Set-Cookie", "persona_sid=xyz; Path=/; HttpOnly")
                    self.finish("ok")
                elif rest == "/stream":
                    self.set_header("Content-Type", "text/event-stream")
                    self.write("data: one\n\n")
                    self.flush()
                    self.write("data: two\n\n")
                    self.finish()
                else:
                    self.set_status(404)
                    self.finish("not found")

            def post(self, rest="/"):
                rest = "/" + rest.lstrip("/")
                self.set_header("Content-Type", "application/json")
                self.finish(json.dumps({
                    "path": rest,
                    "prefix": self.request.headers.get("X-Forwarded-Prefix", ""),
                    "body": self.request.body.decode("utf-8", "replace"),
                }))

        class MockHubWs(tornado.websocket.WebSocketHandler):
            def check_origin(self, origin):
                return True

            def select_subprotocol(self, subprotocols):
                return subprotocols[0] if subprotocols else None

            def open(self):
                self.write_message(json.dumps({
                    "hello": True,
                    "prefix": self.request.headers.get("X-Forwarded-Prefix", ""),
                    "query": self.request.query,
                    "proto": self.selected_subprotocol,
                }))

            def on_message(self, message):
                if isinstance(message, bytes):
                    self.write_message(b"bin:" + message, binary=True)
                else:
                    self.write_message("txt:" + message)

        mock_app = tornado.web.Application([
            (r"/api/v1/ws", MockHubWs),
            (r"/(.*)", MockHubHttp),
        ])
        self.mock_server = tornado.httpserver.HTTPServer(mock_app)
        sock = tornado.testing.bind_unused_port()
        self.mock_port = sock[1]
        self.mock_server.add_sockets([sock[0]])
        self.state_patch = patch.object(server.Hub, "state", server.State())
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.hub_patch = patch.object(server, "PERSONA_HUB_URL", f"http://127.0.0.1:{self.mock_port}")
        self.hub_patch.start()
        self.addCleanup(self.hub_patch.stop)

    def tearDown(self):
        self.mock_server.stop()
        super().tearDown()

    def test_redirect_and_http_proxy_headers_cookies_and_streams(self):
        # /persona-app redirects to /persona-app/
        r = self.fetch("/persona-app?foo=bar", follow_redirects=False)
        self.assertEqual(r.code, 302)
        self.assertEqual(r.headers["Location"], "/persona-app/?foo=bar")

        # Direct access sets X-Forwarded-Prefix: /persona-app, preserves Host, and strips webcli_base cookie
        r = self.fetch("/persona-app/", headers={"Cookie": "webcli_base=; other=1"})
        self.assertEqual(r.code, 200)
        self.assertIn(b'<base href="/persona-app/" />', r.body)
        self.assertEqual(self.seen_requests[-1]["cookie"], "other=1")
        self.assertEqual(self.seen_requests[-1]["host"], f"127.0.0.1:{self.get_http_port()}")

        # Behind code-server proxy via webcli_base cookie
        r = self.fetch("/persona-app/", headers={"Cookie": "webcli_base=%2Fproxy%2F7799"})
        self.assertEqual(r.code, 200)
        self.assertIn(b'<base href="/proxy/7799/persona-app/" />', r.body)

        # Redirect Location rewritten under prefix
        r = self.fetch("/persona-app/redir", follow_redirects=False, headers={"Cookie": "webcli_base=%2Fproxy%2F7799"})
        self.assertEqual(r.code, 302)
        self.assertEqual(r.headers["Location"], "/proxy/7799/persona-app/inbox?tab=1")

        # Multiple Set-Cookie headers have Path rewritten
        r = self.fetch("/persona-app/login-cookie")
        self.assertEqual(r.code, 200)
        cookies = r.headers.get_list("Set-Cookie")
        self.assertEqual(len(cookies), 2)
        self.assertTrue(any("Path=/persona-app/admin" in c for c in cookies))
        self.assertTrue(any("Path=/persona-app/" in c for c in cookies))

        # POST JSON body + streaming SSE
        r = self.fetch("/persona-app/api/v1/echo", method="POST",
                       headers={"Content-Type": "application/json"}, body='{"a":1}')
        self.assertEqual(r.code, 200)
        self.assertEqual(json.loads(r.body), {"path": "/api/v1/echo", "prefix": "/persona-app", "body": '{"a":1}'})
        r = self.fetch("/persona-app/stream")
        self.assertEqual(r.code, 200)
        self.assertIn(b"data: one\n\ndata: two\n\n", r.body)

        # /api/meta advertises persona_web
        meta = json.loads(self.fetch("/api/meta").body)
        self.assertTrue(meta["persona_web"])
        self.assertEqual(meta["persona_web_path"], "persona-app/")

    @tornado.testing.gen_test
    async def test_websocket_proxy_subprotocol_text_and_binary(self):
        ws_url = self.get_url("/persona-app/api/v1/ws?client=web").replace("http://", "ws://", 1)
        req = tornado.httpclient.HTTPRequest(
            ws_url,
            headers={"Cookie": "webcli_base=%2Fproxy%2F7799"},
        )
        ws = await tornado.websocket.websocket_connect(req, subprotocols=["persona.v2", "persona.v1"])
        try:
            self.assertEqual(ws.selected_subprotocol, "persona.v2")
            hello = json.loads(await ws.read_message())
            self.assertTrue(hello["hello"])
            self.assertEqual(hello["prefix"], "/proxy/7799/persona-app")
            self.assertEqual(hello["query"], "client=web")
            self.assertEqual(hello["proto"], "persona.v2")

            ws.write_message("ping-text")
            self.assertEqual(await ws.read_message(), "txt:ping-text")

            ws.write_message(b"\x01\x02\x03", binary=True)
            self.assertEqual(await ws.read_message(), b"bin:\x01\x02\x03")
        finally:
            ws.close()

    def test_unreachable_hub_returns_502(self):
        with patch.object(server, "PERSONA_HUB_URL", "http://127.0.0.1:1"):
            r = self.fetch("/persona-app/api/v1/health")
            self.assertEqual(r.code, 502)
            self.assertIn("error", json.loads(r.body))
