// Shared remote browser (noVNC / RFB) client for webcli.
// Supports both native Tornado routes (/api/browser/* + /ws/browser) and
// zero-restart fallback mode over webcli's existing shell PTY API.

import RFB from "./vendor/novnc/core/rfb.js";

export const BRIDGE_SESSION_NAME = "__webcli_tool_browser_bridge";
export const WECHAT_BRIDGE_SESSION_NAME = "__webcli_tool_wechat_bridge";
const DESKTOP_PROFILES = {
  browser: {
    metaKey: "browser",
    apiBase: "api/browser",
    toolPrefix: "browser",
    restartOp: "browser-restart",
    restartToolAction: "browser_restart_chrome",
    bridgeFlag: "--browser-bridge",
    bridgeSessionName: BRIDGE_SESSION_NAME,
    resizePrefKey: "webcli.browser.resize",
    label: "远程浏览器",
    appLabel: "浏览器",
    notConfiguredDesc: "请在 .env 中配置 WEBCLI_BROWSER_SOCK（以及可选的 WEBCLI_BROWSER_CMD / WEBCLI_BROWSER_OPEN_CMD / WEBCLI_BROWSER_TYPE_CMD）。",
    bgRunningDesc: "点击连接即可接管桌面画面，无需输入密码。",
    connectBtn: "连接浏览器",
    stoppedTitle: "远程桌面未运行",
    stoppedDesc: "点击「启动并连接」按需拉起远程桌面和 Chromium 浏览器（不用时可停止以释放内存）。",
    startingTitle: "正在启动远程桌面和浏览器…",
    stopConfirm: "确认停止远程桌面和浏览器？未保存的网页状态可能会丢失。",
    restartToast: "正在重启远程浏览器…",
    restartDoneToast: "远程浏览器已重启",
    restartFailPrefix: "重启浏览器失败：",
    textSentToast: "文本已发送到远程浏览器",
    clipHintToast: "已写入远端剪贴板，请在远程画面中按 Ctrl+V",
    needConnectToast: "请先连接远程浏览器",
    disconnectCleanDesc: "桌面会话仍在后台保留，点击重连即可继续使用。",
    disconnectErrDesc: "无法保持与桌面端的连接，请确认远程桌面是否仍在运行。",
    connectingTitle: "正在连接远程浏览器…",
    connectFailTitle: "连接远程浏览器失败",
    startFailTitle: "启动远程浏览器失败",
    statusFailTitle: "无法查询远程浏览器状态",
  },
  wechat: {
    metaKey: "wechat",
    apiBase: "api/wechat",
    toolPrefix: "wechat",
    restartOp: "app-restart",
    restartToolAction: "wechat_restart_app",
    bridgeFlag: "--wechat-bridge",
    bridgeSessionName: WECHAT_BRIDGE_SESSION_NAME,
    resizePrefKey: "webcli.wechat.resize",
    label: "微信",
    appLabel: "微信客户端",
    notConfiguredDesc: "请在 .env 中配置 WEBCLI_WECHAT_SOCK（以及可选的 WEBCLI_WECHAT_CMD / WEBCLI_WECHAT_TYPE_CMD）。",
    bgRunningDesc: "点击连接即可接管微信桌面画面，无需输入密码。",
    connectBtn: "连接微信",
    stoppedTitle: "微信桌面未运行",
    stoppedDesc: "点击「启动并连接」按需拉起独立桌面与微信客户端，扫码登录并保持会话（不用时可停止以释放内存）。",
    startingTitle: "正在启动微信桌面和客户端…",
    stopConfirm: "确认停止微信桌面？登录态会保留在持久化目录中，但未发送的草稿可能会丢失。",
    restartToast: "正在重启微信客户端…",
    restartDoneToast: "微信客户端已重启",
    restartFailPrefix: "重启微信失败：",
    textSentToast: "文本已发送到微信输入框",
    clipHintToast: "已写入微信剪贴板，请在微信输入框按 Ctrl+V",
    needConnectToast: "请先连接微信桌面",
    disconnectCleanDesc: "微信客户端仍在后台保持登录，点击重连即可继续使用。",
    disconnectErrDesc: "无法保持与微信桌面的连接，请确认微信桌面是否仍在运行。",
    connectingTitle: "正在连接微信桌面…",
    connectFailTitle: "连接微信桌面失败",
    startFailTitle: "启动微信桌面失败",
    statusFailTitle: "无法查询微信桌面状态",
  },
};
const TOOL_PREFIX = "__webcli_tool_";
const TOOL_RES_START = "__WEBCLI_RES__";
const TOOL_RES_END = "__END__";
const ANSI_RE = /\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]/g;
const EXIT_NOTE_RE = /\n?\[进程已退出，代码 -?\d+\]\n?/g;

