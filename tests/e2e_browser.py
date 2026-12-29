"""Isolated end-to-end Playwright test for webcli's remote browser (noVNC) integration.

Runs an isolated server.py on port 7799 with a mock RFB server (using real TigerVNC
when --live-sock is passed) so it never touches the live :7788 server or sessions.
"""
import argparse
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parents[1]
PORT = 7799
URL = f"http://127.0.0.1:{PORT}/?nogl"
BROWSER_URL = f"http://127.0.0.1:{PORT}/browser.html"


class MockRfbServer:
    """Minimal RFB 3.8 server (SecurityType None, 320x200 solid blue/orange image)."""

    def __init__(self, sock_path: str):
        self.sock_path = sock_path
        self.width = 320
        self.height = 200
        self.stop_evt = threading.Event()
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(sock_path)
        self.srv.listen(4)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _recv_exact(self, conn, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _serve(self):
        self.srv.settimeout(0.2)
        while not self.stop_evt.is_set():
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            conn.settimeout(10.0)
            conn.sendall(b"RFB 003.008\n")
            if not self._recv_exact(conn, 12):
                return
            conn.sendall(b"\x01\x01")  # 1 security type: None (1)
            if not self._recv_exact(conn, 1):
                return
            conn.sendall(struct.pack("!I", 0))  # SecurityResult: OK
            if not self._recv_exact(conn, 1):  # ClientInit (shared)
                return
            name = b"MockDesktop"
            pixel_fmt = struct.pack("!BBBBHHHBBBxxx", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
            conn.sendall(struct.pack("!HH", self.width, self.height) + pixel_fmt + struct.pack("!I", len(name)) + name)

            # Build one raw 32bpp gradient frame (RGBX little-endian: B, G, R, 0)
            raw = bytearray(self.width * self.height * 4)
            i = 0
            for y in range(self.height):
                for x in range(self.width):
                    raw[i] = 0x30 + (x * 160 // self.width)
                    raw[i + 1] = 0x60 + (y * 120 // self.height)
                    raw[i + 2] = 0xD9
                    raw[i + 3] = 0
                    i += 4
            fb_update = struct.pack("!BxH", 0, 1) + struct.pack("!HHHHi", 0, 0, self.width, self.height, 0) + bytes(raw)

            while not self.stop_evt.is_set():
                hdr = self._recv_exact(conn, 1)
                if not hdr:
                    break
                msg_type = hdr[0]
                if msg_type == 0:  # SetPixelFormat
                    self._recv_exact(conn, 19)
                elif msg_type == 2:  # SetEncodings
                    p = self._recv_exact(conn, 3)
                    if not p:
                        break
                    count = struct.unpack("!xH", p)[0]
                    self._recv_exact(conn, count * 4)
                elif msg_type == 3:  # FramebufferUpdateRequest
                    self._recv_exact(conn, 9)
                    conn.sendall(fb_update)
                elif msg_type == 4:  # KeyEvent
                    self._recv_exact(conn, 7)
                elif msg_type == 5:  # PointerEvent
                    self._recv_exact(conn, 5)
                elif msg_type == 6:  # ClientCutText
                    p = self._recv_exact(conn, 7)
                    if not p:
                        break
                    length = struct.unpack("!3xI", p)[0]
                    self._recv_exact(conn, length)
                elif msg_type == 251:  # SetDesktopSize
                    p = self._recv_exact(conn, 7)
                    if not p:
                        break
                    num_screens = p[5]
                    self._recv_exact(conn, num_screens * 16)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self.stop_evt.set()
        try:
            self.srv.close()
        except OSError:
            pass
        self.thread.join(timeout=2)


def run_e2e(sock_path: str, ctl_path: str, open_path: str, type_path: str):
    with tempfile.TemporaryDirectory(prefix="webcli-e2e-browser-") as tmp:
        state_file = os.path.join(tmp, "state.json")
        env = dict(os.environ)
        env.update({
            "WEBCLI_STATE": state_file,
            "WEBCLI_ROOT": tmp,
            "WEBCLI_HOME": tmp,
            "WEBCLI_BROWSER_SOCK": sock_path,
            "WEBCLI_BROWSER_CMD": ctl_path,
            "WEBCLI_BROWSER_OPEN_CMD": open_path,
            "WEBCLI_BROWSER_TYPE_CMD": type_path,
        })
        proc = subprocess.Popen(
            [sys.executable, "-I", str(HERE / "server.py"), "--host", "127.0.0.1", "--port", str(PORT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(40):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/meta", timeout=1)
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("isolated server failed to start")

            errors = []
            with sync_playwright() as p:
                launch_kwargs = {"headless": True, "args": ["--no-sandbox"]}
                chrome_bin = os.environ.get("WEBCLI_CHROME_BIN", "")
                if chrome_bin and os.path.isfile(chrome_bin):
                    launch_kwargs["executable_path"] = chrome_bin
                browser = p.chromium.launch(**launch_kwargs)
                ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                page = ctx.new_page()
                page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
                page.on("console", lambda m: m.type == "error" and errors.append(f"console: {m.text}"))

                page.goto(URL, wait_until="domcontentloaded")
                page.wait_for_selector("#conn.on", timeout=10000)
                expect(page.locator("#browserSideEntry")).to_be_visible(timeout=10000)

                # Start a Shell session so we can confirm switching back works smoothly
                page.click(".folder:has(.k-shell) .add")
                page.wait_for_selector("#newDlg[open]")
                page.fill("#cwdInput", tmp)
                page.click("#createBtn")
                page.wait_for_function("() => !document.querySelector('#newDlg').open")
                expect(page.locator("#browserBtn")).to_be_visible(timeout=5000)

                # Open embedded browser view
                page.click("#browserSideEntry")
                expect(page.locator("#browserView")).to_be_visible()
                expect(page.locator("#browserViewMeta")).to_contain_text("已连接", timeout=10000)
                expect(page.locator("#browserOverlay")).to_be_hidden(timeout=10000)

                canvas_info = page.evaluate("""() => {
                  const c = document.querySelector('#browserScreen canvas');
                  if (!c) return null;
                  const ctx = c.getContext('2d');
                  const d = ctx.getImageData(0, 0, Math.min(20, c.width), Math.min(20, c.height)).data;
                  let nonZero = 0;
                  for (let i = 0; i < d.length; i += 4) {
                    if (d[i] || d[i+1] || d[i+2]) nonZero++;
                  }
                  return { w: c.width, h: c.height, nonZero };
                }""")
                assert canvas_info and canvas_info["w"] > 0 and canvas_info["h"] > 0 and canvas_info["nonZero"] > 0, f"bad canvas: {canvas_info}"

                # Test URL open + Chinese text bar
                page.fill("#browserUrlInput", "https://example.com")
                page.click("#browserUrlForm button[type=submit]")
                expect(page.locator("#toast")).to_contain_text("已在远程浏览器中打开", timeout=5000)

                page.click("#browserTextBtn")
                expect(page.locator("#browserTextBar")).to_be_visible()
                page.fill("#browserTextInput", "你好世界")
                page.click("#browserTextForm button[type=submit]")
                expect(page.locator("#toast")).to_contain_text("文本已发送", timeout=5000)

                # Switch back to terminal and confirm shell is still alive
                page.click("#browserBackBtn")
                expect(page.locator("#browserView")).to_be_hidden()
                expect(page.locator("#terms")).to_be_visible()
                sessions = [
                    s for s in json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions"))["sessions"]
                    if not s["name"].startswith("__webcli_tool_")
                ]
                assert len(sessions) == 1 and sessions[0]["alive"], f"unexpected sessions: {sessions}"

                # Test standalone browser.html page
                page2 = ctx.new_page()
                page2.on("pageerror", lambda e: errors.append(f"standalone pageerror: {e}"))
                page2.on("console", lambda m: m.type == "error" and errors.append(f"standalone console: {m.text}"))
                page2.goto(BROWSER_URL, wait_until="domcontentloaded")
                expect(page2.locator("#browserViewMeta")).to_contain_text("已连接", timeout=10000)
                expect(page2.locator("#browserOverlay")).to_be_hidden(timeout=10000)
                c2 = page2.evaluate("() => { const c = document.querySelector('#browserScreen canvas'); return c ? [c.width, c.height] : null; }")
                assert c2 and c2[0] > 0 and c2[1] > 0, f"bad standalone canvas: {c2}"
                page2.close()
                browser.close()

            assert not errors, "browser errors: " + "; ".join(errors)
            print(json.dumps({"ok": True, "canvas": canvas_info, "standalone_canvas": c2}))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live-sock", default="", help="Optional existing RFB Unix socket to verify against")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory(prefix="webcli-e2e-mock-") as tmp:
        mock_srv = None
        sock_path = args.live_sock
        if not sock_path:
            sock_path = os.path.join(tmp, "rfb.sock")
            mock_srv = MockRfbServer(sock_path)
        ctl = Path(tmp) / "ctl.sh"
        opener = Path(tmp) / "open.sh"
        typer = Path(tmp) / "type.sh"
        ctl.write_text("#!/bin/bash\n[ \"$1\" = status ] && echo 'desktop running 1' && echo 'browser running 2'\nexit 0\n", encoding="utf-8")
        opener.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
        typer.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
        for p in (ctl, opener, typer):
            p.chmod(0o755)
        try:
            run_e2e(sock_path, str(ctl), str(opener), str(typer))
        finally:
            if mock_srv:
                mock_srv.close()


if __name__ == "__main__":
    main()
