"""End-to-end Playwright test for webcli's local Overleaf IDE (/overleaf.html).

Runs against an isolated server.py on port 7799 (never touches live :7788).
Covers: project load, multi-file tree, outline, CodeMirror editing & save-to-compile,
PDF.js multi-page rendering, bidirectional SyncTeX (forward + inverse), external edit
auto-sync & conflict banner, compile error diagnostics, theme toggle, and zero leaked sessions.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parents[1]
PORT = 7799
BASE = f"http://127.0.0.1:{PORT}/"
API = f"http://127.0.0.1:{PORT}/api/"
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.gettempdir()) / "webcli-overleaf-shots"
OUT.mkdir(parents=True, exist_ok=True)


def sessions():
    return json.load(urllib.request.urlopen(API + "sessions"))["sessions"]


def run_test(proj_dir: Path):
    res = {}
    errors = []
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = b.new_context(viewport={"width": 1440, "height": 900})
        pg = ctx.new_page()
        pg.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        pg.on("console", lambda m: m.type == "error" and errors.append(f"console: {m.text}"))

        url = BASE + "overleaf.html?dir=" + urllib.parse.quote(str(proj_dir), safe="")
        pg.goto(url, wait_until="domcontentloaded")
        expect(pg.locator("#projectName")).to_have_text(proj_dir.name, timeout=15000)
        expect(pg.locator("#editorHost")).to_be_visible(timeout=15000)
        expect(pg.locator("#fileTree .ol-node", has_text="main.tex")).to_be_visible()
        expect(pg.locator("#outlineList .ol-outline-item")).not_to_have_count(0)
        res["project_loaded"] = True

        # Open intro.tex from outline (\input{intro})
        pg.locator("#outlineList .ol-outline-item", has_text="intro").click()
        expect(pg.locator(".ol-tab.active")).to_contain_text("intro.tex", timeout=10000)
        res["outline_opens_input"] = True

        # Edit intro.tex via CodeMirror and press Ctrl+S (auto-compile ON)
        pg.evaluate("""() => {
          const buf = webcliOverleaf.buffers.get(webcliOverleaf.activePath);
          buf.doc.setValue(buf.doc.getValue() + "\\nEdited from local Overleaf! $E = mc^2$.\\n");
        }""")
        expect(pg.locator("#saveState")).to_have_text("未保存")
        pg.keyboard.press("Control+s")
        expect(pg.locator("#synctexPill")).to_have_attribute("data-ready", "true", timeout=45000)
        expect(pg.locator("#pdfPages .pdf-page canvas")).to_have_count(1, timeout=15000)
        pg.wait_for_function("() => document.querySelector('#pdfPages .pdf-page')?.dataset.rendered === '1'", timeout=15000)
        res["save_and_autocompile"] = "Edited from local Overleaf!" in (proj_dir / "intro.tex").read_text(encoding="utf-8")
        pg.screenshot(path=str(OUT / "01-overleaf-dark.png"))

        # Forward SyncTeX: jump from intro.tex line 4 ("Edited from local Overleaf!") to PDF -> highlight box appears
        pg.evaluate("""() => {
          const buf = webcliOverleaf.buffers.get(webcliOverleaf.activePath);
          buf.doc.setCursor({ line: 3, ch: 0 });
        }""")
        pg.click("#syncForwardBtn")
        expect(pg.locator("#pdfPages .synctex-hl")).to_have_count(1, timeout=5000)
        res["synctex_forward"] = True
        pg.screenshot(path=str(OUT / "02-overleaf-synctex-hl.png"))

        # Inverse SyncTeX: switch to main.tex first, then double-click on PDF text area -> jumps back to intro.tex!
        pg.locator("#fileTree .ol-node", has_text="main.tex").click()
        expect(pg.locator(".ol-tab.active")).to_contain_text("main.tex")
        hl_coords = pg.evaluate("""() => {
          const hit = webcliOverleaf.synctex.forward(webcliOverleaf.projectDir + '/intro.tex', 4);
          const wrap = document.querySelector('#pdfPages .pdf-page');
          const r = wrap.getBoundingClientRect();
          const sc = Number(wrap.dataset.scale);
          return { x: r.left + (hit.x + hit.w / 2) * sc, y: r.top + (hit.y + hit.h / 2) * sc };
        }""")
        pg.mouse.dblclick(hl_coords["x"], hl_coords["y"])
        expect(pg.locator(".ol-tab.active")).to_contain_text("intro.tex", timeout=8000)
        res["synctex_inverse"] = True

        # External edit auto-sync (clean buffer reloads automatically)
        intro_path = proj_dir / "intro.tex"
        old_mtime = intro_path.stat().st_mtime
        intro_path.write_text(
            "\\section{Introduction}\\label{sec:intro}\nAgent updated this paragraph externally!\n",
            encoding="utf-8",
        )
        os.utime(intro_path, (old_mtime + 10, old_mtime + 10))
        pg.evaluate("() => window.dispatchEvent(new Event('focus'))")
        pg.wait_for_function(
            "() => webcliOverleaf.buffers.get(webcliOverleaf.activePath)?.doc.getValue().includes('Agent updated this paragraph')",
            timeout=10000,
        )
        res["external_autosync"] = True

        # External edit conflict protection (dirty buffer shows conflict banner instead of overwriting)
        pg.evaluate("""() => {
          const buf = webcliOverleaf.buffers.get(webcliOverleaf.activePath);
          buf.doc.setValue(buf.doc.getValue() + "\\nMy unsaved local draft.\\n");
        }""")
        cur_mtime = intro_path.stat().st_mtime
        intro_path.write_text(
            "\\section{Introduction}\\label{sec:intro}\nSecond external Agent change.\n",
            encoding="utf-8",
        )
        os.utime(intro_path, (cur_mtime + 10, cur_mtime + 10))
        pg.click("#saveBtn")
        expect(pg.locator("#conflictBanner")).to_be_visible(timeout=10000)
        pg.click("#conflictReloadBtn")
        expect(pg.locator("#conflictBanner")).to_be_hidden(timeout=10000)
        res["conflict_protection"] = True

        # Compile error diagnostics + click diagnostic to jump to line
        pg.evaluate(
            "(v) => webcliOverleaf.buffers.get(webcliOverleaf.activePath).doc.setValue(v)",
            "\\section{Introduction}\nLine 2 ok.\n\\bogusmacroxyz\n",
        )
        pg.click("#compileBtn")
        expect(pg.locator("#errBadge")).to_be_visible(timeout=30000)
        expect(pg.locator("#logsDrawer")).to_be_visible()
        expect(pg.locator("#diagList .ol-diag-card.error").first).to_be_visible()
        pg.screenshot(path=str(OUT / "03-overleaf-error-diag.png"))
        res["error_diagnostics"] = True

        # Fix error, switch to Light theme, recompile cleanly, and screenshot
        pg.evaluate(
            "(v) => webcliOverleaf.buffers.get(webcliOverleaf.activePath).doc.setValue(v)",
            "\\section{Introduction}\\label{sec:intro}\nClean paper paragraph with math $\\alpha + \\beta = \\gamma$.\n",
        )
        pg.click("#closeLogsBtn")
        pg.click("#themeBtn")
        pg.click("#compileBtn")
        expect(pg.locator("#errBadge")).to_be_hidden(timeout=30000)
        expect(pg.locator("#compileBtn")).to_have_text("重新编译", timeout=30000)
        pg.wait_for_function("() => document.querySelector('#pdfPages .pdf-page')?.dataset.rendered === '1'", timeout=15000)
        pg.screenshot(path=str(OUT / "04-overleaf-light.png"))
        res["light_theme_recompile"] = True

        # Check Image asset preview in center pane
        pg.locator("#fileTree .ol-node", has_text="figs").click()
        pg.locator("#fileTree .ol-node", has_text="shot.png").click()
        expect(pg.locator("#assetView")).to_be_visible(timeout=10000)
        expect(pg.locator("#assetCopyTexBtn")).to_be_visible()
        res["asset_preview"] = True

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
    proj_dir = Path(tempfile.mkdtemp(prefix="e2e-overleaf-", dir=str(HERE / "uploads")))
    try:
        (proj_dir / "figs").mkdir()
        shutil.copy2(HERE / "uploads" / "test" / "shot.png", proj_dir / "figs" / "shot.png")
        (proj_dir / "refs.bib").write_text(
            "@article{smith2026demo,\n  title={Local Overleaf Demo},\n  author={Smith, Alice},\n  year={2026}\n}\n",
            encoding="utf-8",
        )
        (proj_dir / "intro.tex").write_text(
            "\\section{Introduction}\\label{sec:intro}\nThis is the initial introduction paragraph.\n",
            encoding="utf-8",
        )
        (proj_dir / "main.tex").write_text(
            "\\documentclass{article}\n"
            "\\title{Local Overleaf Paper}\n"
            "\\author{Tester}\n"
            "\\begin{document}\n"
            "\\maketitle\n"
            "\\input{intro}\n"
            "\\end{document}\n",
            encoding="utf-8",
        )

        with tempfile.TemporaryDirectory(prefix="wol-", dir=scratch) as state_dir:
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
                    res = run_test(proj_dir)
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
    finally:
        shutil.rmtree(proj_dir, ignore_errors=True)

    print(json.dumps(res, ensure_ascii=False, indent=2))
    assert not res["errors"], f"Browser errors: {res['errors']}"
    for k, v in res.items():
        if k != "errors":
            assert v is True, f"Check failed: {k}={v!r}"


if __name__ == "__main__":
    main()