const RFB_READY_BYTES = new TextEncoder().encode("__WEBCLI_RFB_READY__\n");
const RFB_ERR_BYTES = new TextEncoder().encode("__WEBCLI_RFB_ERR__:");
const WRITE_CHUNK = 2048;

const shQuote = (s) => "'" + String(s).replace(/'/g, "'\\''") + "'";
const utf8Enc = new TextEncoder();
const utf8Dec = new TextDecoder("utf-8");

function utf8ToBase64(str) {
  const bytes = utf8Enc.encode(str);
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(bin);
}

function base64ToUtf8(b64) {
  const bin = atob(b64.replace(/\s+/g, ""));
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return utf8Dec.decode(bytes);
}

function indexOfBytes(haystack, needle) {
  const limit = haystack.length - needle.length;
  for (let i = 0; i <= limit; i++) {
    let ok = true;
    for (let j = 0; j < needle.length; j++) {
      if (haystack[i + j] !== needle[j]) { ok = false; break; }
    }
    if (ok) return i;
  }
  return -1;
}

function concatBytes(a, b) {
  if (!a.length) return b;
  if (!b.length) return a;
  const out = new Uint8Array(a.length + b.length);
  out.set(a, 0);
  out.set(b, a.length);
  return out;
}

function loadBoolPref(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    return raw === null ? fallback : JSON.parse(raw) === true;
  } catch (_) {
    return fallback;
  }
}

export async function standaloneRunTool(req, { base, wsBase, getMeta, activeToolIds, signal, label } = {}) {
  if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
  const meta = getMeta?.() || {};
  const root = meta.root || "";
  const safeCwd = meta.recent?.[0] || root;
  const toolsPath = meta.tools_path || (root ? `${root}/webcli/tools.py` : "tools.py");
  const b64 = utf8ToBase64(JSON.stringify(req));
  const envPrefix = root ? `WEBCLI_ROOT=${shQuote(root)} ` : "";
  const cmd = `${envPrefix}exec python3 -I ${shQuote(toolsPath)} ${b64}`;

  const createRes = await fetch(new URL("api/sessions", base), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      kind: "shell",
      cwd: safeCwd,
      args: `-c ${shQuote(cmd)}`,
      name: `${TOOL_PREFIX}${label || req.action || "browser"}`,
    }),
  });
  const sess = await createRes.json().catch(() => ({}));
  if (!createRes.ok) throw new Error(sess.error || `HTTP ${createRes.status}`);
  const sid = sess.id;
  activeToolIds?.add(sid);

  let ws = null;
  let fullRaw = "";
  let deleted = false;
  const decoder = new TextDecoder("utf-8");
  const cleanup = () => {
    if (deleted) return Promise.resolve();
    deleted = true;
    return fetch(new URL(`api/sessions/${sid}`, base), { method: "DELETE", keepalive: true }).catch(() => {});
  };

  try {
    const exitCode = await new Promise((resolve, reject) => {
      let settled = false;
      let helloAlive = true;
      let code = null;
      let fallbackTimer = null;

      const finish = (err) => {
        if (settled) return;
        settled = true;
        clearTimeout(fallbackTimer);
        signal?.removeEventListener("abort", onAbort);
        fullRaw += decoder.decode();
        try { ws?.close(); } catch (_) {}
        if (err) reject(err);
        else resolve(code);
      };

      const onAbort = () => {
        cleanup();
        finish(new DOMException("Aborted", "AbortError"));
      };
      if (signal) {
        if (signal.aborted) { onAbort(); return; }
        signal.addEventListener("abort", onAbort, { once: true });
      }

      ws = new WebSocket(wsBase + "ws/term/" + sid);
      ws.binaryType = "arraybuffer";
      ws.onmessage = (e) => {
        if (typeof e.data === "string") {
          const m = JSON.parse(e.data);
          if (m.t === "hello") {
            helloAlive = !!m.session?.alive;
            code = m.session?.exit_code ?? null;
            if (!helloAlive) fallbackTimer = setTimeout(() => finish(), 200);
          } else if (m.t === "replay_done") {
            if (!helloAlive) finish();
          } else if (m.t === "exit") {
            code = m.code;
            finish();
          }
          return;
        }
        fullRaw += decoder.decode(new Uint8Array(e.data), { stream: true });
      };
      ws.onerror = () => finish(new Error("与后台工具通道断开"));
      ws.onclose = () => finish();
    });

    const clean = fullRaw.replace(ANSI_RE, "").replace(/\r/g, "");
    const start = clean.indexOf(TOOL_RES_START);
    const end = start >= 0 ? clean.indexOf(TOOL_RES_END, start + TOOL_RES_START.length) : -1;
    const log = (start >= 0 ? clean.slice(0, start) : clean).replace(EXIT_NOTE_RE, "").trim();
    if (start < 0 || end < 0) {
      throw new Error(log.split("\n").filter(Boolean).slice(-3).join(" / ") || `工具进程异常退出 (${exitCode})`);
    }
    return { data: JSON.parse(base64ToUtf8(clean.slice(start + TOOL_RES_START.length, end))), log, exitCode };
  } finally {
    try { ws?.close(); } catch (_) {}
    await cleanup();
    activeToolIds?.delete(sid);
  }
}

