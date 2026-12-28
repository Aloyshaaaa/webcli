"""End-to-end Playwright test for webcli's Open File and Compile PDF features.

Runs against an isolated server.py on port 7799 (never touches the live :7788 server).
Uses full Chrome (--headless=new) when available to verify the real inline PDF viewer.
"""
import json
import os
import shutil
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
CHROME = os.environ.get("WEBCLI_CHROME_BIN", "")
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.gettempdir()) / "webcli-tools-shots"
OUT.mkdir(parents=True, exist_ok=True)


def sessions():
    return json.load(urllib.request.urlopen(API + "sessions"))["sessions"]


def run_test(work_dir: Path):
    res = {}
    errors = []
    with sync_playwright() as p:
        launch_kwargs = {"args": ["--no-sandbox"]}
        if os.environ.get("WEBCLI_FULL_CHROME") and os.path.isfile(CHROME):
            launch_kwargs["executable_path"] = CHROME
            launch_kwargs["args"] = ["--no-sandbox", "--headless=new"]
        b = p.chromium.launch(headless=True, **launch_kwargs)
        ctx = b.new_context(viewport={"width": 1400, "height": 880})
        pg = ctx.new_page()
        pg.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        pg.on("console", lambda m: m.type == "error" and errors.append(f"console: {m.text}"))

        pg.goto(URL, wait_until="domcontentloaded")
        pg.wait_for_selector("#conn.on", timeout=10000)

        # Start a Shell session in work_dir so top bar buttons + "插入路径" / "发给当前会话" are active
        pg.click(".folder:has(.k-shell) .add")
        pg.wait_for_selector("#newDlg[open]")
        pg.fill("#cwdInput", str(work_dir))
        pg.click("#createBtn")
        pg.wait_for_function("() => !document.querySelector('#newDlg').open")
        time.sleep(1.0)
        base_sessions = len(sessions())
        res["shell_started"] = base_sessions == 1

        # 1) Open File dialog via top bar button
        pg.click("#filesBtn")
        expect(pg.locator("#filesDlg")).to_be_visible()
        expect(pg.locator("#filesList .file-row")).to_have_count(4, timeout=10000)  # sub, main.tex, notes.md, shot.png
        res["files_listed"] = True

        # Select text file -> preview text
        pg.locator("#filesList .file-row", has_text="main.tex").click()
        expect(pg.locator("#filesText")).to_contain_text("\\documentclass{article}", timeout=10000)
        expect(pg.locator("#filesCompileBtn")).to_be_visible()
        pg.screenshot(path=str(OUT / "01-files-tex.png"))
        res["files_preview_tex"] = True

        # Select image file -> preview image with naturalWidth > 0
        pg.locator("#filesList .file-row", has_text="shot.png").click()
        expect(pg.locator("#filesImgWrap")).to_be_visible(timeout=10000)
        pg.wait_for_function("() => document.querySelector('#filesImg').naturalWidth > 0", timeout=10000)
        res["files_preview_img"] = True

        # Recursive search in subdirs
        pg.fill("#filesFilter", "deep")
        pg.click("#filesSearchBtn")
        expect(pg.locator("#filesList .file-row", has_text="deep.txt")).to_be_visible(timeout=10000)
        pg.locator("#filesList .file-row", has_text="deep.txt").click()
        expect(pg.locator("#filesText")).to_contain_text("deep nested content", timeout=10000)
        pg.click("#filesExitSearch")
        expect(pg.locator("#filesList .file-row", has_text="main.tex")).to_be_visible(timeout=10000)
        res["files_recursive_search"] = True

        # Direct jump to file path via address bar
        pg.fill("#filesPathInput", str(work_dir / "notes.md"))
        pg.locator("#filesJumpForm button[type=submit]").click()
        expect(pg.locator("#filesText")).to_contain_text("中文 Markdown 测试", timeout=10000)
        res["files_direct_jump"] = True

        # 2) Click "编译 PDF" from File Browser on main.tex -> compiles LaTeX and previews PDF
        pg.locator("#filesList .file-row", has_text="main.tex").click()
        expect(pg.locator("#filesCompileBtn")).to_be_visible()
        pg.click("#filesCompileBtn")
        expect(pg.locator("#pdfDlg")).to_be_visible()
        expect(pg.locator("#pdfStatus")).to_contain_text("编译成功", timeout=45000)
        expect(pg.locator("#pdfFrame")).to_be_visible(timeout=10000)
        frame_src = pg.locator("#pdfFrame").get_attribute("src") or ""
        res["latex_compile_ok"] = frame_src.startswith("blob:") and (work_dir / "main.pdf").is_file()
        time.sleep(1.5)  # let Chrome PDF viewer render
        pg.screenshot(path=str(OUT / "02-pdf-latex.png"))

        # Edit main.tex and click "重新编译" -> verify blob URL refreshes and PDF updates
        old_size = (work_dir / "main.pdf").stat().st_size
        (work_dir / "main.tex").write_text(
            "\\documentclass{article}\n\\begin{document}\n"
            "Updated Round 2! " + ("Extra paragraph text to verify recompile. " * 25) + "\n"
            "\\end{document}\n",
            encoding="utf-8",
        )
        pg.click("#pdfRecompileBtn")
        expect(pg.locator("#pdfStatus")).to_contain_text("编译成功", timeout=45000)
        new_src = pg.locator("#pdfFrame").get_attribute("src") or ""
        new_size = (work_dir / "main.pdf").stat().st_size
        res["latex_recompile_refreshed"] = new_src.startswith("blob:") and new_src != frame_src and new_size != old_size

        # 3) Compile Markdown -> PDF via Chromium
        pg.fill("#pdfSource", str(work_dir / "notes.md"))
        pg.click("#pdfRunBtn")
        expect(pg.locator("#pdfStatus")).to_contain_text("编译成功", timeout=30000)
        expect(pg.locator("#pdfFrame")).to_be_visible(timeout=10000)
        res["markdown_compile_ok"] = (work_dir / "notes.pdf").is_file()
        time.sleep(1.0)
        pg.screenshot(path=str(OUT / "03-pdf-markdown.png"))

        # 4) Broken LaTeX -> shows error banner & "发给当前会话" button
        (work_dir / "broken.tex").write_text(
            "\\documentclass{article}\n\\begin{document}\n\\nonexistentcmdxyz\n\\end{document}\n",
            encoding="utf-8",
        )
        pg.fill("#pdfSource", str(work_dir / "broken.tex"))
        pg.click("#pdfRunBtn")
        expect(pg.locator("#pdfStatus")).to_contain_text("编译失败", timeout=30000)
        expect(pg.locator("#pdfError")).not_to_be_empty()
        expect(pg.locator("#pdfSendErrBtn")).to_be_visible()
        pg.screenshot(path=str(OUT / "04-pdf-error.png"))
        res["latex_error_handled"] = True

        # Close PDF dialog, open File Browser to preview generated main.pdf inline!
        pg.click("#pdfClose")
        expect(pg.locator("#pdfDlg")).to_be_hidden()
        pg.keyboard.press("Alt+o")
        expect(pg.locator("#filesDlg")).to_be_visible()
        pg.locator("#filesList .file-row", has_text="main.pdf").click()
        expect(pg.locator("#filesPdfFrame")).to_be_visible(timeout=10000)
        time.sleep(1.2)
        pg.screenshot(path=str(OUT / "05-files-pdf-preview.png"))
        res["files_preview_pdf"] = (pg.locator("#filesPdfFrame").get_attribute("src") or "").startswith("blob:")
        pg.click("#filesClose")
        expect(pg.locator("#filesDlg")).to_be_hidden()

        # 5) Check Alt+P shortcut and mobile layout
        pg.set_viewport_size({"width": 390, "height": 844})
        pg.keyboard.press("Alt+p")
        expect(pg.locator("#pdfDlg")).to_be_visible()
        box = pg.locator("#pdfDlg").bounding_box()
        res["mobile_fits"] = box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 391
        pg.screenshot(path=str(OUT / "06-pdf-mobile.png"))
        pg.click("#pdfClose")

        # 6) Ensure zero leaked internal helper sessions and zero sidebar pollution!
        time.sleep(0.5)
        live = sessions()
        res["zero_leaked_sessions"] = len(live) == base_sessions
        res["sidebar_clean"] = pg.locator("li.sess", has_text="__webcli_tool_").count() == 0
        res["errors"] = errors
        b.close()
    return res


