"""E2E for webcli through code-server's proxy (headless Chromium).

Covers: folder tree, new Claude session, pasting an image (-> [Image #1]), folding it into 可恢复 and back, resuming a saved
conversation, Shell input, clickable file paths (PDF opens in a new tab), search, reload replay.
Usage: source home/.ai-runtime/chromium-libs/env.sh; home/feishu/venv/bin/python -I tests/e2e.py <shot-dir>
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from persona_fixture import OUTPUT as PERSONA_OUTPUT, make_persona

# A private server on its own port and state file, so tests never touch the sessions in use.
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 7799
URL = os.environ.get("WEBCLI_TEST_URL", f"http://127.0.0.1:{PORT}/?nogl")  # software WebGL in headless Chromium is very slow
API = f"http://127.0.0.1:{PORT}/api/"
IMG = os.path.join(HERE, "uploads", "test", "shot.png")
PDF = os.path.join(HERE, "uploads", "test", "doc.pdf")
OUT = sys.argv[1]

BUF_JS = """() => { const t = webcli.terms.get(webcli.active).term, b = t.buffer.active, out = [];
  for (let i = 0; i < b.length; i++) out.push(b.getLine(i).translateToString(true)); return out.join('\\n'); }"""

PASTE_JS = """async (path) => {
  const blob = await (await fetch('api/file?path=' + encodeURIComponent(path))).blob();
  const dt = new DataTransfer();
  dt.items.add(new File([blob], 'image.png', { type: 'image/png' }));
  const ta = document.querySelector('.term.on .xterm-helper-textarea');
  ta.focus();
  ta.dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true }));
}"""

# viewport coordinates of the first occurrence of `needle` in the active terminal
CELL_JS = """(needle) => {
  const t = webcli.terms.get(webcli.active).term, b = t.buffer.active;
  for (let y = b.viewportY; y < b.viewportY + t.rows; y++) {
    const x = b.getLine(y).translateToString(true).indexOf(needle);
    if (x >= 0) {
      const r = t.element.querySelector('.xterm-screen').getBoundingClientRect();
      const cw = r.width / t.cols, ch = r.height / t.rows;
      return { x: r.left + (x + 3) * cw, y: r.top + (y - b.viewportY + 0.5) * ch };
    }
  }
  return null;
}"""


def sessions():
    return json.load(urllib.request.urlopen(API + "sessions"))["sessions"]


def buf(pg):
    return pg.evaluate(BUF_JS)


def wait_for(pg, text, secs):
    end = time.time() + secs
    while time.time() < end:
        if text in buf(pg):
            return True
        time.sleep(0.5)
    return False


def new_session(pg, kind):
    pg.click(f".folder:has(.k-{kind}) .add")
    pg.wait_for_selector("#newDlg[open]")
    pg.click("#createBtn")
    pg.wait_for_function("() => !document.querySelector('#newDlg').open")


SCRATCH = os.path.realpath(tempfile.gettempdir())
if len(os.fsencode(SCRATCH)) > 40:
    SCRATCH = "/tmp"

res = {}
before = set()
uploaded = set()


def test_persona_panel(pg, persona_sock):
    requests = []
    pg.on("request", lambda r: requests.append(r.url) if r.method == "GET" and "/api/persona" in r.url else None)
    # Clicking Persona opens the full-pane official Persona Web UI view
    pg.click("#personaBtn")
    expect(pg.locator("#personaView")).to_be_visible()
    expect(pg.locator("#personaDiagBtn")).to_be_visible()
    # Open local diagnostics modal via 节点诊断
    pg.click("#personaDiagBtn")
    expect(pg.locator("#personaDlg")).to_be_visible()
    expect(pg.locator("#personaLink")).to_have_text("已连接")
    expect(pg.locator("#personaDoctor")).to_have_text("通过，有提醒")
    expect(pg.locator("#personaChecks")).to_be_visible()
    pg.locator("#personaChecks summary").click()
    expect(pg.locator("#personaCheckList li").first).to_contain_text("herdr")
    expect(pg.locator(".persona-row")).to_have_count(2)
    expect(pg.locator("#personaAgentName")).to_have_text("planner")
    expect(pg.locator("#personaOutput")).to_contain_text(PERSONA_OUTPUT)
    expect(pg.locator("#personaOutput")).to_contain_text("[已隐藏]")
    expect(pg.locator("#personaOutput b")).to_have_count(0)
    pg.screenshot(path=f"{OUT}/0c-persona.png")

    # Inline rename agent + Escape cancels editor without closing dialog
    pg.click("#personaRenameBtn")
    pg.keyboard.press("Escape")
    expect(pg.locator("#personaDlg")).to_be_visible()
    expect(pg.locator("#personaEditor")).to_be_hidden()
    pg.click("#personaRenameBtn")
    pg.fill("#personaRenameInput", "planner-v2")
    pg.click("#personaSubmit")
    expect(pg.locator("#personaAgentName")).to_have_text("planner-v2")

    # Inline rename workspace & tab
    pg.locator(".persona-tabs > .btn").first.click()
    pg.fill("#personaScopeInput", "核心工作区")
    pg.click("#personaScopeSubmit")
    expect(pg.locator(".persona-workspace summary").first).to_have_text("核心工作区")

    # Send prompt on ready (idle) agent, and confirm prompt disabled on working agent
    pg.click("#personaPromptBtn")
    pg.fill("#personaPromptInput", "检查状态")
    pg.click("#personaSubmit")
    expect(pg.locator("#personaFeedback")).to_contain_text("消息已提交")

    pg.locator(".persona-row").nth(1).click()
    expect(pg.locator("#personaAgentName")).to_have_text("reviewer")
    expect(pg.locator("#personaPromptBtn")).to_be_disabled()

    # Focus + close (cancel then confirm)
    pg.locator(".persona-row").first.click()
    pg.click("#personaFocusBtn")
    expect(pg.locator("#personaDetailMeta")).to_contain_text("已聚焦")
    pg.click("#personaCloseBtn")
    expect(pg.locator("#personaConfirm")).to_contain_text("planner-v2")
    pg.click("#personaCancel")
    expect(pg.locator(".persona-row")).to_have_count(2)
    pg.click("#personaCloseBtn")
    pg.click("#personaSubmit")
    expect(pg.locator(".persona-row")).to_have_count(1)

    # Confirm 4s poll does NOT re-call /api/persona/doctor, and stops when dialog closes
    doctor_before = sum(1 for u in requests if u.endswith("/api/persona/doctor"))
    with pg.expect_request(lambda r: r.method == "GET" and r.url.endswith("/api/persona"), timeout=6500):
        pass
    doctor_after = sum(1 for u in requests if u.endswith("/api/persona/doctor"))
    assert doctor_after == doctor_before, "doctor should not run on 4s background polls"
    pg.click("#personaClose")
    expect(pg.locator("#personaDlg")).to_be_hidden()
    count_closed = len(requests)
    time.sleep(5.0)
    assert len(requests) == count_closed, "Persona kept polling after dialog closed"

    # Mobile viewport check + offline degradation
    pg.set_viewport_size({"width": 390, "height": 844})
    pg.click("#personaDiagBtn")
    expect(pg.locator("#personaOutput")).to_be_visible()
    box = pg.locator("#personaDlg").bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= 390
    pg.screenshot(path=f"{OUT}/0d-persona-mobile.png")
    pg.click("#personaClose")
    persona_sock.unlink()
    pg.set_viewport_size({"width": 1400, "height": 860})
    pg.click("#personaDiagBtn")
    expect(pg.locator("#personaTree")).to_contain_text("未找到 Persona 的 herdr 会话")
    pg.click("#personaClose")
    pg.click("#personaBackBtn")
    expect(pg.locator("#personaView")).to_be_hidden()
    return True


def run(persona_sock):
  with sync_playwright() as p:
      b = p.chromium.launch(args=["--no-sandbox"])
      ctx = b.new_context(viewport={"width": 1400, "height": 860})
      pg = ctx.new_page()
      errors = []
      pg.on("pageerror", lambda e: errors.append(str(e)))
      pg.on("console", lambda m: m.type == "error" and errors.append(m.text))
      pg.goto(URL)
      pg.wait_for_selector("#conn.on", timeout=10000)
      pg.wait_for_selector(".folder", timeout=10000)
      pg.wait_for_selector(".res summary", timeout=15000)
      pg.screenshot(path=f"{OUT}/0-tree.png")
      pg.keyboard.press("Alt+b")
      res["sidebar_shortcut"] = pg.locator("#app.side-hidden").count() == 1
      pg.keyboard.press("Alt+b")
      pg.keyboard.press("Alt+n")
      pg.wait_for_selector("#newDlg[open]")
      pg.keyboard.press("Escape")
      pg.wait_for_selector("#newDlg", state="hidden")

      # resource monitor: footer meters fill in, the panel lists groups and processes
      pg.wait_for_function("() => /核/.test(document.querySelector('#cpuVal').textContent)", timeout=15000)
      res["monitor_footer"] = pg.inner_text("#cpuVal") + " | " + pg.inner_text("#memVal")
      time.sleep(7)  # a few samples for the sparkline
      pg.click("#monBtn")
      pg.wait_for_selector("#monDlg[open]")
      time.sleep(0.5)
      res["monitor_rows"] = [pg.locator("#grpTable tbody tr").count(), pg.locator("#topTable tbody tr").count()]
      box = pg.locator("#cpuSpark svg").bounding_box()
      pg.mouse.move(box["x"] + box["width"] - 5, box["y"] + box["height"] / 2)
      time.sleep(0.3)
      res["spark_tooltip"] = pg.inner_text("#cpuSpark .spark-tip")
      pg.screenshot(path=f"{OUT}/0b-monitor.png")
      pg.click("#monClose")

      # Persona panel: link, expandable doctor checks, terminal output, inline actions, polling & mobile
      res["persona_panel"] = test_persona_panel(pg, persona_sock)

      # new Claude session, paste an image into it
      new_session(pg, "claude")
      res["claude_started"] = wait_for(pg, "Claude Code", 40)
      time.sleep(12)  # Claude only turns pasted image paths into attachments once it has finished starting
      with pg.expect_response(lambda response: response.url.endswith("/api/upload")) as upload:
          pg.evaluate(PASTE_JS, IMG)
      uploaded.add(Path(upload.value.json()["path"]))
      res["claude_image_attached"] = wait_for(pg, "[Image #1]", 15)
      pg.screenshot(path=f"{OUT}/1-claude-image.png")
      pg.keyboard.press("Control+u")  # clear the prompt again

      # fold the running Claude session: it ends the session process and removes it from 进行中
      sid = pg.evaluate("() => webcli.active")
      running = pg.locator('.folder:has(.k-claude) .folder-body > ul.sessions > li[aria-selected="true"]')
      running.hover()
      running.locator(".act").click()
      time.sleep(1.0)
      res["fold_removed_from_running"] = running.count() == 0
      res["fold_kills_session"] = not any(s["id"] == sid and s["alive"] for s in sessions())
      pg.screenshot(path=f"{OUT}/1b-folded.png")

      # resume the newest saved Claude conversation from the collapsible list
      det = pg.locator(".folder:has(.k-claude) details.res").last
      if not det.evaluate("d => d.open"):
          det.locator("summary").click()
      pg.screenshot(path=f"{OUT}/2-resumable-open.png")
      n = len(sessions())
      det.locator("li.resumable").first.click()
      time.sleep(1)
      new = [s for s in sessions() if s["id"] not in before and "--resume" in s["cmd"]]
      res["resume_spawned"] = len(sessions()) == n + 1 and bool(new)
      t_res = time.time()
      res["resumed_ready"] = wait_for(pg, "bypass permissions", 120)  # loading an old conversation takes a while
      res["resume_seconds"] = round(time.time() - t_res)
      pg.screenshot(path=f"{OUT}/3-resumed.png")

      # Shell: input round-trip and a clickable PDF path
      new_session(pg, "shell")
      time.sleep(2)
      pg.keyboard.type(f"echo webcli-$((6*7)) {PDF}")
      pg.keyboard.press("Enter")
      res["shell_echo"] = wait_for(pg, "webcli-42", 5)
      pos = pg.evaluate(CELL_JS, "doc.pdf")
      if pos:
          # the second occurrence is the output line; hovering the first (typed) one is fine too
          pg.mouse.move(pos["x"], pos["y"])
          time.sleep(0.5)
          # record window.open instead of following it (headless Chromium downloads PDFs)
          pg.evaluate("() => { window.__opened = []; window.open = (u) => { __opened.push(String(u)); return null; }; }")
          pg.mouse.click(pos["x"], pos["y"])
          time.sleep(0.5)
          opened = pg.evaluate("() => __opened")
          res["pdf_link_opens"] = bool(opened) and opened[0].endswith("api/file?path=" + urllib.parse.quote(PDF, safe=""))
          with urllib.request.urlopen(API + "file?path=" + urllib.parse.quote(PDF, safe="")) as r:
              res["pdf_served_inline"] = r.headers["Content-Type"] == "application/pdf" and r.headers["Content-Disposition"].startswith("inline")
      else:
          res["pdf_link_opens"] = "path not found on screen"
      pg.screenshot(path=f"{OUT}/4-shell.png")
      current, first = pg.evaluate("() => [webcli.active, webcli.order[0].id]")
      pg.keyboard.press("Alt+1")
      pg.wait_for_function("(id) => webcli.active === id", arg=first)
      res["switch_shortcut"] = current != first
      shell = pg.locator(".folder:has(.k-shell)")
      toggle = shell.locator(".folder-toggle")
      if toggle.get_attribute("aria-expanded") == "false":
          toggle.click()
      shell.locator("li.sess").first.click()
      pg.wait_for_function("(id) => webcli.active === id", arg=current)

      # search filters every folder
      pg.fill("#search", "PONG")
      time.sleep(0.5)
      titles = pg.locator("li.resumable .name").all_inner_texts()
      res["search"] = bool(titles) and all("pong" in t.lower() for t in titles)
      res["search_titles"] = titles[:4]
      pg.screenshot(path=f"{OUT}/5-search.png")
      pg.fill("#search", "")

      # reload: sessions survive, active terminal is replayed
      pg.reload()
      pg.wait_for_selector("#conn.on")
      time.sleep(3)
      res["after_reload_nonblank"] = len(buf(pg).strip()) > 20
      pg.click("#themeBtn")
      time.sleep(0.5)
      pg.screenshot(path=f"{OUT}/6-dark.png")
      pg.click("#themeBtn")
      res["errors"] = errors
      b.close()


with socket.socket() as probe:
    if probe.connect_ex(("127.0.0.1", PORT)) == 0:
        raise RuntimeError(f"Test port {PORT} is already in use")

with tempfile.TemporaryDirectory(prefix="w-", dir=SCRATCH) as state_dir:
    persona_home = Path(state_dir) / "p"
    persona_sock = make_persona(persona_home)
    log_path = os.path.join(state_dir, "server.log")
    with open(log_path, "w") as log, open(log_path) as output:
        server = subprocess.Popen(
            ["python3", "-I", os.path.join(HERE, "server.py"), "--port", str(PORT)],
            env={
                **os.environ,
                "WEBCLI_STATE": os.path.join(state_dir, "state.json"),
                "WEBCLI_PERSONA_HOME": str(persona_home),
            },
            stdout=log, stderr=log, start_new_session=True)
        ready = False
        try:
            for _ in range(40):
                output.seek(0)
                if server.poll() is not None:
                    break
                if f"webcli listening on http://127.0.0.1:{PORT}/" in output.read():
                    ready = True
                    break
                time.sleep(0.25)
            if not ready:
                raise RuntimeError(f"Private webcli failed to start on {PORT}")
            run(persona_sock)
        finally:
            try:
                if server.poll() is None:
                    try:
                        if ready:
                            for s in sessions():
                                urllib.request.urlopen(urllib.request.Request(API + f"sessions/{s['id']}", method="DELETE"))
                            time.sleep(4)  # let the CLIs exit on SIGHUP before the server goes away
                    finally:
                        server.terminate()
                        server.wait(10)
            finally:
                for path in uploaded:
                    path.unlink(missing_ok=True)
    print(json.dumps(res, ensure_ascii=False))
    assert res["monitor_rows"] and all(res["monitor_rows"]) and res["spark_tooltip"]
    assert not res["errors"] and all(res[key] is True for key in (
        "persona_panel", "claude_started", "claude_image_attached", "fold_to_restorable", "fold_keeps_running", "restore_to_running",
        "resume_spawned", "resumed_ready", "shell_echo", "pdf_link_opens", "pdf_served_inline", "search",
        "after_reload_nonblank", "sidebar_shortcut", "switch_shortcut",
    ))