/**
 * WebSocket-like raw binary channel backed by a zero-restart webcli shell PTY
 * running `python3 -I tools.py --browser-bridge`.
 */
export class RfbTermChannel {
  constructor({ base, wsBase, getMeta, activeToolIds, bridgeFlag = "--browser-bridge", bridgeSessionName = BRIDGE_SESSION_NAME }) {
    this.binaryType = "arraybuffer";
    this.protocol = "";
    this.readyState = WebSocket.CONNECTING;
    this.onopen = null;
    this.onmessage = null;
    this.onclose = null;
    this.onerror = null;

    this._base = base;
    this._wsBase = wsBase;
    this._getMeta = getMeta;
    this._activeToolIds = activeToolIds || null;
    this._bridgeFlag = bridgeFlag;
    this._bridgeSessionName = bridgeSessionName;
    this._ws = null;
    this._sid = null;
    this._deleted = false;
    this._closed = false;
    this._handshaked = false;
    this._handshakeBuf = new Uint8Array(0);
    this._lastError = "";

    this._start();
  }

  async _start() {
    try {
      const meta = this._getMeta?.() || {};
      const root = meta.root || "";
      const safeCwd = meta.recent?.[0] || root;
      const toolsPath = meta.tools_path || (root ? `${root}/webcli/tools.py` : "tools.py");
      const envPrefix = root ? `WEBCLI_ROOT=${shQuote(root)} ` : "";
      const cmd = `${envPrefix}exec python3 -I ${shQuote(toolsPath)} ${this._bridgeFlag}`;

      const res = await fetch(new URL("api/sessions", this._base), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          kind: "shell",
          cwd: safeCwd,
          args: `-c ${shQuote(cmd)}`,
          name: this._bridgeSessionName,
        }),
      });
      const sess = await res.json().catch(() => ({}));
      if (!res.ok || !sess.id) throw new Error(sess.error || `HTTP ${res.status}`);
      if (this._closed) {
        this._sid = sess.id;
        this._deleteSession();
        return;
      }

      this._sid = sess.id;
      this._activeToolIds?.add(this._sid);

      const ws = new WebSocket(this._wsBase + "ws/term/" + this._sid);
      ws.binaryType = "arraybuffer";
      this._ws = ws;

      ws.onmessage = (e) => {
        if (this._closed) return;
        if (typeof e.data === "string") {
          try {
            const m = JSON.parse(e.data);
            if (m.t === "exit") {
              this._fail(this._lastError || "远程桌面桥接进程已退出", 1006);
            }
          } catch (_) {
            // ignore non-JSON control text
          }
          return;
        }
        const chunk = new Uint8Array(e.data);
        if (!this._handshaked) {
          this._handleHandshake(chunk);
          return;
        }
        if (chunk.length) {
          this.onmessage?.({ data: e.data });
        }
      };

      ws.onerror = () => {
        if (!this._closed) this._fail("WebSocket 连接出错", 1006);
      };

      ws.onclose = () => {
        if (!this._closed) {
          this._fail(this._lastError || "连接已断开", 1000);
        }
      };
    } catch (err) {
      if (!this._closed) {
        this._fail(err.message || "无法启动远程桌面桥接", 1006);
      }
    }
  }

  _handleHandshake(chunk) {
    this._handshakeBuf = concatBytes(this._handshakeBuf, chunk);

    const errIdx = indexOfBytes(this._handshakeBuf, RFB_ERR_BYTES);
    if (errIdx >= 0) {
      const rest = this._handshakeBuf.subarray(errIdx + RFB_ERR_BYTES.length);
      const nl = rest.indexOf(10);
      if (nl >= 0) {
        const msg = utf8Dec.decode(rest.subarray(0, nl)).replace(/\r$/, "").trim();
        this._lastError = msg || "连接远程桌面失败";
        this._fail(this._lastError, 1006);
      }
      return;
    }

    const readyIdx = indexOfBytes(this._handshakeBuf, RFB_READY_BYTES);
    if (readyIdx < 0) {
      if (this._handshakeBuf.length > 65536) {
        this._fail("远程桌面桥接握手异常", 1006);
      }
      return;
    }

    const trailing = this._handshakeBuf.slice(readyIdx + RFB_READY_BYTES.length);
    this._handshakeBuf = new Uint8Array(0);
    this._handshaked = true;
    this.readyState = WebSocket.OPEN;
    this.onopen?.({});
    if (trailing.length && !this._closed) {
      this.onmessage?.({ data: trailing.buffer });
    }
  }

  _fail(reason, code = 1006) {
    if (this._closed) return;
    this._closed = true;
    const wasOpen = this.readyState === WebSocket.OPEN;
    this.readyState = WebSocket.CLOSED;
    if (!wasOpen) {
      try { this.onerror?.(new Error(reason)); } catch (_) {}
    }
    this._teardown();
    try { this.onclose?.({ code, reason, wasClean: code === 1000 }); } catch (_) {}
  }

  _deleteSession() {
    if (!this._sid || this._deleted) return;
    this._deleted = true;
    const sid = this._sid;
    this._activeToolIds?.delete(sid);
    fetch(new URL(`api/sessions/${sid}`, this._base), { method: "DELETE", keepalive: true }).catch(() => {});
  }

  _teardown() {
    const ws = this._ws;
    this._ws = null;
    if (ws) {
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      try { ws.close(); } catch (_) {}
    }
    this._deleteSession();
  }

  send(data) {
    if (this._closed || this.readyState !== WebSocket.OPEN || !this._ws || this._ws.readyState !== WebSocket.OPEN) {
      return;
    }
    let bytes;
    if (data instanceof Uint8Array) {
      bytes = data;
    } else if (ArrayBuffer.isView(data)) {
      bytes = new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
    } else if (data instanceof ArrayBuffer) {
      bytes = new Uint8Array(data);
    } else {
      bytes = utf8Enc.encode(String(data));
    }
    // Chunk sends so non-blocking single os.write() calls on the server PTY never drop bytes.
    for (let off = 0; off < bytes.length; off += WRITE_CHUNK) {
      this._ws.send(bytes.slice(off, off + WRITE_CHUNK));
    }
  }

  close() {
    if (this._closed) return;
    this._closed = true;
    this.readyState = WebSocket.CLOSED;
    this._teardown();
    try { this.onclose?.({ code: 1000, reason: "closed", wasClean: true }); } catch (_) {}
  }
}