def main():
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", PORT)) == 0:
            raise RuntimeError(f"Test port {PORT} is already in use")

    scratch = tempfile.gettempdir()
    os.makedirs(scratch, exist_ok=True)
    # Non-hidden temporary fixture dir under webcli/uploads so /api/file can serve it
    work_dir = Path(tempfile.mkdtemp(prefix="e2e-tools-", dir=str(HERE / "uploads")))
    try:
        (work_dir / "sub").mkdir()
        (work_dir / "sub" / "deep.txt").write_text("deep nested content\nline 2\n", encoding="utf-8")
        (work_dir / "main.tex").write_text(
            "\\documentclass{article}\n\\begin{document}\nHello WebCLI PDF Compiler! $a^2 + b^2 = c^2$.\n\\end{document}\n",
            encoding="utf-8",
        )
        (work_dir / "notes.md").write_text(
            "# 中文 Markdown 测试\n\n这是一个表格测试：\n\n| 项目 | 结果 |\n|---|---|\n| 编译 | 成功 |\n",
            encoding="utf-8",
        )
        shutil.copy2(HERE / "uploads" / "test" / "shot.png", work_dir / "shot.png")

        with tempfile.TemporaryDirectory(prefix="wtools-", dir=scratch) as state_dir:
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
                    res = run_test(work_dir)
                finally:
                    if srv.poll() is None:
                        try:
                            if ready:
                                for s in sessions():
                                    urllib.request.urlopen(urllib.request.Request(API + f"sessions/{s['id']}", method="DELETE"))
                                time.sleep(1.0)
                        finally:
                            srv.terminate()
                            srv.wait(10)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    print(json.dumps(res, ensure_ascii=False, indent=2))
    assert not res["errors"], f"Browser errors: {res['errors']}"
    for k, v in res.items():
        if k != "errors":
            assert v is True, f"Check failed: {k}={v!r}"


if __name__ == "__main__":
    main()
