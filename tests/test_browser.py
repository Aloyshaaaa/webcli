"""Unit and integration tests for webcli's remote browser backend."""
import asyncio
import json
import os
import pty
import select
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import tornado.testing
import tornado.websocket

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import browser_desktop  # noqa: E402
import server  # noqa: E402
import tools  # noqa: E402


class BrowserConfigAndHelpersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="webcli-browser-test-")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_dotenv_fallback_parsing(self):
        env_path = self.dir / ".env"
        env_path.write_text(
            "# comment\n"
            "WEBCLI_BROWSER_SOCK=/tmp/example-rfb.sock\n"
            "WEBCLI_BROWSER_TYPE_CMD=\"/usr/local/bin/type tool\"\n"
            "WEBCLI_BROWSER_OPEN_CMD='bash -c \"echo \\\"$1\\\"\" _'\n"
            "export WEBCLI_BROWSER_TITLE=Remote\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {}, clear=True):
            cfg = browser_desktop.load_config(str(env_path))
        self.assertEqual(cfg["sock"], "/tmp/example-rfb.sock")
        self.assertEqual(cfg["type_cmd"], "/usr/local/bin/type tool")
        self.assertEqual(cfg["open_cmd"], 'bash -c "echo \\"$1\\"" _')
        self.assertEqual(cfg["title"], "Remote")

    def test_parse_rfb_endpoint_security(self):
        self.assertEqual(browser_desktop.parse_rfb_endpoint("/run/rfb.sock"), ("unix", "/run/rfb.sock"))
        self.assertEqual(browser_desktop.parse_rfb_endpoint("unix:///run/rfb.sock"), ("unix", "/run/rfb.sock"))
        self.assertEqual(browser_desktop.parse_rfb_endpoint("127.0.0.1:5900"), ("tcp", "127.0.0.1", 5900))
        self.assertEqual(browser_desktop.parse_rfb_endpoint("tcp://localhost:5901"), ("tcp", "localhost", 5901))
        self.assertEqual(browser_desktop.parse_rfb_endpoint("[::1]:5902"), ("tcp", "::1", 5902))

        for bad in (
            "",
            "10.0.0.1:5900",
            "example.com:5900",
            "tcp://0.0.0.0:5900",
            "unix://relative/rfb.sock",
            "127.0.0.1:0",
            "127.0.0.1:99999",
            "127.0.0.1:abc",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(browser_desktop.BrowserError):
                    browser_desktop.parse_rfb_endpoint(bad)

    def test_normalize_url(self):
        self.assertEqual(browser_desktop.normalize_url("example.com"), "https://example.com")
        self.assertEqual(browser_desktop.normalize_url("localhost:8080/a"), "https://localhost:8080/a")
        self.assertEqual(browser_desktop.normalize_url(" http://127.0.0.1:8080/a?b=1 "), "http://127.0.0.1:8080/a?b=1")
        for bad in ("", "   ", "file:///etc/passwd", "javascript:alert(1)", "data:text/html,hi", "ftp://example.com", "https://a b.com", "https://x\n"):
            with self.subTest(bad=bad):
                with self.assertRaises(browser_desktop.BrowserError):
                    browser_desktop.normalize_url(bad)

    def test_status_control_open_and_type_with_fake_scripts(self):
        sock_path = self.dir / "rfb.sock"
        state_flag = self.dir / "running"
        url_log = self.dir / "urls.txt"
        type_log = self.dir / "types.txt"
        ctl = self.dir / "ctl.sh"
        opener = self.dir / "open.sh"
        typer = self.dir / "type.sh"

        ctl.write_text(
            f"""#!/bin/bash
set -e
case "$1" in
  status)
    if [[ -f {state_flag} ]]; then
      echo "desktop running 101"
      echo "browser running 102"
      exit 0
    else
      echo "desktop stopped"
      echo "browser stopped"
      exit 1
    fi
    ;;
  start)
    touch {state_flag}
    python3 -c 'import socket; s=socket.socket(socket.AF_UNIX); s.bind("{sock_path}")' 2>/dev/null || true
    ;;
  stop)
    rm -f {state_flag} {sock_path}
    ;;
  restart|browser-restart)
    touch {state_flag}
    ;;
esac
""",
            encoding="utf-8",
        )
        opener.write_text(f'#!/bin/bash\nprintf "%s\\n" "$1" >> {url_log}\n', encoding="utf-8")
        typer.write_text(f'#!/bin/bash\nprintf "%s\\n" "$1" >> {type_log}\n', encoding="utf-8")
        for p in (ctl, opener, typer):
            p.chmod(0o755)

        env_file = self.dir / ".env"
        env_file.write_text(
            f"WEBCLI_BROWSER_SOCK={sock_path}\n"
            f"WEBCLI_BROWSER_CMD={ctl}\n"
            f"WEBCLI_BROWSER_OPEN_CMD={opener}\n"
            f"WEBCLI_BROWSER_TYPE_CMD={typer}\n",
            encoding="utf-8",
        )

        with patch.dict(os.environ, {}, clear=True):
            st0 = browser_desktop.browser_status(str(env_file))
            self.assertTrue(st0["enabled"])
            self.assertFalse(st0["running"])
            self.assertFalse(st0["sock_ready"])

            st1 = browser_desktop.browser_control("start", str(env_file))
            self.assertTrue(st1["sock_ready"])
            self.assertTrue(st1["running"])
            self.assertTrue(st1["browser_running"])
            self.assertTrue(stat.S_ISSOCK(os.stat(sock_path).st_mode))

            res_url = browser_desktop.browser_open_url("example.org/test", str(env_file))
            self.assertEqual(res_url, {"ok": True, "url": "https://example.org/test"})
            res_type = browser_desktop.browser_type("你好 webcli", str(env_file))
            self.assertTrue(res_type["ok"])

            st2 = browser_desktop.browser_control("stop", str(env_file))
            self.assertFalse(st2["sock_ready"])
            self.assertFalse(st2["running"])

        # Wait briefly for detached opener process to write
        import time
        for _ in range(20):
            if url_log.exists() and url_log.read_text(encoding="utf-8").strip():
                break
            time.sleep(0.05)
        self.assertEqual(url_log.read_text(encoding="utf-8").strip(), "https://example.org/test")
        self.assertEqual(type_log.read_text(encoding="utf-8").strip(), "你好 webcli")

    def test_stale_unix_socket_reported_not_ready_when_desktop_stopped(self):
        sock_path = self.dir / "stale-rfb.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.close()  # Leave stale socket file on disk with no listener

        ctl = self.dir / "stopped-ctl.sh"
        ctl.write_text(
            "#!/bin/bash\n"
            "echo 'desktop stopped'\n"
            "echo 'browser stopped'\n"
            "exit 1\n",
            encoding="utf-8",
        )
        ctl.chmod(0o755)

        env_file = self.dir / ".env"
        env_file.write_text(
            f"WEBCLI_BROWSER_SOCK={sock_path}\n"
            f"WEBCLI_BROWSER_CMD={ctl}\n",
            encoding="utf-8",
        )

        with patch.dict(os.environ, {}, clear=True):
            st = browser_desktop.browser_status(str(env_file))
        self.assertTrue(st["enabled"])
        self.assertFalse(st["sock_ready"])
        self.assertFalse(st["running"])
        self.assertFalse(st["browser_running"])

    def test_unix_socket_listener_check_without_cmd(self):
        stale_sock = self.dir / "stale-nocmd.sock"
        srv_stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv_stale.bind(str(stale_sock))
        srv_stale.close()

        env_stale = self.dir / "stale.env"
        env_stale.write_text(f"WEBCLI_BROWSER_SOCK={stale_sock}\n", encoding="utf-8")
        with patch.dict(os.environ, {}, clear=True):
            st_stale = browser_desktop.browser_status(str(env_stale))
        self.assertFalse(st_stale["sock_ready"])
        self.assertFalse(st_stale["running"])
        self.assertFalse(st_stale["browser_running"])

        fail_ctl = self.dir / "fail-ctl.sh"
        fail_ctl.write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
        fail_ctl.chmod(0o755)
        env_fail = self.dir / "fail.env"
        env_fail.write_text(
            f"WEBCLI_BROWSER_SOCK={stale_sock}\nWEBCLI_BROWSER_CMD={fail_ctl}\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {}, clear=True):
            st_fail = browser_desktop.browser_status(str(env_fail))
        self.assertFalse(st_fail["sock_ready"])
        self.assertFalse(st_fail["running"])

        live_sock = self.dir / "live-nocmd.sock"
        srv_live = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv_live.bind(str(live_sock))
            srv_live.listen(1)
            env_live = self.dir / "live.env"
            env_live.write_text(f"WEBCLI_BROWSER_SOCK={live_sock}\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                st_live = browser_desktop.browser_status(str(env_live))
            self.assertTrue(st_live["sock_ready"])
            self.assertTrue(st_live["running"])
            self.assertTrue(st_live["browser_running"])
        finally:
            srv_live.close()

    def test_tools_dispatch_browser_actions(self):
        with patch.object(browser_desktop, "browser_status", return_value={"ok": True, "enabled": True, "running": False}):
            res = tools.dispatch({"action": "browser_status"})
            self.assertTrue(res["ok"])
            self.assertTrue(res["enabled"])
        with patch.object(browser_desktop, "browser_open_url", side_effect=browser_desktop.BrowserError("bad url", 400)):
            with self.assertRaises(tools.ToolError):
                tools.dispatch({"action": "browser_open_url", "url": "file:///x"})


class PtyRfbBridgeTest(unittest.TestCase):
    def test_pty_bridge_binary_roundtrip_and_error(self):
        with tempfile.TemporaryDirectory(prefix="webcli-rfb-pty-") as tmp:
            sock_path = os.path.join(tmp, "rfb.sock")
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(1)

            received = bytearray()

            def server_thread():
                conn, _ = srv.accept()
                try:
                    # Send initial RFB banner containing arbitrary bytes after newline
                    conn.sendall(b"RFB 003.008\n")
                    expected_len = 256 * 512  # 128 KiB containing all 256 byte values
                    while len(received) < expected_len:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        received.extend(chunk)
                    # Echo back inverted bytes
                    out = bytes(b ^ 0xFF for b in received)
                    conn.sendall(out)
                finally:
                    conn.close()
                    srv.close()

            th = threading.Thread(target=server_thread, daemon=True)
            th.start()

            env = dict(os.environ)
            env["WEBCLI_BROWSER_SOCK"] = sock_path
            pid, mfd = pty.fork()
            if pid == 0:
                os.execvpe(
                    sys.executable,
                    [sys.executable, "-I", str(HERE / "tools.py"), "--browser-bridge"],
                    env,
                )

            try:
                buf = bytearray()
                while browser_desktop.RFB_READY_MARKER not in buf:
                    r, _, _ = select.select([mfd], [], [], 5.0)
                    self.assertTrue(r, "timed out waiting for RFB ready marker")
                    chunk = os.read(mfd, 65536)
                    self.assertTrue(chunk, "bridge exited before ready marker")
                    buf.extend(chunk)

                idx = buf.index(browser_desktop.RFB_READY_MARKER)
                stream = bytearray(buf[idx + len(browser_desktop.RFB_READY_MARKER):])

                banner = b"RFB 003.008\n"
                while len(stream) < len(banner):
                    r, _, _ = select.select([mfd], [], [], 5.0)
                    self.assertTrue(r, "timed out waiting for RFB banner")
                    stream.extend(os.read(mfd, 65536))
                self.assertEqual(bytes(stream[:len(banner)]), banner)
                del stream[:len(banner)]

                payload = bytes(range(256)) * 512  # 128 KiB
                for off in range(0, len(payload), 2048):
                    os.write(mfd, payload[off:off + 2048])

                while len(stream) < len(payload):
                    r, _, _ = select.select([mfd], [], [], 5.0)
                    self.assertTrue(r, f"timed out reading echoed payload ({len(stream)}/{len(payload)})")
                    chunk = os.read(mfd, 65536)
                    if not chunk:
                        break
                    stream.extend(chunk)

                self.assertEqual(bytes(received), payload)
                self.assertEqual(bytes(stream), bytes(b ^ 0xFF for b in payload))
            finally:
                os.close(mfd)
                os.waitpid(pid, 0)
                th.join(timeout=2)

            # Error path when socket is missing
            bad_env = dict(os.environ)
            bad_env["WEBCLI_BROWSER_SOCK"] = os.path.join(tmp, "missing.sock")
            pid, mfd = pty.fork()
            if pid == 0:
                os.execvpe(
                    sys.executable,
                    [sys.executable, "-I", str(HERE / "tools.py"), "--browser-bridge"],
                    bad_env,
                )
            try:
                err_buf = bytearray()
                while b"\n" not in err_buf:
                    r, _, _ = select.select([mfd], [], [], 5.0)
                    if not r:
                        break
                    chunk = os.read(mfd, 4096)
                    if not chunk:
                        break
                    err_buf.extend(chunk)
                self.assertIn(browser_desktop.RFB_ERR_PREFIX, err_buf)
            finally:
                os.close(mfd)
                os.waitpid(pid, 0)


class ServerBrowserHandlersTest(tornado.testing.AsyncHTTPTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="webcli-browser-srv-")
        self.sock_path = os.path.join(self.tmp.name, "rfb.sock")
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(self.sock_path)
        self.srv.listen(2)
        self.stop_evt = threading.Event()

        def echo_loop():
            self.srv.settimeout(0.2)
            while not self.stop_evt.is_set():
                try:
                    conn, _ = self.srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    conn.sendall(b"RFB 003.008\n")
                    data = conn.recv(4096)
                    if data:
                        conn.sendall(data[::-1])
                finally:
                    conn.close()

        self.th = threading.Thread(target=echo_loop, daemon=True)
        self.th.start()
        self.env_patch = patch.dict(os.environ, {
            "WEBCLI_BROWSER_SOCK": self.sock_path,
            "WEBCLI_BROWSER_CMD": "",
            "WEBCLI_BROWSER_OPEN_CMD": "",
            "WEBCLI_BROWSER_TYPE_CMD": "",
        })
        self.env_patch.start()
        server.Hub.state = server.State()
        super().setUp()

    def tearDown(self):
        super().tearDown()
        self.env_patch.stop()
        self.stop_evt.set()
        try:
            self.srv.close()
        except OSError:
            pass
        self.th.join(timeout=2)
        self.tmp.cleanup()

    def get_app(self):
        return server.make_app()

    def test_meta_and_status_handlers(self):
        meta_resp = self.fetch("/api/meta")
        self.assertEqual(meta_resp.code, 200)
        meta = json.loads(meta_resp.body)
        self.assertTrue(meta["browser"]["enabled"])
        self.assertEqual(meta["browser"]["ws_path"], "ws/browser")

        st_resp = self.fetch("/api/browser/status")
        self.assertEqual(st_resp.code, 200)
        st = json.loads(st_resp.body)
        self.assertTrue(st["sock_ready"])
        self.assertTrue(st["running"])

        bad_resp = self.fetch(
            "/api/browser/action",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"action": "rm_rf"}),
        )
        self.assertEqual(bad_resp.code, 400)

    @tornado.testing.gen_test
    async def test_ws_browser_binary_roundtrip(self):
        url = self.get_url("/ws/browser").replace("http://", "ws://")
        ws = await tornado.websocket.websocket_connect(url)
        try:
            banner = await ws.read_message()
            self.assertEqual(banner, b"RFB 003.008\n")
            payload = bytes(range(256))
            await ws.write_message(payload, binary=True)
            echoed = await ws.read_message()
            self.assertEqual(echoed, payload[::-1])
        finally:
            ws.close()


class WechatProfileTest(tornado.testing.AsyncHTTPTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="webcli-wechat-test-")
        self.dir = Path(self.tmp.name)
        self.sock_path = str(self.dir / "wechat-rfb.sock")
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(self.sock_path)
        self.srv.listen(2)
        self.stop_evt = threading.Event()

        def echo_loop():
            self.srv.settimeout(0.2)
            while not self.stop_evt.is_set():
                try:
                    conn, _ = self.srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    conn.sendall(b"RFB 003.008\n")
                    data = conn.recv(4096)
                    if data:
                        conn.sendall(data[::-1])
                finally:
                    conn.close()

        self.th = threading.Thread(target=echo_loop, daemon=True)
        self.th.start()

        self.log_file = self.dir / "ctl.log"
        self.ctl = self.dir / "wechat-ctl"
        self.ctl.write_text(
            "#!/usr/bin/env python3\n"
            "import pathlib, sys\n"
            f"log = pathlib.Path({str(self.log_file)!r})\n"
            "arg = sys.argv[1] if len(sys.argv) > 1 else 'status'\n"
            "with log.open('a', encoding='utf-8') as f:\n"
            "    f.write(arg + '\\n')\n"
            "if arg == 'status':\n"
            "    print('desktop running 101')\n"
            "    print('dbus running 102')\n"
            "    print('wm running 103')\n"
            "    print('app running 104')\n"
            "elif arg in ('start', 'stop', 'restart', 'app-restart'):\n"
            "    print('ok')\n"
            "else:\n"
            "    sys.exit(2)\n",
            encoding="utf-8",
        )
        self.ctl.chmod(0o755)

        self.typer = self.dir / "wechat-type"
        self.typer.write_text(
            "#!/usr/bin/env python3\n"
            "import pathlib, sys\n"
            f"log = pathlib.Path({str(self.log_file)!r})\n"
            "with log.open('a', encoding='utf-8') as f:\n"
            "    f.write('type:' + sys.argv[1] + '\\n')\n",
            encoding="utf-8",
        )
        self.typer.chmod(0o755)

        self.env_patch = patch.dict(os.environ, {
            "WEBCLI_WECHAT_SOCK": self.sock_path,
            "WEBCLI_WECHAT_CMD": str(self.ctl),
            "WEBCLI_WECHAT_TYPE_CMD": str(self.typer),
            "WEBCLI_WECHAT_OPEN_CMD": "/bin/true",
            "WEBCLI_WECHAT_TITLE": "微信测试",
        })
        self.env_patch.start()
        server.Hub.state = server.State()
        super().setUp()

    def tearDown(self):
        super().tearDown()
        self.env_patch.stop()
        self.stop_evt.set()
        try:
            self.srv.close()
        except OSError:
            pass
        self.th.join(timeout=2)
        self.tmp.cleanup()

    def get_app(self):
        return server.make_app()

    def test_wechat_profile_helpers_and_tools_dispatch(self):
        cfg = browser_desktop.load_config(profile="wechat")
        self.assertEqual(cfg["profile"], "wechat")
        self.assertEqual(cfg["open_cmd"], "")
        self.assertEqual(cfg["title"], "微信测试")

        meta = browser_desktop.browser_meta(profile="wechat")
        self.assertTrue(meta["enabled"])
        self.assertEqual(meta["ws_path"], "ws/wechat")
        self.assertEqual(meta["restart_op"], "app-restart")
        self.assertFalse(meta["can_open_url"])
        self.assertTrue(meta["can_type"])

        st = browser_desktop.browser_status(profile="wechat")
        self.assertTrue(st["sock_ready"])
        self.assertTrue(st["running"])
        self.assertTrue(st["app_running"])
        self.assertEqual(st["components"]["app"], {"running": True, "pid": 104})

        ctl_res = browser_desktop.browser_control("app-restart", profile="wechat")
        self.assertEqual(ctl_res["action"], "app-restart")
        type_res = browser_desktop.browser_type("你好微信", profile="wechat")
        self.assertTrue(type_res["ok"])

        self.assertTrue(tools.dispatch({"action": "wechat_status"})["app_running"])
        self.assertEqual(tools.dispatch({"action": "wechat_start"})["action"], "start")
        self.assertEqual(tools.dispatch({"action": "wechat_stop"})["action"], "stop")
        self.assertEqual(tools.dispatch({"action": "wechat_restart_app"})["action"], "app-restart")
        self.assertTrue(tools.dispatch({"action": "wechat_type", "text": "测试文本"})["ok"])

        lines = self.log_file.read_text(encoding="utf-8").splitlines()
        self.assertIn("app-restart", lines)
        self.assertIn("type:你好微信", lines)
        self.assertIn("type:测试文本", lines)

    def test_wechat_http_handlers(self):
        meta = json.loads(self.fetch("/api/meta").body)
        self.assertTrue(meta["wechat"]["enabled"])
        self.assertEqual(meta["wechat"]["ws_path"], "ws/wechat")
        self.assertFalse(meta["wechat"]["can_open_url"])

        st = json.loads(self.fetch("/api/wechat/status").body)
        self.assertTrue(st["sock_ready"])
        self.assertTrue(st["app_running"])

        r_restart = self.fetch(
            "/api/wechat/action",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"action": "app-restart"}),
        )
        self.assertEqual(r_restart.code, 200)
        self.assertEqual(json.loads(r_restart.body)["action"], "app-restart")

        r_type = self.fetch(
            "/api/wechat/action",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"action": "type", "text": "嗨"}),
        )
        self.assertEqual(r_type.code, 200)

        r_open = self.fetch(
            "/api/wechat/action",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"action": "open_url", "url": "https://example.com"}),
        )
        self.assertEqual(r_open.code, 400)

    @tornado.testing.gen_test
    async def test_ws_wechat_binary_roundtrip(self):
        url = self.get_url("/ws/wechat").replace("http://", "ws://")
        ws = await tornado.websocket.websocket_connect(url)
        try:
            banner = await ws.read_message()
            self.assertEqual(banner, b"RFB 003.008\n")
            payload = bytes(range(256))
            await ws.write_message(payload, binary=True)
            echoed = await ws.read_message()
            self.assertEqual(echoed, payload[::-1])
        finally:
            ws.close()


if __name__ == "__main__":
    unittest.main()
