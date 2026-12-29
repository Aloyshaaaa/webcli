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


class PersonaDiagTest(AsyncHTTPTestCase):
    """Offline unit and API tests for persona_diag.py, server routes, and tools.py fallback."""

    def get_app(self):
        return server.make_app()

    def setUp(self):
        super().setUp()
        import persona_diag
        import tools

        self.pd = persona_diag
        self.tools = tools
        tmp = tempfile.TemporaryDirectory(prefix="pdiag-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.pdir = self.home / ".persona"
        self.pdir.mkdir(parents=True)
        self.hub_dir = self.root / "persona-hub"
        (self.hub_dir / "logs").mkdir(parents=True)
        (self.hub_dir / ".instance.lock").write_text("hub-pod-old since 2026-12-01 00:00:00\n")
        (self.hub_dir / "logs/boot.log").write_text("[2026-12-01 00:00:00] entry: hub-pod-old starting\n")
        (self.hub_dir / "logs/hub.log").write_text(
            "2026/12/01 10:27:40 info: running\n"
            "assistant: 2026/12/01 10:27:41 channels: ch1: 飞书 /agent 没在运行; trying again\n"
        )
        self.pg_dir = self.root / "persona-pg"
        self.pg_dir.mkdir()
        (self.pg_dir / "postgres.log").write_text("2026-12-01 10:26:48 LOG: checkpoint complete\n")

        (self.pdir / "link.json").write_text(json.dumps({"token": "super-secret-link-token"}))
        self.link_status_path = self.pdir / "link.status.json"
        self._write_link_status("connected")
        (self.pdir / "link.log").write_text(
            "2026/12/01 10:00:00 persona-link: passive: stream from 10.0.0.0/24\n"
            "2026/12/01 10:27:53 persona-link: passive: stream from 10.0.0.0/24 ended\n"
        )
        (self.pdir / "node-attach.log").write_text(
            '2026/12/01 10:27:53 node: level=WARN msg="connection lost" reason=EOF\n'
            '2026/12/01 10:29:00 node: share_creation {"result":"send_error"} token=super-secret-link-token\n'
        )
        (self.pdir / "reconnect.log").write_text("Hub updated node-a to 10.0.0.10:18663\n")

        self.env_file = self.root / ".env"
        self.env_file.write_text(
            f"WEBCLI_PERSONA_HOME={self.home}\n"
            f"WEBCLI_PERSONA_HUB_DIR={self.hub_dir}\n"
            f"WEBCLI_PERSONA_PG_DIR={self.pg_dir}\n"
        )

        self.state_patch = patch.object(server.Hub, "state", server.State())
        self.home_patch = patch.object(server, "PERSONA_HOME", str(self.home))
        self.root_patch = patch.object(server, "ROOT", str(self.root))
        self.hub_url_patch = patch.object(server, "PERSONA_HUB_URL", "")
        self.state_patch.start()
        self.home_patch.start()
        self.root_patch.start()
        self.hub_url_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.addCleanup(self.home_patch.stop)
        self.addCleanup(self.root_patch.stop)
        self.addCleanup(self.hub_url_patch.stop)

    def _write_link_status(self, state, **extra):
        payload = {
            "state": state,
            "mode": "passive",
            "hub_name": "demo-hub",
            "machine": "devbox",
            "last_seen": "2026-12-01T10:27:29Z",
            "version": "0.9.1",
            "attention": {"needs_you": 0},
        }
        payload.update(extra)
        self.link_status_path.write_text(json.dumps(payload))

    def _base_hub(self, **overrides):
        hub = {
            "target": {"url": "http://demo-hub.local:18660", "host": "demo-hub.local", "port": 18660, "source": "config"},
            "dns_ok": True, "resolved_ips": ["127.0.0.1"], "dns_error": "",
            "tcp_ok": False, "tcp_latency_ms": None, "tcp_error": "connection_refused",
            "ssh_tcp_ok": False, "http_ok": False, "http_status": None,
            "http_version": "", "http_hub_name": "", "http_error": "",
            "shared_logs": {
                "lock_state": "free", "lock_holder": "hub-pod-old",
                "boot_log_age_sec": 3600, "boot_tail": ["[2026-12-01 00:00:00] entry: hub-pod-old starting"],
                "latest_boot_pod": "hub-pod-old", "latest_pg_check": "", "latest_personad": "",
                "hub_log_age_sec": 600, "hub_tail": ["2026/12/01 10:27:40 info: running"],
                "channel_warnings": [], "pg_log_age_sec": 600, "pg_tail": [], "pg_fatal": [],
            },
        }
        hub.update(overrides)
        return hub

    def _base_local(self, *, node_ok=True, link_ok=True, state="listening"):
        return {
            "node_pids": [101] if node_ok else [],
            "link_pids": [102] if link_ok else [],
            "node_running": node_ok,
            "link_running": link_ok,
            "link_status": {"state": state, "last_seen": "2026-12-01T10:27:29Z", "last_seen_age_sec": 300, "error": ""},
            "connector_address": "10.0.0.10:18663",
            "link_log": {
                "tail": ["2026/12/01 10:27:53 persona-link: passive: stream from 10.0.0.0/24 ended"],
                "last_stream_ended": "2026/12/01 10:27:53 persona-link: passive: stream from 10.0.0.0/24 ended",
                "last_stream_started": "", "last_paired": "", "age_sec": 300,
            },
            "node_log": {
                "alerts": ['2026/12/01 10:27:53 node: level=WARN msg="connection lost"'],
                "send_error_count": 1, "age_sec": 300,
            },
            "reconnect_tail": [],
        }

    def test_verdict_classification_matrix(self):
        cfg = self.pd.load_config(str(self.env_file), persona_home=str(self.home), root=str(self.root))
        cases = [
            (
                "healthy",
                self._base_local(state="connected"),
                self._base_hub(tcp_ok=True, http_ok=True, tcp_latency_ms=3, http_version="0.9.1"),
                {"configured": True, "ok": True, "pods": [{"name": "hub-1", "status": "Running", "node": "node-b"}], "service": {"ready_replicas": 1}, "events": [], "capabilities": {"restart_pod": True}},
                "healthy", False,
            ),
            (
                "hub_pod_mount_failed",
                self._base_local(state="listening"),
                self._base_hub(),
                {
                    "configured": True, "ok": True,
                    "service": {"ready_replicas": 0, "is_online": True, "replicas": 1},
                    "pods": [{"name": "hub-stuck", "status": "Initializing", "status_msg": "PodInitializing", "node": "node-bad", "create_time": "2026-12-01T10:00:00Z"}],
                    "events": [{"time": "2026-12-01T10:35:00Z", "type": "Warning", "reason": "FailedMount", "pod": "hub-stuck", "count": 5, "message": "mmlscluster timeout after 5 seconds"}],
                    "capabilities": {"restart_pod": True},
                },
                "hub_pod_mount_failed", True,
            ),
            (
                "hub_pod_quota_pending",
                self._base_local(state="listening"),
                self._base_hub(),
                {
                    "configured": True, "ok": True,
                    "service": {"ready_replicas": 0, "is_online": True, "replicas": 1},
                    "pods": [{"name": "hub-wait", "status": "Pending", "node": ""}],
                    "events": [{"time": "2026-12-01T10:35:00Z", "type": "Warning", "reason": "FailedScheduling", "pod": "hub-wait", "count": 3, "message": "TeamQuotaNotEnough: requested 4"}],
                    "capabilities": {"restart_pod": True},
                },
                "hub_pod_quota_pending", False,
            ),
            (
                "hub_pod_starting",
                self._base_local(state="listening"),
                self._base_hub(shared_logs={**self._base_hub()["shared_logs"], "boot_log_age_sec": 15, "latest_personad": ""}),
                {
                    "configured": True, "ok": True,
                    "service": {"ready_replicas": 0, "is_online": True, "replicas": 1},
                    "pods": [{"name": "hub-boot", "status": "Running", "node": "node-ok"}],
                    "events": [],
                    "capabilities": {"restart_pod": True},
                },
                "hub_pod_starting", False,
            ),
            (
                "local_node_down",
                self._base_local(node_ok=False, link_ok=True, state="listening"),
                self._base_hub(tcp_ok=True, http_ok=True),
                {"configured": False, "ok": None, "capabilities": {"restart_pod": False}},
                "local_node_down", False,
            ),
            (
                "link_disconnected",
                self._base_local(state="listening"),
                self._base_hub(tcp_ok=True, http_ok=True),
                {"configured": False, "ok": None, "capabilities": {"restart_pod": False}},
                "link_disconnected", False,
            ),
            (
                "hub_unreachable",
                self._base_local(state="listening"),
                self._base_hub(),
                {"configured": False, "ok": None, "capabilities": {"restart_pod": False}},
                "hub_unreachable", False,
            ),
        ]
        for label, loc, hub, cluster, expected_code, expect_restart_rec in cases:
            with self.subTest(case=label):
                verdict, layers, timeline, actions, summary = self.pd._synthesize(loc, hub, cluster, cfg)
                self.assertEqual(verdict["code"], expected_code)
                self.assertEqual(len(layers), 4)
                self.assertEqual(actions["restart_pod"]["recommended"], expect_restart_rec)
                self.assertTrue(summary)
                if label == "hub_pod_mount_failed":
                    self.assertIn("hub-stuck", verdict["detail"])
                    self.assertIn("node-bad", verdict["detail"])
                    self.assertTrue(any(t["source"] == "cluster" for t in timeline))

    def test_dotenv_isolation_on_persona_home_override(self):
        env_path = self.root / "dotenv.env"
        env_path.write_text(
            "WEBCLI_PERSONA_HOME=/real/persona/home\n"
            "WEBCLI_PERSONA_HUB_CMD=/real/hub-ctl\n"
            "WEBCLI_PERSONA_HUB_DIR=/real/persona-hub\n"
            "WEBCLI_PERSONA_PG_DIR=/real/persona-pg\n"
            "WEBCLI_PERSONA_HUB_URL=http://real-hub:18660\n"
        )
        other_home = self.root / "other-home"
        other_home.mkdir()
        with patch.dict(os.environ, {"WEBCLI_PERSONA_HOME": str(other_home)}, clear=True):
            cfg = self.pd.load_config(str(env_path))
        self.assertTrue(cfg["isolated"])
        self.assertEqual(cfg["hub_cmd"], "")
        self.assertEqual(cfg["hub_dir"], "")
        self.assertEqual(cfg["pg_dir"], "")
        self.assertEqual(cfg["hub_url"], "")

    def test_diagnose_redacts_secrets_and_meta_advertises_flag(self):
        meta = json.loads(self.fetch("/api/meta").body)
        self.assertTrue(meta["persona_diag"])
        with patch.object(self.pd, "_find_local_pids", return_value={"node_pids": [10], "link_pids": [20]}):
            with patch.object(self.pd, "_resolve_hub_target", return_value=None):
                with patch.object(self.pd, "DEFAULT_ENV_FILE", str(self.env_file)):
                    r = self.fetch("/api/persona/diagnose")
        self.assertEqual(r.code, 200)
        self.assertNotIn(b"super-secret-link-token", r.body)
        data = json.loads(r.body)
        self.assertTrue(data["ok"])
        self.assertIn("verdict", data)
        self.assertEqual(len(data["layers"]), 4)
        self.assertIn("summary_text", data)
        self.assertTrue(any("飞书 /agent" in w for w in data["verdict"]["warnings"]))

    def test_hub_action_validation_and_tools_dispatch(self):
        # Mock adapter script
        ctl = self.root / "mock-hub-ctl"
        ctl.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1] == 'status':\n"
            "    print(json.dumps({'ok': True, 'service': {'status': 'Running', 'ready_replicas': 1}, 'pods': [{'name': 'pod-a', 'status': 'Running', 'node': 'n1'}], 'events': [], 'capabilities': {'restart_pod': True}}))\n"
            "elif sys.argv[1] == 'restart-pod':\n"
            "    pod = sys.argv[3] if len(sys.argv) > 3 else 'pod-a'\n"
            "    print(json.dumps({'ok': True, 'pod': pod, 'status': 'Terminating', 'message': 'restarting'}))\n"
        )
        ctl.chmod(0o755)
        self.env_file.write_text(
            f"WEBCLI_PERSONA_HOME={self.home}\n"
            f"WEBCLI_PERSONA_HUB_DIR={self.hub_dir}\n"
            f"WEBCLI_PERSONA_PG_DIR={self.pg_dir}\n"
            f"WEBCLI_PERSONA_HUB_CMD={ctl}\n"
        )
        with patch.object(self.pd, "DEFAULT_ENV_FILE", str(self.env_file)):
            # Unconfirmed restart -> 400
            r = self.fetch("/api/persona/hub-action", method="POST",
                           headers={"Content-Type": "application/json"},
                           body=json.dumps({"action": "restart-pod", "pod": "pod-a", "confirmed": False}))
            self.assertEqual(r.code, 400)
            # Bad pod name -> 400
            r = self.fetch("/api/persona/hub-action", method="POST",
                           headers={"Content-Type": "application/json"},
                           body=json.dumps({"action": "restart-pod", "pod": "bad;pod", "confirmed": True}))
            self.assertEqual(r.code, 400)
            # Unknown action -> 400
            r = self.fetch("/api/persona/hub-action", method="POST",
                           headers={"Content-Type": "application/json"},
                           body=json.dumps({"action": "delete-service", "confirmed": True}))
            self.assertEqual(r.code, 400)
            # Valid confirmed restart -> 200
            r = self.fetch("/api/persona/hub-action", method="POST",
                           headers={"Content-Type": "application/json"},
                           body=json.dumps({"action": "restart-pod", "pod": "pod-a", "confirmed": True}))
            self.assertEqual(r.code, 200)
            self.assertEqual(json.loads(r.body)["pod"], "pod-a")

            # tools.py zero-restart dispatch paths
            with patch.dict(os.environ, {"WEBCLI_PERSONA_HOME": str(self.home)}, clear=False):
                with patch.object(self.pd, "_find_local_pids", return_value={"node_pids": [1], "link_pids": [2]}):
                    with patch.object(self.pd, "_resolve_hub_target", return_value=None):
                        d_res = self.tools.dispatch({"action": "persona_diagnose"})
                self.assertTrue(d_res["ok"])
                a_res = self.tools.dispatch({"action": "persona_hub_action", "op": "restart-pod", "pod": "pod-a", "confirmed": True})
                self.assertTrue(a_res["ok"])
                self.assertEqual(a_res["pod"], "pod-a")