export function createBrowserController(opts) {
  const {
    kind = "browser",
    els,
    base,
    wsBase,
    getMeta,
    runTool: injectedRunTool,
    activeToolIds,
    toast = () => {},
    copyText,
    onStatusChange = () => {},
  } = opts;

  const prof = DESKTOP_PROFILES[kind] || DESKTOP_PROFILES.browser;
  const runTool = injectedRunTool || ((req, extra) => standaloneRunTool(req, { base, wsBase, getMeta, activeToolIds, ...extra }));
  const profileMeta = () => getMeta()?.[prof.metaKey];
  const isNative = () => !!profileMeta()?.ws_path;

  let rfb = null;
  let connected = false;
  let connecting = false;
  let busy = false;
  let status = null;
  let remoteClip = "";
  let resizeSession = loadBoolPref(prof.resizePrefKey, false);
  let lastOverlayAction = null;
  let lastChannelError = "";
  let desktopName = "";
  let destroyed = false;

  const setDot = (key, text, tip = "") => {
    if (els.statusDot) els.statusDot.dataset.state = key;
    if (els.statusMeta) {
      els.statusMeta.textContent = text;
      els.statusMeta.title = tip || text;
    }
    onStatusChange(key, text, status);
  };

  const syncScaleBtn = () => {
    if (!els.scaleBtn) return;
    els.scaleBtn.textContent = resizeSession ? "自适应" : "缩放";
    els.scaleBtn.title = resizeSession
      ? "当前：自适应窗口分辨率（点击切回等比缩放）"
      : "当前：等比缩放不改远端分辨率（点击开启自适应）";
    els.scaleBtn.setAttribute("aria-pressed", String(resizeSession));
  };
  syncScaleBtn();

  const isRunning = (st) => !!(st?.running ?? st?.sock_ready);

  const syncControls = () => {
    const canControl = !!(status?.can_control ?? profileMeta()?.can_control);
    const canOpenUrl = !!(status?.can_open_url ?? profileMeta()?.can_open_url);
    const canType = !!(status?.can_type ?? profileMeta()?.can_type);
    const running = isRunning(status);

    if (els.urlForm) els.urlForm.hidden = !canOpenUrl;
    if (els.urlInput) els.urlInput.disabled = busy;
    if (els.restartChromeBtn) {
      els.restartChromeBtn.hidden = !canControl;
      els.restartChromeBtn.disabled = busy;
    }
    if (els.powerBtn) {
      els.powerBtn.hidden = !canControl || !running;
      els.powerBtn.disabled = busy;
    }
    if (els.reconnectBtn) {
      els.reconnectBtn.disabled = busy || (!running && !connected);
    }
    if (els.textBtn) {
      els.textBtn.disabled = !canType && !connected;
      els.textBtn.title = canType
        ? `发送中文/文本到${prof.label}，或查看远端剪贴板`
        : `通过剪贴板发送文本到${prof.label}，或查看远端剪贴板`;
    }
    if (els.overlayPrimaryBtn) els.overlayPrimaryBtn.disabled = busy;
    if (els.overlayRefreshBtn) els.overlayRefreshBtn.disabled = busy;
  };

  const showOverlay = ({ title, desc, primaryLabel = "", primaryAction = null, stateKey = "idle", badge = "未连接" }) => {
    if (els.overlay) els.overlay.hidden = false;
    if (els.overlayTitle) els.overlayTitle.textContent = title;
    if (els.overlayDesc) els.overlayDesc.textContent = desc;
    lastOverlayAction = primaryAction;
    if (els.overlayPrimaryBtn) {
      els.overlayPrimaryBtn.hidden = !primaryLabel || !primaryAction;
      els.overlayPrimaryBtn.textContent = primaryLabel || "连接";
    }
    setDot(stateKey, badge);
    syncControls();
  };

  const hideOverlay = () => {
    if (els.overlay) els.overlay.hidden = true;
  };

  async function fetchStatus() {
    if (isNative()) {
      const res = await fetch(new URL(`${prof.apiBase}/status`, base), { cache: "no-store" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      return data;
    }
    const { data } = await runTool({ action: `${prof.toolPrefix}_status` }, { label: `${prof.toolPrefix}_status` });
    if (!data.ok) throw new Error(data.error || `查询${prof.label}状态失败`);
    return data;
  }

  async function callAction(action, payload = {}) {
    if (isNative()) {
      const res = await fetch(new URL(`${prof.apiBase}/action`, base), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, ...payload }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.ok === false) throw new Error(data.error || `HTTP ${res.status}`);
      return data;
    }
    const map = {
      start: `${prof.toolPrefix}_start`,
      stop: `${prof.toolPrefix}_stop`,
      restart: `${prof.toolPrefix}_restart`,
      [prof.restartOp]: prof.restartToolAction,
      open_url: "browser_open_url",
      type: `${prof.toolPrefix}_type`,
    };
    const { data } = await runTool({ action: map[action], ...payload }, { label: map[action] });
    if (!data.ok) throw new Error(data.error || `操作 ${action} 失败`);
    return data;
  }

  function disconnect() {
    connecting = false;
    connected = false;
    const old = rfb;
    rfb = null;
    if (old) {
      try { old.disconnect(); } catch (_) {}
    }
    if (els.screen) els.screen.replaceChildren();
  }

  function connect() {
    if (destroyed) return;
    disconnect();
    lastChannelError = "";
    connecting = true;
    showOverlay({
      title: prof.connectingTitle,
      desc: isNative() ? "正在建立直连 RFB WebSocket 通道。" : "正在通过零重启 PTY 桥接连接本地桌面。",
      stateKey: "connecting",
      badge: "连接中…",
    });

    const target = isNative()
      ? wsBase + profileMeta().ws_path
      : new RfbTermChannel({
        base,
        wsBase,
        getMeta,
        activeToolIds,
        bridgeFlag: prof.bridgeFlag,
        bridgeSessionName: prof.bridgeSessionName,
      });

    if (!isNative()) {
      target.onerror = (err) => {
        lastChannelError = err?.message || "桥接连接失败";
      };
    }

    try {
      const client = new RFB(els.screen, target, { shared: true });
      client.scaleViewport = true;
      client.resizeSession = resizeSession;
      client.qualityLevel = 6;
      client.compressionLevel = 2;
      client.focusOnClick = true;

      client.addEventListener("connect", () => {
        if (rfb !== client) return;
        connecting = false;
        connected = true;
        hideOverlay();
        const mode = isNative() ? "直连" : "零重启桥接";
        setDot("connected", "已连接", desktopName ? `${desktopName} · ${mode}` : mode);
        syncControls();
        try { client.focus(); } catch (_) {}
      });

      client.addEventListener("disconnect", (e) => {
        if (rfb !== client) return;
        const clean = !!e.detail?.clean;
        connecting = false;
        connected = false;
        rfb = null;
        if (els.screen) els.screen.replaceChildren();
        if (destroyed) return;
        showOverlay({
          title: clean ? `已断开${prof.label}` : `${prof.label}连接中断`,
          desc: lastChannelError || (clean ? prof.disconnectCleanDesc : prof.disconnectErrDesc),
          primaryLabel: "重新连接",
          primaryAction: () => refreshStatus({ autoConnect: true }),
          stateKey: clean ? "idle" : "error",
          badge: clean ? "已断开" : "连接中断",
        });
      });

      client.addEventListener("desktopname", (e) => {
        desktopName = e.detail?.name || "";
        if (connected && els.statusMeta) {
          els.statusMeta.title = desktopName;
        }
      });

      client.addEventListener("clipboard", (e) => {
        const text = e.detail?.text ?? "";
        remoteClip = text;
        if (els.clipPreview) {
          els.clipPreview.textContent = text ? (text.length > 160 ? text.slice(0, 160) + "…" : text) : "（暂无）";
          els.clipPreview.title = text;
        }
        if (els.clipCopyBtn) els.clipCopyBtn.disabled = !text;
        if (text && document.hasFocus() && navigator.clipboard?.writeText) {
          navigator.clipboard.writeText(text).catch(() => {});
        }
      });

      client.addEventListener("credentialsrequired", () => {
        toast("远程桌面要求输入密码，当前直连模式不支持密码认证");
      });

      rfb = client;
    } catch (err) {
      connecting = false;
      connected = false;
      rfb = null;
      showOverlay({
        title: prof.connectFailTitle,
        desc: err.message || "初始化 noVNC 客户端失败。",
        primaryLabel: "重试连接",
        primaryAction: () => connect(),
        stateKey: "error",
        badge: "连接失败",
      });
    }
  }

  async function refreshStatus({ autoConnect = false } = {}) {
    if (destroyed) return null;
    try {
      const st = await fetchStatus();
      status = st;
      syncControls();
      if (!st.enabled) {
        disconnect();
        showOverlay({
          title: `未配置${prof.label}`,
          desc: prof.notConfiguredDesc,
          stateKey: "idle",
          badge: "未配置",
        });
        return st;
      }
      if (isRunning(st)) {
        if (connected || connecting) {
          if (connected) setDot("connected", "已连接", desktopName || "已连接");
          return st;
        }
        if (autoConnect) {
          connect();
        } else {
          showOverlay({
            title: `${prof.label}已在后台运行`,
            desc: prof.bgRunningDesc,
            primaryLabel: prof.connectBtn,
            primaryAction: () => connect(),
            stateKey: "idle",
            badge: "可连接",
          });
        }
      } else {
        disconnect();
        showOverlay({
          title: prof.stoppedTitle,
          desc: st.can_control
            ? prof.stoppedDesc
            : (st.error || "本地 VNC socket 不存在，请先启动远程桌面服务。"),
          primaryLabel: st.can_control ? "启动并连接" : "",
          primaryAction: st.can_control ? () => startAndConnect() : null,
          stateKey: "warn",
          badge: "未启动",
        });
      }
      return st;
    } catch (err) {
      if (connected) {
        toast("状态刷新失败：" + err.message);
      } else {
        showOverlay({
          title: prof.statusFailTitle,
          desc: err.message || "请求失败，请稍后重试。",
          primaryLabel: "重试",
          primaryAction: () => refreshStatus({ autoConnect }),
          stateKey: "error",
          badge: "状态异常",
        });
      }
      return null;
    }
  }

  async function open({ autoConnect = true } = {}) {
    if (connected && rfb) {
      try { rfb.focus(); } catch (_) {}
      return status;
    }
    if (connecting) return status;
    return refreshStatus({ autoConnect });
  }

  async function startAndConnect() {
    if (busy) return;
    busy = true;
    showOverlay({
      title: prof.startingTitle,
      desc: "首次启动大约需要 3–10 秒，请稍候。",
      stateKey: "connecting",
      badge: "启动中…",
    });
    try {
      status = await callAction("start");
      if (isRunning(status)) {
        busy = false;
        syncControls();
        connect();
      } else {
        throw new Error(status.error || "启动后仍未检测到 RFB socket");
      }
    } catch (err) {
      busy = false;
      showOverlay({
        title: prof.startFailTitle,
        desc: err.message || "启动失败，请检查桌面控制脚本日志。",
        primaryLabel: "重试启动",
        primaryAction: () => startAndConnect(),
        stateKey: "error",
        badge: "启动失败",
      });
    } finally {
      busy = false;
      syncControls();
    }
  }

  async function stopDesktop() {
    if (busy) return;
    if (!confirm(prof.stopConfirm)) return;
    busy = true;
    syncControls();
    disconnect();
    showOverlay({
      title: `正在停止${prof.label}桌面…`,
      desc: `正在释放${prof.appLabel}与虚拟桌面占用的内存。`,
      stateKey: "connecting",
      badge: "停止中…",
    });
    try {
      status = await callAction("stop");
      toast(`${prof.label}桌面已停止`);
      showOverlay({
        title: `${prof.label}桌面已停止`,
        desc: "点击「启动并连接」可随时重新拉起。",
        primaryLabel: "启动并连接",
        primaryAction: () => startAndConnect(),
        stateKey: "idle",
        badge: "已停止",
      });
    } catch (err) {
      toast("停止失败：" + err.message);
      await refreshStatus({ autoConnect: false });
    } finally {
      busy = false;
      syncControls();
    }
  }

  async function restartChrome() {
    if (busy) return;
    busy = true;
    syncControls();
    toast(prof.restartToast);
    try {
      status = await callAction(prof.restartOp);
      toast(prof.restartDoneToast);
      if (!connected && isRunning(status)) {
        busy = false;
        syncControls();
        connect();
        return;
      }
      if (rfb) {
        try { rfb.focus(); } catch (_) {}
      }
    } catch (err) {
      toast(prof.restartFailPrefix + err.message);
    } finally {
      busy = false;
      syncControls();
    }
  }

  async function openUrl(rawUrl) {
    const url = (rawUrl || "").trim();
    if (!url || busy) return;
    busy = true;
    syncControls();
    try {
      const res = await callAction("open_url", { url });
      if (els.urlInput) els.urlInput.value = res.url || url;
      toast("已在远程浏览器中打开");
      if (!connected && !connecting) {
        busy = false;
        syncControls();
        await refreshStatus({ autoConnect: true });
        return;
      }
      if (rfb) {
        try { rfb.focus(); } catch (_) {}
      }
    } catch (err) {
      toast("打开网址失败：" + err.message);
    } finally {
      busy = false;
      syncControls();
    }
  }

  async function sendText(rawText) {
    const text = rawText ?? "";
    if (!text) return;
    const canType = !!(status?.can_type ?? profileMeta()?.can_type);
    if (canType) {
      try {
        await callAction("type", { text });
        if (els.textInput) els.textInput.value = "";
        toast(prof.textSentToast);
        if (rfb) {
          try { rfb.focus(); } catch (_) {}
        }
      } catch (err) {
        toast("发送文本失败：" + err.message);
      }
      return;
    }
    if (rfb) {
      try {
        rfb.clipboardPasteFrom(text);
        if (els.textInput) els.textInput.value = "";
        toast(prof.clipHintToast);
        rfb.focus();
      } catch (err) {
        toast("发送失败：" + err.message);
      }
    } else {
      toast(prof.needConnectToast);
    }
  }

  function toggleScaleMode() {
    resizeSession = !resizeSession;
    try { localStorage.setItem(prof.resizePrefKey, JSON.stringify(resizeSession)); } catch (_) {}
    if (rfb) rfb.resizeSession = resizeSession;
    syncScaleBtn();
    toast(resizeSession ? "已开启自适应窗口分辨率" : "已切回等比缩放（保留远端固定分辨率）");
  }

  function toggleTextBar(force) {
    if (!els.textBar) return;
    const next = force === undefined ? els.textBar.hidden : !!force;
    els.textBar.hidden = !next;
    els.textBtn?.setAttribute("aria-pressed", String(next));
    if (next) els.textInput?.focus();
    else if (rfb) {
      try { rfb.focus(); } catch (_) {}
    }
  }

  // Bind UI events
  if (els.overlayPrimaryBtn) {
    els.overlayPrimaryBtn.onclick = () => {
      if (lastOverlayAction) lastOverlayAction();
    };
  }
  if (els.overlayRefreshBtn) {
    els.overlayRefreshBtn.onclick = () => refreshStatus({ autoConnect: false });
  }
  if (els.urlForm) {
    els.urlForm.onsubmit = (e) => {
      e.preventDefault();
      openUrl(els.urlInput?.value || "");
    };
  }
  if (els.textBtn) els.textBtn.onclick = () => toggleTextBar();
  if (els.textCloseBtn) els.textCloseBtn.onclick = () => toggleTextBar(false);
  if (els.textForm) {
    els.textForm.onsubmit = (e) => {
      e.preventDefault();
      sendText(els.textInput?.value || "");
    };
  }
  if (els.clipCopyBtn) {
    els.clipCopyBtn.disabled = true;
    els.clipCopyBtn.onclick = () => {
      if (!remoteClip) return;
      if (copyText) copyText(remoteClip, "已复制远端剪贴板");
      else navigator.clipboard?.writeText(remoteClip).then(() => toast("已复制远端剪贴板")).catch(() => toast("复制失败"));
    };
  }
  if (els.scaleBtn) els.scaleBtn.onclick = toggleScaleMode;
  if (els.reconnectBtn) els.reconnectBtn.onclick = () => refreshStatus({ autoConnect: true });
  if (els.restartChromeBtn) els.restartChromeBtn.onclick = () => restartChrome();
  if (els.powerBtn) els.powerBtn.onclick = () => stopDesktop();

  syncControls();

  return {
    open,
    refreshStatus,
    connect,
    disconnect,
    startAndConnect,
    stopDesktop,
    restartChrome,
    openUrl,
    sendText,
    toggleScaleMode,
    toggleTextBar,
    getStatus: () => status,
    isConnected: () => connected,
    isCanvasFocused: () => !!(els.screen && els.screen.contains(document.activeElement)),
    focus: () => { try { rfb?.focus(); } catch (_) {} },
    destroy: () => {
      destroyed = true;
      disconnect();
    },
  };
}
