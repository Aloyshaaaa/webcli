"""End-to-end Playwright test for webcli's GPFS persistent storage monitor.

Runs against an isolated server.py on port 7799 (never touches live :7788).
Verifies both native WS push mode AND zero-restart tools.py fallback mode.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parents[1]
PORT = 7799
URL = f"http://127.0.0.1:{PORT}/?nogl"
API = f"http://127.0.0.1:{PORT}/api/"
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.gettempdir()) / "webcli-gpfs-shots"
OUT.mkdir(parents=True, exist_ok=True)


def sessions():
    return json.load(urllib.request.urlopen(API + "sessions"))["sessions"]


def run_test():
    res = {}
    errors = []
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = b.new_context(viewport={"width": 1400, "height": 900})
        pg = ctx.new_page()
        pg.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        pg.on("console", lambda m: m.type == "error" and errors.append(f"console: {m.text}"))

        pg.goto(URL, wait_until="domcontentloaded")
        pg.wait_for_selector("#conn.on", timeout=10000)

        # Wait for native GPFS + CPU stats over /ws/events (2 ticks -> IO rate populated)
        pg.wait_for_function("() => webcli.gpfs && webcli.gpfs.io && webcli.gpfs.io.read_bps != null", timeout=20000)
        res["sidebar_gpfs_filled"] = pg.inner_text("#gpfsVal").strip() not in ("", "…")
        res["gpfs_native_received"] = pg.evaluate("() => webcli.gpfsNative === true")

        # Open Resource Monitor dialog and inspect GPFS tiles, sparklines, and process table
        pg.click("#monBtn")
        expect(pg.locator("#monDlg")).to_be_visible()
        expect(pg.locator("#gpfsMount")).not_to_be_empty()
        expect(pg.locator("#gpfsIoHero")).to_contain_text("读")
        expect(pg.locator("#gpfsLoadHero")).to_contain_text("过载指数")
        expect(pg.locator("#gpfsCapSub")).to_contain_text("容量：")
        expect(pg.locator("#gpfsCapSub")).to_contain_text("Inode：")
        expect(pg.locator("#gpfsIoSpark svg")).to_be_visible()
        expect(pg.locator("#gpfsLatSpark svg")).to_be_visible()
        res["gpfs_table_rows"] = pg.locator("#gpfsTable tbody tr").count() > 0

        # Click manual "立即探测延迟" -> runs zero-restart tools.py gpfs full probe cleanly!
        pg.click("#gpfsProbeBtn")
        expect(pg.locator("#gpfsProbeBtn")).to_have_text("立即探测延迟", timeout=15000)
        expect(pg.locator("#gpfsLatSub")).to_contain_text("写+fsync")
        res["manual_probe_ok"] = True
        pg.screenshot(path=str(OUT / "01-gpfs-monitor-dark.png"))

        # Test Light theme screenshot too
        pg.click("#monClose")
        pg.click("#themeBtn")
        pg.click("#monBtn")
        expect(pg.locator("#monDlg")).to_be_visible()
        pg.screenshot(path=str(OUT / "02-gpfs-monitor-light.png"))
        pg.click("#monClose")

        # Verify zero leaked tool sessions
        time.sleep(0.5)
        res["zero_leaked_sessions"] = len(sessions()) == 0
        res["errors"] = errors
        b.close()
    return res


def main():
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", PORT)) == 0:
            raise RuntimeError(f"Test port {PORT} is already in use")

    scratch = tempfile.gettempdir()
    os.makedirs(scratch, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="wgpfs-", dir=scratch) as state_dir:
        log_path = os.path.join(state_dir, "server.log")
        with open(log_path, "w") as log, open(log_path) as output:
            srv = subprocess.Popen(
                ["python3", "-I", str(HERE / "server.py"), "--port", str(PORT)],
                env={**os.environ, "WEBCLI_STATE": os.path.join(state_dir, "state.json")},
                stdout=log, stderr=log, start_new_session=True,
            )
            ready = False
            try:
                for _ in range(40):
                    output.seek(0)
                    if srv.poll() is not None:
                        break
                    if f"webcli listening on http://127.0.0.1:{PORT}/" in output.read():
                        ready = True
                        break
                    time.sleep(0.25)
                if not ready:
                    raise RuntimeError("Isolated test server failed to start")
                res = run_test()
            finally:
                if srv.poll() is None:
                    try:
                        if ready:
                            for s in sessions():
                                urllib.request.urlopen(urllib.request.Request(API + f"sessions/{s['id']}", method="DELETE"))
                            time.sleep(0.8)
                    finally:
                        srv.terminate()
                        srv.wait(10)

    print(json.dumps(res, ensure_ascii=False, indent=2))
    assert not res["errors"], f"Browser errors: {res['errors']}"
    for k, v in res.items():
        if k != "errors":
            assert v is True, f"Check failed: {k}={v!r}"


if __name__ == "__main__":
    main()
