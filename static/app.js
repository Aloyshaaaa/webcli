"use strict";
// webcli frontend: session list + one xterm per session, each attached over its own WebSocket.
// All URLs are relative so the page works behind code-server's /proxy/<port>/ prefix.

const $ = (s) => document.querySelector(s);
const BASE = new URL(".", location.href);
const WS_BASE = BASE.href.replace(/^http/, "ws");
const KIND_LABEL = { claude: "Claude", codex: "Codex", agy: "Agy", shell: "Shell" };

const state = {
  meta: null,
  sessions: [],
  active: localStorage.getItem("webcli.active") || null,
  view: "term", // "term" | "persona" | "browser" | "wechat"
  terms: new Map(), // id -> {term, fit, ws, el, opened}
};

function syncBaseCookie() {
  const basePath = BASE.pathname.replace(/\/+$/, "");
  document.cookie = `webcli_base=${encodeURIComponent(basePath)}; Path=${basePath || "/"}; SameSite=Lax`;
}
syncBaseCookie();

// ---------- theme ----------
const THEMES = {
  dark: {
    background: "#14161a", foreground: "#e4e6ea", cursor: "#d97757", cursorAccent: "#14161a",
    selectionBackground: "#3a4250", black: "#1d2026", red: "#e5534b", green: "#57ab5a", yellow: "#c69026",
    blue: "#539bf5", magenta: "#b083f0", cyan: "#39c5cf", white: "#d1d5db", brightBlack: "#636e7b",
    brightRed: "#ff938a", brightGreen: "#6bc46d", brightYellow: "#daaa3f", brightBlue: "#6cb6ff",
    brightMagenta: "#dcbdfb", brightCyan: "#56d4dd", brightWhite: "#f0f3f6",
  },
  light: {
    background: "#fbfbfa", foreground: "#1f2328", cursor: "#c2603f", cursorAccent: "#fbfbfa",
    selectionBackground: "#d8dee8", black: "#24292f", red: "#cf222e", green: "#116329", yellow: "#7d4e00",
    blue: "#0969da", magenta: "#8250df", cyan: "#1b7c83", white: "#6e7781", brightBlack: "#57606a",
    brightRed: "#a40e26", brightGreen: "#1a7f37", brightYellow: "#633c01", brightBlue: "#218bff",
    brightMagenta: "#a475f9", brightCyan: "#3192aa", brightWhite: "#8c959f",
  },
};
function currentTheme() {
  const saved = localStorage.getItem("webcli.theme");
  if (saved) return saved;
  return matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
}
function applyTheme(name) {
  document.documentElement.dataset.theme = name;
  for (const t of state.terms.values()) t.term.options.theme = THEMES[name];
}
$("#themeBtn").onclick = () => {
  const next = currentTheme() === "dark" ? "light" : "dark";
  localStorage.setItem("webcli.theme", next);
  applyTheme(next);
};
applyTheme(currentTheme());

// ---------- helpers ----------
async function api(path, opts = {}) {
  const res = await fetch(new URL(path, BASE), {
    ...opts,
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}
let toastTimer;
function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("on");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("on"), 2200);
}
function shortPath(p) {
  const root = state.meta?.root || "";
  if (p === root) return "~";
  return p.startsWith(root + "/") ? "~/" + p.slice(root.length + 1) : p;
}
function ago(ts) {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "刚刚";
  if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
  if (s < 86400) return `${Math.floor(s / 3600)} 小时前`;
  return `${Math.floor(s / 86400)} 天前`;
}
const byId = (id) => state.sessions.find((s) => s.id === id);

// ---------- sidebar: one folder per CLI -> running conversations + collapsible resumable list ----------
const FOLDERS = [["claude", "Claude Code"], ["codex", "Codex"], ["agy", "Antigravity"], ["shell", "Shell"]];
const PAGE = 20;
state.history = { claude: [], codex: [], agy: [] };
state.folded = {}; // kind -> [folded conversation keys], from the server
state.order = []; // live webcli sessions in sidebar order, for Alt+1..9
state.query = "";
state.more = {};
const loadPref = (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch (_) { return d; } };
state.open = loadPref("webcli.open", { claude: true, codex: true, agy: true, shell: false });
state.resOpen = loadPref("webcli.resOpen", {});
const savePrefs = () => {
  localStorage.setItem("webcli.open", JSON.stringify(state.open));
  localStorage.setItem("webcli.resOpen", JSON.stringify(state.resOpen));
};

function connectEvents() {
  const ws = new WebSocket(WS_BASE + "ws/events");
  ws.onopen = () => $("#conn").classList.add("on");
  ws.onmessage = (e) => {
    const m = JSON.parse(e.data);
    if (m.t === "stats") { onStats(m); return; }
    if (m.t === "folded") { state.folded = m.folded || {}; renderTree(); return; }
    if (m.t === "sessions") {
      const raw = m.sessions || [];
      for (const s of raw) {
        if (isInternalSession(s) && !s.alive && !activeToolIds.has(s.id) && !reapedToolIds.has(s.id)) {
          reapedToolIds.add(s.id);
          fetch(new URL(`api/sessions/${s.id}`, BASE), { method: "DELETE" }).catch(() => {});
        } else if (
          s.kind === "shell" && s.name === BROWSER_BRIDGE_NAME && s.alive && s.clients === 0 &&
          !activeToolIds.has(s.id) && !reapedToolIds.has(s.id) && (Date.now() / 1000 - s.created > 8)
        ) {
          reapedToolIds.add(s.id);
          fetch(new URL(`api/sessions/${s.id}`, BASE), { method: "DELETE" }).catch(() => {});
        }
      }
      const visible = raw.filter((s) => !isInternalSession(s));
      const before = new Set(state.sessions.map((s) => `${s.id}:${s.conv_id}:${s.alive}`));
      state.sessions = visible;
      renderList();
      // a new or changed conversation: pick up its title from the CLI's history
      if (visible.some((s) => !before.has(`${s.id}:${s.conv_id}:${s.alive}`))) loadHistory(true, 2500);
    }
  };
  ws.onclose = () => {
    $("#conn").classList.remove("on");
    setTimeout(connectEvents, 1500);
  };
}

let lastHistoryJson = "";
let historyTimer;
function loadHistory(fresh = false, delay = 0) {
  clearTimeout(historyTimer);
  historyTimer = setTimeout(async () => {
    try {
      const r = await api("api/history" + (fresh ? "?fresh=1" : ""));
      const raw = JSON.stringify(r);
      if (raw === lastHistoryJson) return;
      lastHistoryJson = raw;
      state.history = { claude: r.claude || [], codex: r.codex || [], agy: r.agy || [] };
      state.histVer = (state.histVer || 0) + 1;
      renderTree();
      renderBar();
    } catch (_) { /* keep the last list */ }
  }, delay);
}

// Title of a live session: the CLI's own conversation title unless the user renamed it.
function titleOf(s) {
  if (s.custom_name) return s.name;
  const h = s.conv_id && state.history[s.kind]?.find((x) => x.id === s.conv_id);
  return h?.title || s.name;
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

function item({ cls, kind, title, meta, num, tip, onOpen, selected, action }) {
  const li = el("li", "sess " + (cls || ""));
  li.setAttribute("role", "treeitem");
  li.setAttribute("aria-selected", String(!!selected));
  li.tabIndex = 0;
  li.title = tip || title;
  const dot = el("span", `dot k-${kind}`);
  const name = el("span", "name", title);
  const n = el("span", "num", num || "");
  const m = el("span", "meta");
  const bdi = el("bdi", null, meta); // rtl box keeps the tail of long paths; bdi keeps text order
  m.append(bdi);
  li.append(dot, name, n, m);
  if (action) {
    // hover/focus action (fold / unfold), so it never fights with opening the item
    const b = el("button", "act", action.label);
    b.type = "button";
    b.title = action.tip;
    b.setAttribute("aria-label", `${action.tip}：${title}`);
    b.onclick = (e) => { e.stopPropagation(); action.run(); };
    b.onkeydown = (e) => e.stopPropagation();
    li.append(b);
  }
  li.onclick = onOpen;
  li.onkeydown = (e) => { if (e.key === "Enter") onOpen(); };
  return li;
}

// Folding terminates the live conversation process (and its spawned agents) and moves it
// into 可恢复; reopening it from 可恢复 starts a resumed session in 进行中.
// Kept on the server (state.json) so every browser sees the same thing.
const foldKey = (s) => s.conv_id || `s:${s.id}`; // live sessions fold by conversation when known
function isFolded(kind, key) { return (state.folded[kind] || []).includes(key); }
async function setFolded(kind, key, folded, extra = {}) {
  const prev = state.folded[kind] || [];
  state.folded[kind] = folded ? [key, ...prev.filter((k) => k !== key)] : prev.filter((k) => k !== key);
  renderTree(); // optimistic
  try {
    const r = await api("api/fold", { method: "POST", body: { kind, id: key, folded, ...extra } });
    state.folded = r.folded;
    renderTree();
    return r;
  } catch (e) {
    state.folded[kind] = prev;
    renderTree();
    toast("操作失败：" + e.message);
    return null;
  }
}
async function killSessionQuiet(sid) {
  try {
    await api(`api/sessions/${sid}`, { method: "DELETE" });
  } catch (e) {
    if (!/HTTP 404/.test(String(e.message || ""))) throw e;
  }
}
async function foldLiveSession(s) {
  const key = foldKey(s);
  if (state.active === s.id) {
    disposeTerm(s.id);
    state.active = null;
    localStorage.removeItem("webcli.active");
  }
  const r = await setFolded(s.kind, key, true, { kill: true, session_id: s.id });
  if (!r) return;
  try {
    // Also call DELETE directly so folding kills live sessions even before a server restart.
    await killSessionQuiet(s.id);
  } catch (e) {
    toast("结束进程失败：" + e.message);
  }
  renderList();
  loadHistory(true, 1200);
  toast("已结束对话并收进「可恢复」");
}
const foldSessionAction = (s) => ({
  label: "折叠", tip: "结束该对话及子进程，并收进「可恢复」",
  run: () => { foldLiveSession(s); },
});
const foldExternalAction = (kind, key) => ({
  label: "折叠", tip: "结束该对话及子进程，并收进「可恢复」",
  run: async () => {
    const r = await setFolded(kind, key, true, { kill: true });
    if (r) {
      loadHistory(true, 1200);
      toast("已折叠并结束进程");
    }
  },
});
const killFoldedAction = (s) => ({
  label: "结束", tip: "结束该后台对话及子进程",
  run: async () => {
    try {
      await killSessionQuiet(s.id);
      loadHistory(true, 1200);
      toast("已结束后台对话");
    } catch (e) {
      toast("结束失败：" + e.message);
    }
  },
});
const unfoldAction = (kind, key) => ({ label: "取消折叠", tip: "放回原来的位置", run: () => setFolded(kind, key, false) });
async function restore(s) { // open a folded session: resume if exited, otherwise move back to 进行中
  const key = foldKey(s);
  if (!s.alive && s.conv_id && s.kind !== "shell") {
    const title = titleOf(s);
    const cwd = s.cwd;
    const kind = s.kind;
    const convId = s.conv_id;
    await killSessionQuiet(s.id).catch(() => {});
    await resume(kind, { id: convId, cwd, title });
    return;
  }
  await setFolded(s.kind, key, false);
  select(s.id);
}

let lastTreeKey = "";
function treeKey() {
  const now = Date.now() / 1000;
  return JSON.stringify([
    state.query, state.active, state.histVer || 0, state.open, state.resOpen, state.more, state.folded,
    state.sessions.map((s) => [
      s.id, s.kind, s.name, s.custom_name, s.cwd, s.alive, s.conv_id,
      s.alive && now - s.last_output < 2, s.alive ? ago(s.last_output) : "dead",
    ]),
  ]);
}

function renderTree(force = false) {
  const key = treeKey();
  if (!force && key === lastTreeKey) return;
  lastTreeKey = key;
  const nav = $("#tree");
  const prevScroll = nav.scrollTop;
  const q = state.query.trim().toLowerCase();
  const hit = (title, cwd) => !q || (title || "").toLowerCase().includes(q) || (cwd || "").toLowerCase().includes(q);
  const frag = document.createDocumentFragment();
  state.order = [];

  for (const [kind, label] of FOLDERS) {
    const mine = state.sessions.filter((s) => s.kind === kind);
    const shown = new Set(mine.filter((s) => s.alive && s.conv_id).map((s) => s.conv_id));
    const hist = state.history[kind] || [];
    const elsewhere = hist.filter((h) => h.live?.startsWith("pid:") && !shown.has(h.id));
    const resumable = hist.filter((h) => !h.live && !shown.has(h.id));
    const liveCount = mine.filter((s) => s.alive).length;
    const saved = new Set(hist.map((h) => h.id));
    const sessFolded = (s) => isFolded(kind, foldKey(s));
    // An exited session drops out once its conversation runs here again, or, when folded, once
    // 可恢复 already offers that conversation from the CLI's own history.
    const stale = (s) => !s.alive && s.conv_id && (shown.has(s.conv_id) || (sessFolded(s) && saved.has(s.conv_id)));
    const listed = mine.filter((s) => !stale(s) && hit(titleOf(s), s.cwd));

    // Folded sessions are listed in 可恢复 and keep running; opening one puts it back in 进行中.
    const liveItem = (s, inRes) => {
      const title = titleOf(s);
      const idx = inRes ? 0 : state.order.push(s);
      return item({
        cls: (s.alive ? "" : "dead") + (s.alive && Date.now() / 1000 - s.last_output < 2 ? " busy" : ""),
        kind, title, num: idx && idx <= 9 ? String(idx) : "", selected: state.view === "term" && s.id === state.active,
        meta: `${shortPath(s.cwd)} · ${s.alive ? (inRes ? "运行中 · " : "") + ago(s.last_output) : "已退出"}`,
        tip: `${title}\n${s.cmd}\n${s.cwd}${inRes ? (s.alive ? "\n点击放回「进行中」" : "\n点击重新恢复对话") : ""}`,
        onOpen: inRes ? () => restore(s) : () => select(s.id),
        action: inRes ? (s.alive ? killFoldedAction(s) : unfoldAction(kind, foldKey(s))) : foldSessionAction(s),
      });
    };
    const otherRow = (h, inRes) => item({
      cls: "other", kind, title: h.title, meta: `${shortPath(h.cwd || "")} · ${inRes ? "在其他终端运行" : ago(h.updated)}`,
      tip: `${h.title}\n正在别的终端里运行（${h.live}），这里只能另开一份\n${h.id}`,
      onOpen: () => {
        if (confirm("这个对话正在别的终端里运行。在这里再打开一份，两边会各写各的。仍然打开？")) resume(kind, h);
      },
      action: inRes ? unfoldAction(kind, h.id) : foldExternalAction(kind, h.id),
    });
    const resRow = (h) => item({
      cls: "resumable", kind, title: h.title, meta: `${shortPath(h.cwd || "?")} · ${ago(h.updated)}`,
      tip: `${h.title}\n${h.cwd || ""}\n点击恢复 · ${h.id}`, onOpen: () => resume(kind, h),
    });
    // 可恢复: what the user folded (latest first), then the CLI's saved conversations
    const foldPos = (key) => { const i = (state.folded[kind] || []).indexOf(key); return i < 0 ? 1e9 : i; };
    const restorable = [
      ...listed.filter(sessFolded).map((s) => ({ key: foldKey(s), row: () => liveItem(s, true) })),
      ...elsewhere.filter((h) => isFolded(kind, h.id) && hit(h.title, h.cwd)).map((h) => ({ key: h.id, row: () => otherRow(h, true) })),
    ].sort((a, b) => foldPos(a.key) - foldPos(b.key)).map((x) => x.row)
      .concat(resumable.filter((h) => hit(h.title, h.cwd)).map((h) => () => resRow(h)));

    const sec = el("section", "folder");
    const open = q ? true : !!state.open[kind];
    const head = el("div", "folder-head");
    const toggle = el("button", "folder-toggle");
    toggle.setAttribute("aria-expanded", String(open));
    toggle.append(el("span", "caret", "›"), el("span", `dot k-${kind}`), el("span", "folder-name", label));
    if (liveCount) toggle.append(el("span", "badge", String(liveCount)));
    toggle.onclick = () => { state.open[kind] = !open; savePrefs(); renderTree(true); };
    const add = el("button", "icon-btn add", "+");
    add.title = `新建 ${label} 对话`;
    add.setAttribute("aria-label", add.title);
    add.onclick = () => openNew(kind);
    head.append(toggle, add);
    sec.append(head);

    if (open) {
      const body = el("div", "folder-body");
      const live = el("ul", "sessions");
      live.setAttribute("role", "group");
      live.append(...listed.filter((s) => !sessFolded(s)).map((s) => liveItem(s, false)));
      if (live.children.length) body.append(live);
      else if (!q) body.append(el("p", "hint", kind === "shell" ? "没有打开的 Shell" : "没有进行中的对话"));

      // collapsible groups: build DOM rows lazily and only up to the visible page limit
      const group = (key, label, items, renderItem, emptyText) => {
        const det = el("details", "res");
        const prefKey = `${kind}:${key}`;
        det.open = q ? items.length > 0 : !!state.resOpen[prefKey];
        const sum = el("summary", null);
        sum.append(el("span", "caret", "›"), el("span", null, label), el("span", "count", String(items.length)));
        det.append(sum);
        const ul = el("ul", "sessions");
        ul.setAttribute("role", "group");
        det.append(ul);
        let filled = false;
        const fill = () => {
          if (filled) return;
          filled = true;
          const limit = state.more[prefKey] || PAGE;
          ul.append(...items.slice(0, limit).map(renderItem));
          if (items.length > limit) {
            const more = el("button", "more", `再显示 ${Math.min(PAGE, items.length - limit)} 条（共 ${items.length}）`);
            more.onclick = () => { state.more[prefKey] = limit + PAGE; renderTree(true); };
            det.append(more);
          }
          if (!items.length && emptyText) det.append(el("p", "hint", emptyText));
        };
        if (det.open) fill();
        sum.addEventListener("click", fill); // populate synchronously on click so UI/tests see rows immediately
        det.addEventListener("toggle", () => {
          if (det.open) fill();
          if (!q) { state.resOpen[prefKey] = det.open; savePrefs(); lastTreeKey = treeKey(); }
        });
        body.append(det);
      };
      const others = elsewhere.filter((h) => !isFolded(kind, h.id) && hit(h.title, h.cwd));
      if (others.length) group("other", "其他终端运行中", others, (h) => otherRow(h, false));
      if (kind !== "shell" || restorable.length) {
        group("res", "可恢复", restorable, (row) => row(), q ? "没有匹配的对话" : "没有可恢复的对话");
      }
      sec.append(body);
    }
    frag.append(sec);
  }
  nav.replaceChildren(frag);
  nav.scrollTop = prevScroll;
}

async function resume(kind, h) {
  if (isFolded(kind, h.id)) await setFolded(kind, h.id, false); // a reopened conversation goes back to 进行中
  try {
    const s = await api("api/sessions", { method: "POST", body: { kind, cwd: h.cwd || state.meta?.root, resume: h.id } });
    if (isFolded(kind, foldKey(s))) await setFolded(kind, foldKey(s), false);
    if (!byId(s.id)) state.sessions.push(s);
    state.open[kind] = true;
    select(s.id);
    toast(`已恢复：${h.title}`);
  } catch (e) {
    toast("恢复失败：" + e.message);
  }
}

function renderList() {
  // drop terminals of sessions that were removed
  for (const id of [...state.terms.keys()]) {
    if (!byId(id)) disposeTerm(id);
  }
  if (state.active && !byId(state.active)) state.active = null;
  // after a page load the remembered session has no terminal yet
  if (state.active && !state.terms.has(state.active)) { select(state.active, { keepView: state.view !== "term" }); return; }
  if (!state.active && state.sessions.length) {
    const unfolded = state.sessions.filter((s) => !isFolded(s.kind, foldKey(s)));
    const alive = unfolded.filter((s) => s.alive);
    const pick = alive.at(-1) || unfolded.at(-1);
    if (pick) {
      select(pick.id, { keepView: state.view !== "term" });
      return;
    }
  }
  renderTree();
  renderBar();
}

$("#search").addEventListener("input", (e) => { state.query = e.target.value; renderTree(); });
$("#search").addEventListener("keydown", (e) => { if (e.key === "Escape") { e.target.value = ""; state.query = ""; renderTree(); } });

function renderBar() {
  const inPersona = state.view === "persona";
  const inBrowser = state.view === "browser";
  const inWechat = state.view === "wechat";
  const inOverlay = inPersona || inBrowser || inWechat;
  $("#personaView").hidden = !inPersona;
  $("#browserView").hidden = !inBrowser;
  $("#wechatView").hidden = !inWechat;
  $("#terms").hidden = inOverlay;
  $("#personaBtn").setAttribute("aria-pressed", String(inPersona));
  $("#browserSideEntry").setAttribute("aria-pressed", String(inBrowser));
  $("#wechatSideEntry").setAttribute("aria-pressed", String(inWechat));
  if (inPersona) {
    $("#bar").hidden = true;
    $("#welcome").hidden = true;
    document.title = "Persona · webcli";
    return;
  }
  if (inBrowser) {
    $("#bar").hidden = true;
    $("#welcome").hidden = true;
    document.title = "浏览器 · webcli";
    return;
  }
  if (inWechat) {
    $("#bar").hidden = true;
    $("#welcome").hidden = true;
    document.title = "微信 · webcli";
    return;
  }
  const s = byId(state.active);
  $("#bar").hidden = !s;
  $("#welcome").hidden = !!s;
  if (!s) {
    document.title = "webcli";
    return;
  }
  $("#barDot").className = `dot k-${s.kind}`;
  $("#barName").textContent = titleOf(s);
  if ($("#barCwd").textContent !== s.cwd) {
    const cwd = document.createElement("bdi");
    cwd.textContent = s.cwd;
    $("#barCwd").replaceChildren(cwd);
  }
  $("#barStatus").textContent = s.alive
    ? (s.clients > 1 ? `${s.clients} 个窗口在看` : "")
    : `已退出 (${s.exit_code})`;
  $("#killBtn").textContent = s.alive ? "结束" : "移除";
  $("#restartBtn").hidden = s.alive;
  $("#transcriptBtn").hidden = s.kind !== "codex" || !s.conv_id;
  document.title = `${titleOf(s)} · webcli`;
}

const transcriptDlg = $("#transcriptDlg");
$("#transcriptBtn").onclick = async () => {
  const thread = byId(state.active)?.conv_id;
  if (!thread) return;
  const body = $("#transcriptBody");
  const controller = new AbortController();
  transcriptDlg.addEventListener("close", () => controller.abort(), { once: true });
  body.textContent = "正在读取对话…";
  transcriptDlg.showModal();
  try {
    const { data } = await runTool({ action: "transcript", thread }, { signal: controller.signal });
    if (controller.signal.aborted) return;
    if (!data.ok) throw new Error(data.error || "读取对话失败");
    body.replaceChildren();
    for (const { role, text } of data.messages) {
      const p = document.createElement("p");
      if (role === "user") p.className = "question";
      p.textContent = text;
      body.append(p);
    }
    if (!data.messages.length) body.textContent = "暂无文字记录";
    body.focus();
    body.scrollTop = body.scrollHeight;
  } catch (err) {
    if (!controller.signal.aborted) body.textContent = err.message;
  }
};

// ---------- terminals ----------
// ?nogl uses xterm's DOM renderer (for machines without a usable GPU, and headless tests)
const NOGL = new URLSearchParams(location.search).has("nogl");
const REPLAY_CHUNK = 32768; // 32 KiB slices so xterm's 12 ms WriteBuffer yields between chunks
const MAX_LIVE_TERMS = 6; // keep recent sessions instant, cap background WS + scrollback memory

function attachGl(t) {
  if (NOGL || t.gl) return;
  try {
    const gl = new WebglAddon.WebglAddon();
    gl.onContextLoss(() => { if (t.gl === gl) t.gl = null; try { gl.dispose(); } catch (_) {} });
    t.term.loadAddon(gl);
    t.gl = gl;
  } catch (_) { /* DOM renderer fallback */ }
}
function detachGl(t) {
  if (!t.gl) return;
  const gl = t.gl;
  t.gl = null;
  try { gl.dispose(); } catch (_) {}
}
function disposeTerm(id) {
  const t = state.terms.get(id);
  if (!t) return;
  state.terms.delete(id);
  const ws = t.ws;
  t.ws = null;
  ws?.close();
  t.ro?.disconnect();
  detachGl(t);
  t.term.dispose();
  t.el.remove();
}
function trimTerms() {
  if (state.terms.size <= MAX_LIVE_TERMS) return;
  const idle = [...state.terms.entries()]
    .filter(([id]) => id !== state.active)
    .sort((a, b) => a[1].lastUsed - b[1].lastUsed);
  while (state.terms.size > MAX_LIVE_TERMS && idle.length) {
    disposeTerm(idle.shift()[0]);
  }
}

function enableCodexScroll(el, term) {
  const updateScroll = () => el.classList.toggle("has-history", term.buffer.active.baseY > 0);
  term.onWriteParsed(updateScroll);
  term.onResize(updateScroll);

  // Trackpads report pixel deltas, including partial rows and large coalesced events.
  let remainder = 0;
  el.addEventListener("wheel", (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || !event.deltaY) return;
    const buffer = term.buffer.active;
    if (buffer.type !== "normal" || !buffer.baseY || term.modes.mouseTrackingMode !== "none") return;
    const screen = term.element.querySelector(".xterm-screen");
    const rowHeight = screen.getBoundingClientRect().height / term.rows;
    if (!rowHeight) return;
    event.preventDefault();
    event.stopPropagation();
    let lines = event.deltaY;
    if (event.deltaMode === WheelEvent.DOM_DELTA_PIXEL) lines /= rowHeight;
    if (event.deltaMode === WheelEvent.DOM_DELTA_PAGE) lines *= term.rows;
    if (lines * remainder < 0) remainder = 0;
    remainder += lines;
    const whole = Math.trunc(remainder);
    remainder -= whole;
    if (whole) term.scrollLines(whole);
  }, { capture: true, passive: false });
}

function makeTerm(id) {
  const el = document.createElement("div");
  el.className = "term on"; // visible while opening so xterm can measure the cell size
  $("#terms").append(el);
  const term = new Terminal({
    allowProposedApi: true,
    cursorBlink: true,
    fontFamily: getComputedStyle(document.documentElement).getPropertyValue("--font-mono"),
    fontSize: Number(localStorage.getItem("webcli.fontSize")) || 13,
    lineHeight: 1.15,
    scrollback: 20000,
    theme: THEMES[currentTheme()],
    macOptionIsMeta: true,
  });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.loadAddon(new Unicode11Addon.Unicode11Addon());
  term.unicode.activeVersion = "11";
  term.loadAddon(new ClipboardAddon.ClipboardAddon());
  term.loadAddon(new WebLinksAddon.WebLinksAddon((e, uri) => window.open(uri, "_blank", "noopener")));
  term.open(el);
  registerFileLinks(term, id);

  // Ctrl+Shift+C copies the selection, Ctrl+Shift+V pastes; app shortcuts pass through.
  term.attachCustomKeyEventHandler((e) => {
    if (e.type !== "keydown") return true;
    if (e.ctrlKey && e.shiftKey && e.code === "KeyC") {
      if (term.hasSelection()) navigator.clipboard?.writeText(term.getSelection()).then(() => toast("已复制"));
      return false;
    }
    if (e.ctrlKey && e.shiftKey && e.code === "KeyV") return false; // browser paste event handles it
    if (e.ctrlKey && e.shiftKey && !e.altKey && !e.metaKey && e.code === "KeyG") return false;
    if (e.altKey && !e.ctrlKey && (/^Digit[1-9]$/.test(e.code) || ["KeyN", "KeyB", "KeyO", "KeyP", "KeyG", "KeyW", "KeyV"].includes(e.code))) return false;
    return true;
  });

  const ro = new ResizeObserver(() => { if (el.classList.contains("on")) safeFit(t); });
  const t = { term, fit, el, ws: null, gl: null, ro, retry: 0, lastUsed: Date.now() };
  const sess = byId(id);
  if (sess?.kind === "codex") enableCodexScroll(el, term);
  el.dataset.starting = `正在启动 ${KIND_LABEL[sess?.kind] || ""}…`;
  term.onData((d) => send(t, { t: "i", d }));
  term.onBinary((d) => {
    const buf = Uint8Array.from(d, (c) => c.charCodeAt(0) & 255);
    if (t.ws?.readyState === 1) t.ws.send(buf);
  });
  term.onResize(({ cols, rows }) => send(t, { t: "r", c: cols, r: rows }));
  // Note: intentionally do not forward term.onTitleChange to the server; CLI spinners
  // (codex / claude) emit 10+ Hz OSC titles (and thousands during replay), while titleOf()
  // reads the conversation title from CLI history instead.
  ro.observe(el);
  state.terms.set(id, t);
  attach(id, t);
  return t;
}

function send(t, obj) {
  if (t.ws?.readyState === 1) t.ws.send(JSON.stringify(obj));
}
function safeFit(t) {
  try { t.fit.fit(); } catch (_) {}
}

function attach(id, t) {
  const ws = new WebSocket(WS_BASE + "ws/term/" + id);
  ws.binaryType = "arraybuffer";
  t.ws = ws;
  let first = true;
  ws.onmessage = (e) => {
    if (typeof e.data === "string") {
      const m = JSON.parse(e.data);
      if (m.t === "hello") {
        t.term.reset(); // server replays the whole buffer next
        safeFit(t);
        send(t, { t: "r", c: t.term.cols, r: t.term.rows });
      } else if (m.t === "replay_done") {
        t.term.write("", () => t.term.scrollToBottom());
      }
      return;
    }
    const bytes = new Uint8Array(e.data);
    const done = first ? () => t.term.scrollToBottom() : undefined;
    first = false;
    delete t.el.dataset.starting;
    if (bytes.length <= REPLAY_CHUNK) {
      t.term.write(bytes, done);
    } else {
      for (let off = 0; off < bytes.length; off += REPLAY_CHUNK) {
        const end = Math.min(off + REPLAY_CHUNK, bytes.length);
        t.term.write(bytes.subarray(off, end), end === bytes.length ? done : undefined);
      }
    }
  };
  ws.onopen = () => { t.retry = 0; };
  ws.onclose = (e) => {
    if (t.ws !== ws || !state.terms.has(id)) return;
    if (e.code === 4404) return; // session gone
    const s = byId(id);
    if (s && !s.alive) return;
    t.retry = Math.min(t.retry + 1, 6);
    setTimeout(() => state.terms.has(id) && attach(id, t), 400 * t.retry);
  };
}

function select(id, { keepView = false } = {}) {
  if (!keepView) state.view = "term";
  state.active = id;
  localStorage.setItem("webcli.active", id);
  let t = state.terms.get(id);
  if (!t) t = makeTerm(id);
  t.lastUsed = Date.now();
  for (const [tid, x] of state.terms) {
    if (tid !== id) detachGl(x);
    x.el.classList.toggle("on", tid === id);
  }
  attachGl(t);
  trimTerms();
  renderTree();
  if (!keepView) $("#app").classList.remove("side-open");
  renderBar();
  if (state.view === "term") {
    safeFit(t);
    t.term.focus();
  }
}

// ---------- files: paste / drop / pick -> upload to server -> paste the path into the CLI ----------
// claude and codex turn a pasted image path into an attachment ([Image #1]); for other files
// (PDF etc.) and for agy the path stays as text and the agent reads the file itself.
const MIME_EXT = { "image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp", "application/pdf": "pdf" };
const stamp = () => new Date().toISOString().replace(/\D/g, "").slice(0, 14);

async function uploadFiles(files) {
  const t = state.terms.get(state.active);
  const s = byId(state.active);
  const list = [...files].filter((f) => f.size > 0);
  if (!list.length) return;
  if (!t || !s?.alive) { toast("先打开一个运行中的会话"); return; }
  toast(`上传中：${list.length} 个文件…`);
  try {
    const paths = [];
    for (const f of list) {
      // pasted screenshots arrive as "image.png" or nameless
      const name = f.name && f.name !== "image.png" ? f.name : `paste-${stamp()}.${MIME_EXT[f.type] || "bin"}`;
      const res = await fetch(new URL("api/upload", BASE), {
        method: "POST", headers: { "X-Filename": encodeURIComponent(name) }, body: f,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      paths.push(data.path);
    }
    t.term.paste(paths.join(" ")); // one paste, so claude converts every image
    t.term.focus();
    toast(`已上传 ${paths.length} 个文件，路径已填进输入框`);
  } catch (e) {
    toast("上传失败：" + e.message);
  }
}

document.addEventListener("paste", (e) => {
  const files = e.clipboardData?.files;
  if (!files?.length || dlg.open || !e.target.closest?.(".term")) return;
  e.preventDefault();
  e.stopPropagation();
  uploadFiles(files);
}, true);

const hasFiles = (e) => e.dataTransfer?.types?.includes("Files");
// never let a dropped file navigate the page away
window.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
window.addEventListener("drop", (e) => { if (hasFiles(e)) e.preventDefault(); });
{
  const terms = $("#terms");
  let depth = 0;
  const off = () => { depth = 0; terms.classList.remove("drop"); };
  terms.addEventListener("dragenter", (e) => { if (hasFiles(e)) { depth++; terms.classList.add("drop"); } });
  terms.addEventListener("dragleave", () => { if (--depth <= 0) off(); });
  terms.addEventListener("drop", (e) => {
    off();
    if (e.dataTransfer?.files?.length) { e.preventDefault(); uploadFiles(e.dataTransfer.files); }
  });
}
$("#attachBtn").onclick = () => $("#fileInput").click();
$("#fileInput").onchange = (e) => { uploadFiles(e.target.files); e.target.value = ""; };

// Paths printed by the CLIs open in a new tab (PDF, images, html, text) via /api/file.
const escapeRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const absPathRe = () => {
  const root = (state.meta?.root || "").replace(/\/+$/, "");
  return root ? new RegExp(escapeRe(root) + "/[^\\s'\"`<>|()[\\]{}]+", "g") : null;
};
const REL_RE = /(?<![\w./~-])(?:\.{1,2}\/)?[\w\u4e00-\u9fff][\w.\-/\u4e00-\u9fff]*\.(?:pdf|png|jpe?g|gif|webp|svg|html?|md|csv|txt|log)(?![\w/])/gi;

function openFile(path) {
  window.open(new URL("api/file?path=" + encodeURIComponent(path), BASE), "_blank", "noopener");
}

function registerFileLinks(term, id) {
  term.registerLinkProvider({
    provideLinks(y, cb) {
      const line = term.buffer.active.getLine(y - 1);
      if (!line) return cb(undefined);
      // text of the row plus, for every UTF-16 unit, the cell column it sits in (CJK is 2 cells wide)
      let text = "";
      const col = [];
      for (let x = 0; x < line.length; x++) {
        const cell = line.getCell(x);
        if (!cell || cell.getWidth() === 0) continue;
        const ch = cell.getChars() || " ";
        for (let i = 0; i < ch.length; i++) col.push(x);
        text += ch;
      }
      const links = [];
      const add = (start, raw, resolve) => {
        const m = raw.replace(/[，。；：、！？…─━.,:;!?'")）】」』》]+$/, "");
        if (!m) return;
        const end = start + m.length - 1;
        if (links.some((l) => start <= l._end && end >= l._start)) return;
        links.push({
          _start: start, _end: end, text: m,
          range: { start: { x: col[start] + 1, y }, end: { x: col[end] + line.getCell(col[end]).getWidth(), y } },
          decorations: { underline: true, pointerCursor: true },
          activate: () => openFile(resolve(m)),
        });
      };
      const absRe = absPathRe();
      if (absRe) {
        for (const m of text.matchAll(absRe)) add(m.index, m[0], (p) => p);
      }
      const cwd = byId(id)?.cwd || state.meta?.root || "";
      if (cwd) {
        for (const m of text.matchAll(REL_RE)) add(m.index, m[0], (p) => cwd + "/" + p.replace(/^\.\//, ""));
      }
      cb(links.length ? links : undefined);
    },
  });
}

// ---------- new session dialog ----------
const dlg = $("#newDlg");
const form = $("#newForm");

function openNew(kind, preset = {}) {
  form.reset();
  $("#formErr").textContent = "";
  if (kind) form.kind.value = kind;
  const cur = byId(state.active);
  form.cwd.value = preset.cwd || cur?.cwd || state.meta?.recent?.[0] || state.meta?.root || "";
  if (preset.mode) form.mode.value = preset.mode;
  if (preset.args) form.args.value = preset.args;
  if (preset.name) form.name.value = preset.name;
  const chips = $("#recentChips");
  chips.replaceChildren();
  for (const d of (state.meta?.recent || []).slice(0, 6)) {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = shortPath(d);
    b.title = d;
    b.onclick = () => { form.cwd.value = d; preview(); form.cwd.focus(); };
    chips.append(b);
  }
  preview();
  dlg.showModal();
  form.cwd.focus();
  form.cwd.select();
}

function preview() {
  const k = form.kind.value;
  const cont = { claude: "-c", codex: "resume --last", agy: "-c", shell: "" }[k];
  const parts = [state.meta?.kinds?.[k]?.cmd || k];
  if (form.mode.value === "continue" && cont) parts.push(cont);
  if (form.args.value.trim()) parts.push(form.args.value.trim());
  $("#cmdPreview").textContent = `cd ${form.cwd.value} && ${parts.join(" ")}`;
  form.querySelector('[name=mode][value=continue]').disabled = k === "shell";
}
form.addEventListener("input", preview);

let completeTimer;
form.cwd.addEventListener("input", () => {
  clearTimeout(completeTimer);
  completeTimer = setTimeout(async () => {
    try {
      const { dirs } = await api("api/complete?q=" + encodeURIComponent(form.cwd.value));
      const dl = $("#cwdList");
      dl.replaceChildren(...dirs.map((d) => Object.assign(document.createElement("option"), { value: d + "/" })));
    } catch (_) {}
  }, 150);
});

form.addEventListener("submit", async (e) => {
  if (e.submitter?.value !== "ok") return;
  e.preventDefault();
  $("#createBtn").disabled = true;
  try {
    const s = await api("api/sessions", {
      method: "POST",
      body: {
        kind: form.kind.value,
        cwd: form.cwd.value.replace(/\/+$/, "") || "/",
        mode: form.mode.value,
        args: form.args.value,
        name: form.name.value,
      },
    });
    dlg.close();
    state.meta.recent = [s.cwd, ...state.meta.recent.filter((d) => d !== s.cwd)];
    if (!byId(s.id)) state.sessions.push(s);
    select(s.id);
  } catch (err) {
    $("#formErr").textContent = err.message;
  } finally {
    $("#createBtn").disabled = false;
  }
});

document.querySelectorAll("[data-kind]").forEach((b) => (b.onclick = () => openNew(b.dataset.kind)));

// ---------- bar actions ----------
$("#killBtn").onclick = async () => {
  const s = byId(state.active);
  if (!s) return;
  if (s.alive && !confirm(`结束「${titleOf(s)}」？进程会被终止，之后可以在「可恢复」里接着聊。`)) return;
  await api(`api/sessions/${s.id}`, { method: "DELETE" }).catch((e) => toast(e.message));
};
$("#restartBtn").onclick = () => {
  const s = byId(state.active);
  if (!s) return;
  if (s.conv_id && s.kind !== "shell") { resume(s.kind, { id: s.conv_id, cwd: s.cwd, title: titleOf(s) }); return; }
  openNew(s.kind, { cwd: s.cwd, mode: s.kind === "shell" ? "new" : "continue" });
};
$("#renameBtn").onclick = async () => {
  const s = byId(state.active);
  if (!s) return;
  const name = prompt("会话名称", titleOf(s));
  if (name && name.trim()) await api(`api/sessions/${s.id}`, { method: "PATCH", body: { name } }).catch((e) => toast(e.message));
};
const toggleSide = () => {
  const app = $("#app");
  if (matchMedia("(max-width: 760px)").matches) app.classList.toggle("side-open");
  else app.classList.toggle("side-hidden");
  setTimeout(() => { const t = state.terms.get(state.active); t && safeFit(t); }, 30);
};
$("#sideBtn").onclick = toggleSide;
$("#welcomeSideBtn").onclick = toggleSide;

// ---------- global shortcuts ----------
document.addEventListener("keydown", (e) => {
  if (state.view === "browser" && $("#browserScreen").contains(document.activeElement)) return;
  if (state.view === "wechat" && $("#wechatScreen").contains(document.activeElement)) return;
  const anyModal = transcriptDlg.open || dlg.open || $("#monDlg").open || $("#broadcastDlg").open || $("#personaDlg").open || $("#filesDlg").open || $("#pdfDlg").open;
  if (anyModal) return;
  if (e.ctrlKey && e.shiftKey && !e.altKey && !e.metaKey && e.code === "KeyG") { e.preventDefault(); openBroadcast(); return; }
  if (!e.altKey || e.ctrlKey || e.metaKey) return;
  if (e.code === "KeyN") { e.preventDefault(); openNew(byId(state.active)?.kind || "claude"); }
  else if (e.code === "KeyB") { e.preventDefault(); toggleSide(); }
  else if (e.code === "KeyO") { e.preventDefault(); openFiles(); }
  else if (e.code === "KeyP") { e.preventDefault(); openPdf(); }
  else if (e.code === "KeyG") { e.preventDefault(); openBroadcast(); }
  else if (e.code === "KeyW" && !$("#browserSideEntry").hidden) { e.preventDefault(); openBrowserView(); }
  else if (e.code === "KeyV" && !$("#wechatSideEntry").hidden) { e.preventDefault(); openWechatView(); }
  else if (/^Digit[1-9]$/.test(e.code)) {
    const s = state.order[Number(e.code.slice(5)) - 1];
    if (s) { e.preventDefault(); select(s.id); }
  }
}, true);

// font size: Ctrl + = / - (stored per browser)
document.addEventListener("keydown", (e) => {
  if (state.view === "browser" || state.view === "wechat") return;
  if (!e.ctrlKey || e.shiftKey || !["Equal", "Minus"].includes(e.code)) return;
  e.preventDefault();
  const size = Math.min(22, Math.max(10, (Number(localStorage.getItem("webcli.fontSize")) || 13) + (e.code === "Equal" ? 1 : -1)));
  localStorage.setItem("webcli.fontSize", size);
  for (const t of state.terms.values()) { t.term.options.fontSize = size; safeFit(t); }
}, true);

setInterval(renderTree, 30000); // refresh relative times
setInterval(() => { if (!document.hidden) loadHistory(); }, 15000);

// ---------- resource monitor (Pod cgroup CPU / memory + GPFS persistent storage) ----------
const HIST_N = 100; // ~5 minutes of samples
state.stats = null;
state.statsHist = [];
state.gpfs = null;
state.gpfsHist = [];
state.gpfsNative = false;
const GiB = 2 ** 30;
const TiB = 2 ** 40;
const fmtGiB = (b) => (b / GiB >= 10 ? (b / GiB).toFixed(0) : (b / GiB).toFixed(1));
const fmtMiB = (b) => (b >= GiB ? `${(b / GiB).toFixed(1)} GiB` : `${Math.round(b / 2 ** 20)} MiB`);
const fmtTiB = (b) => (b >= TiB ? `${(b / TiB).toFixed(1)} TiB` : `${fmtGiB(b)} GiB`);
const fmtRate = (bps) => {
  if (bps == null) return "…";
  if (bps >= 1024 * 1024) return `${(bps / (1024 * 1024)).toFixed(1)} MiB/s`;
  if (bps >= 1024) return `${(bps / 1024).toFixed(0)} KiB/s`;
  return `${Math.round(bps)} B/s`;
};
const fmtIops = (n) => (n == null ? "–" : n >= 1000 ? `${(n / 1000).toFixed(1)}k/s` : `${Math.round(n)}/s`);
const fmtMs = (ms, timeout) => (timeout ? ">2500ms 超时" : (ms == null ? "–" : (ms >= 100 ? `${Math.round(ms)}ms` : `${ms.toFixed(1)}ms`)));
const fmtCount = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(2)}B` : n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : String(n));
const level = (pct) => (pct >= 90 ? "crit" : pct >= 70 ? "warn" : "ok");
const LEVEL_TEXT = { ok: "", warn: "偏高", crit: "快满了" };

function setMeter(meter, pct, overrideLevel) {
  const lv = overrideLevel || level(pct);
  meter.dataset.level = lv;
  meter.firstElementChild.style.width = `${Math.min(100, Math.max(0, pct))}%`;
  meter.setAttribute("role", "meter");
  meter.setAttribute("aria-valuemin", "0");
  meter.setAttribute("aria-valuemax", "100");
  meter.setAttribute("aria-valuenow", String(Math.round(pct)));
  return lv;
}

function updateLoadChip() {
  const chip = $("#loadChip");
  const bChip = $("#broadcastChip");
  const sBtn = $("#sideBroadcastBtn");
  const pBtn = $("#personaBroadcastBtn");
  const hot = [];
  const warn = [];
  let alertLevel = "";
  const m = state.stats;
  if (m && m.cpu?.used != null) {
    const c = m.cpu, mem = m.mem;
    const cpuPct = (c.used / c.limit) * 100;
    const memPct = mem.limit ? (mem.used / mem.limit) * 100 : 0;
    if (level(cpuPct) === "crit" || (c.throttled || 0) > 20) {
      hot.push(`CPU ${c.used.toFixed(1)}/${+c.limit.toFixed(1)} 核`);
      alertLevel = "crit";
    } else if (cpuPct >= 75) {
      warn.push(`CPU ${cpuPct.toFixed(0)}%`);
      if (!alertLevel) alertLevel = "warn";
    }
    if (level(memPct) === "crit") {
      hot.push(`内存 ${fmtGiB(mem.used)}/${fmtGiB(mem.limit)} GiB`);
      alertLevel = "crit";
    } else if (memPct >= 75) {
      warn.push(`内存 ${fmtGiB(mem.used)}/${fmtGiB(mem.limit)} GiB`);
      if (!alertLevel) alertLevel = "warn";
    }
  }
  const g = state.gpfs;
  if (g && g.overload?.level === "crit") {
    const gd = g.blocked?.gpfs_d_threads || 0;
    const detail = gd ? `${gd} 线程阻塞` : (g.overload.reasons?.[0] || "响应极慢");
    hot.push(`GPFS 过载 (${detail})`);
  }
  chip.hidden = !hot.length;
  chip.textContent = hot.length ? `⚠ ${hot.join("，")}，终端会变卡` : "";
  chip.title = "开发机资源或持久盘 GPFS 负载过高，点开查看详情";

  const showBroadcast = !!alertLevel;
  const brief = (hot.filter((x) => !x.startsWith("GPFS"))[0] || warn[0] || "负载偏高");
  for (const b of [bChip, pBtn]) {
    if (!b) continue;
    b.hidden = !showBroadcast;
    if (showBroadcast) b.dataset.level = alertLevel;
  }
  if (sBtn) {
    sBtn.hidden = !showBroadcast;
    if (showBroadcast) {
      sBtn.dataset.level = alertLevel;
      sBtn.textContent = `⚠ ${brief} · 一键广播降载`;
    }
  }
  if ($("#broadcastDlg")?.open) updateBroadcastStatsPill();
}

function updateMonTooltip() {
  const parts = [];
  const m = state.stats;
  if (m && m.cpu?.used != null) {
    const cpuPct = (m.cpu.used / m.cpu.limit) * 100;
    const memPct = m.mem.limit ? (m.mem.used / m.mem.limit) * 100 : 0;
    parts.push(`CPU ${cpuPct.toFixed(0)}%，内存 ${memPct.toFixed(0)}%`);
  }
  const g = state.gpfs;
  if (g) {
    const ov = g.overload || {};
    const gd = g.blocked?.gpfs_d_threads || 0;
    const ioTxt = g.io?.read_bps != null ? `读 ${fmtRate(g.io.read_bps)} / 写 ${fmtRate(g.io.write_bps)}` : "";
    const lat = g.latency?.write_total_ms ?? g.latency?.meta_ms;
    parts.push(`GPFS ${ov.label || "正常"}${gd ? `（${gd} 阻塞线程）` : ""}${lat != null ? `，延迟 ${Math.round(lat)}ms` : ""}${ioTxt ? `，${ioTxt}` : ""}`);
  }
  $("#monBtn").title = (parts.join("；") || "资源监控") + "。点开查看详情";
}

function applyGpfsSample(g) {
  if (!g) return;
  state.gpfs = g;
  const ov = g.overload || { level: "ok", label: "正常", score: 0, reasons: [] };
  const io = g.io || {};
  const lat = g.latency || {};
  const ioMBs = ((io.read_bps || 0) + (io.write_bps || 0)) / (1024 * 1024);
  const latMs = lat.write_total_ms ?? lat.meta_ms ?? 0;
  state.gpfsHist.push({ t: g.time || Date.now() / 1000, ioMBs, latMs });
  if (state.gpfsHist.length > HIST_N) state.gpfsHist.shift();

  setMeter($("#gpfsMeter"), ov.score || 0, ov.level);
  const gd = g.blocked?.gpfs_d_threads || 0;
  if (ov.level === "crit" || ov.level === "warn") {
    $("#gpfsVal").textContent = gd ? `${ov.label}·${gd}D` : `${ov.label}·${Math.round(latMs)}ms`;
  } else {
    const cap = g.capacity?.used_pct != null ? `${Math.round(g.capacity.used_pct)}%` : "";
    const ms = lat.meta_ms != null ? `${Math.round(lat.meta_ms)}ms` : "";
    $("#gpfsVal").textContent = [ms, cap].filter(Boolean).join("·") || "正常";
  }
  updateMonTooltip();
  updateLoadChip();
  if ($("#monDlg").open) renderGpfsPanel();
}

function onStats(m) {
  state.stats = m;
  if (m.gpfs) {
    state.gpfsNative = true;
    stopGpfsFallbackPoll();
    applyGpfsSample(m.gpfs);
  }
  const c = m.cpu, mem = m.mem;
  if (c.used == null) return; // first sample has no rate yet
  const cpuPct = (c.used / c.limit) * 100;
  const memPct = mem.limit ? (mem.used / mem.limit) * 100 : 0;
  state.statsHist.push({ t: m.time, cpu: c.used, cpuLimit: c.limit, mem: mem.used / GiB, memLimit: mem.limit / GiB });
  if (state.statsHist.length > HIST_N) state.statsHist.shift();

  setMeter($("#cpuMeter"), cpuPct);
  setMeter($("#memMeter"), memPct);
  $("#cpuVal").textContent = `${c.used.toFixed(1)}/${+c.limit.toFixed(1)} 核`;
  $("#memVal").textContent = `${fmtGiB(mem.used)}/${fmtGiB(mem.limit)} GiB`;
  updateMonTooltip();
  updateLoadChip();

  if ($("#monDlg").open) renderMonPanel();
}

// Zero-restart fallback GPFS poller (used automatically until server.py is restarted with monitor.py's native gpfs push)
const gpfsFallback = { timer: null, busy: false, abort: null, prev: null, lastRw: null, lastRwAt: 0 };

function normalizeClientGpfs(snap) {
  const now = snap.time || Date.now() / 1000;
  const lat = { ...(snap.latency || {}) };
  if (lat.rw_time || lat.rw_timeout) {
    gpfsFallback.lastRw = {
      open_write_ms: lat.open_write_ms, fsync_ms: lat.fsync_ms, write_total_ms: lat.write_total_ms,
      read_ms: lat.read_ms, unlink_ms: lat.unlink_ms, roundtrip_ms: lat.roundtrip_ms,
      rw_timeout: lat.rw_timeout, rw_time: lat.rw_time,
    };
    gpfsFallback.lastRwAt = now;
  } else if (gpfsFallback.lastRw) {
    Object.assign(lat, gpfsFallback.lastRw);
  }

  const prev = gpfsFallback.prev;
  const dt = prev && now > prev.time ? now - prev.time : null;
  let readBps = null, writeBps = null, readIops = null, writeIops = null;
  let blkReadBps = null, blkWriteBps = null, blkRios = null, blkWios = null;
  let hostIowaitPct = null;

  const pidSess = new Map();
  for (const p of state.stats?.top || []) {
    if (p.session) pidSess.set(p.pid, [p.session, p.session_title || p.session]);
  }
  const convSess = new Map();
  for (const s of state.sessions || []) {
    if (s.conv_id) convSess.set(s.conv_id, [s.id, titleOf(s)]);
  }

  const nextProcs = new Map();
  let totR = 0, totW = 0, totSr = 0, totSw = 0;
  const rows = [];
  for (const p of snap.procs || []) {
    nextProcs.set(p.pid, [p.start, p.rchar, p.wchar, p.syscr, p.syscw]);
    const pp = prev?.procs?.get(p.pid);
    let rbps = 0, wbps = 0, iops = 0;
    if (dt && pp && pp[0] === p.start) {
      const dr = Math.max(0, p.rchar - pp[1]);
      const dw = Math.max(0, p.wchar - pp[2]);
      const dsr = Math.max(0, p.syscr - pp[3]);
      const dsw = Math.max(0, p.syscw - pp[4]);
      totR += dr; totW += dw; totSr += dsr; totSw += dsw;
      rbps = dr / dt; wbps = dw / dt; iops = (dsr + dsw) / dt;
    }
    const row = { ...p, read_bps: rbps, write_bps: wbps, iops };
    const hit = pidSess.get(p.pid) || (p.conv_id && convSess.get(p.conv_id));
    if (hit) { row.session = hit[0]; row.session_title = hit[1]; }
    rows.push(row);
  }
  if (dt) {
    readBps = totR / dt;
    writeBps = totW / dt;
    readIops = totSr / dt;
    writeIops = totSw / dt;
    if (prev.cg && snap.cgroup_io) {
      blkReadBps = Math.max(0, snap.cgroup_io.rbytes - prev.cg.rbytes) / dt;
      blkWriteBps = Math.max(0, snap.cgroup_io.wbytes - prev.cg.wbytes) / dt;
      blkRios = Math.max(0, snap.cgroup_io.rios - prev.cg.rios) / dt;
      blkWios = Math.max(0, snap.cgroup_io.wios - prev.cg.wios) / dt;
    }
    if (prev.host && snap.host) {
      const dtot = snap.host.total_ticks - prev.host.total_ticks;
      const diow = Math.max(0, snap.host.iowait_ticks - prev.host.iowait_ticks);
      hostIowaitPct = dtot > 0 ? Math.round((diow / dtot) * 10000) / 100 : 0;
    }
  }
  gpfsFallback.prev = { time: now, procs: nextProcs, cg: snap.cgroup_io, host: snap.host };

  rows.sort((a, b) =>
    (b.gpfs_d_threads - a.gpfs_d_threads)
    || (b.d_threads - a.d_threads)
    || ((b.read_bps + b.write_bps) - (a.read_bps + a.write_bps))
    || (b.iops - a.iops)
    || ((b.rchar + b.wchar) - (a.rchar + a.wchar)),
  );

  // Merge cached rw latency into overload status when this tick was a meta-only poll
  const overload = { ...(snap.overload || { level: "ok", label: "正常", score: 0, reasons: [] }), reasons: [...(snap.overload?.reasons || [])] };
  const bumpOv = (lv, pts, reason) => {
    overload.score = Math.max(overload.score || 0, pts);
    if (lv === "crit" || (lv === "warn" && overload.level === "ok")) overload.level = lv;
    if (reason && !overload.reasons.includes(reason)) overload.reasons.push(reason);
  };
  if (lat.rw_timeout) bumpOv("crit", 98, "GPFS 写入探针超时 (>2.5s)");
  else if (lat.write_total_ms != null) {
    if (lat.write_total_ms >= 500) bumpOv("crit", 92, `写入+fsync 过慢 (${Math.round(lat.write_total_ms)} ms)`);
    else if (lat.write_total_ms >= 150) bumpOv("warn", 68, `写入+fsync 偏慢 (${Math.round(lat.write_total_ms)} ms)`);
  }
  if (hostIowaitPct != null) {
    if (hostIowaitPct >= 35) bumpOv("crit", 85, `宿主机 iowait 极高 (${hostIowaitPct.toFixed(1)}%)`);
    else if (hostIowaitPct >= 15) bumpOv("warn", 58, `宿主机 iowait 偏高 (${hostIowaitPct.toFixed(1)}%)`);
  }
  overload.label = { ok: "正常", warn: "繁忙", crit: "过载" }[overload.level] || "正常";

  const prevIo = state.gpfs?.io;
  return {
    time: now,
    mount: snap.mount,
    capacity: snap.capacity,
    latency: lat,
    psi: snap.psi,
    host: { loadavg: snap.host?.loadavg || [], iowait_pct: hostIowaitPct ?? state.gpfs?.host?.iowait_pct ?? null },
    io: {
      read_bps: readBps ?? prevIo?.read_bps ?? null,
      write_bps: writeBps ?? prevIo?.write_bps ?? null,
      read_iops: readIops ?? prevIo?.read_iops ?? null,
      write_iops: writeIops ?? prevIo?.write_iops ?? null,
      blk_read_bps: blkReadBps ?? prevIo?.blk_read_bps ?? null,
      blk_write_bps: blkWriteBps ?? prevIo?.blk_write_bps ?? null,
      blk_rios: blkRios ?? prevIo?.blk_rios ?? null,
      blk_wios: blkWios ?? prevIo?.blk_wios ?? null,
    },
    blocked: snap.blocked,
    overload,
    top: rows.slice(0, 12),
  };
}

function stopGpfsFallbackPoll() {
  clearTimeout(gpfsFallback.timer);
  gpfsFallback.timer = null;
}

function scheduleGpfsFallback(delayMs) {
  stopGpfsFallbackPoll();
  if (state.gpfsNative || document.hidden) return;
  const wait = delayMs ?? ($("#monDlg").open ? 3500 : 12000);
  gpfsFallback.timer = setTimeout(() => pollGpfsFallback(), wait);
}

async function pollGpfsFallback({ probe, manual = false } = {}) {
  if (gpfsFallback.busy) return;
  if (!manual && (state.gpfsNative || document.hidden)) return;
  gpfsFallback.busy = true;
  const nowSec = Date.now() / 1000;
  const rwAge = nowSec - gpfsFallback.lastRwAt;
  const wantProbe = probe || (rwAge >= ($("#monDlg").open ? 18 : 60) ? "full" : "meta");
  const ctl = gpfsFallback.abort = new AbortController();
  try {
    const { data } = await runTool({ action: "gpfs", probe: wantProbe }, { signal: ctl.signal, label: "gpfs" });
    if (ctl.signal.aborted || !data?.ok || !data.gpfs) return;
    applyGpfsSample(normalizeClientGpfs(data.gpfs));
    if (manual) {
      const lt = state.gpfs?.latency;
      toast(lt?.rw_timeout ? "GPFS 探测超时 (>2.5s)" : `GPFS 探测完成：写+fsync ${fmtMs(lt?.write_total_ms)} · 读 ${fmtMs(lt?.read_ms)}`);
    }
  } catch (e) {
    if (manual && e.name !== "AbortError") toast("GPFS 探测失败：" + e.message);
  } finally {
    gpfsFallback.busy = false;
    if (gpfsFallback.abort === ctl) gpfsFallback.abort = null;
    if (!state.gpfsNative && !document.hidden) scheduleGpfsFallback();
  }
}

function renderGpfsPanel() {
  const g = state.gpfs;
  if (!g) return;
  const ov = g.overload || { level: "ok", label: "正常", score: 0, reasons: [] };
  const mnt = g.mount || {};
  $("#gpfsMount").textContent = [mnt.mount, mnt.fstype ? `(${mnt.fstype}${mnt.device ? " " + mnt.device : ""})` : ""].filter(Boolean).join(" ");
  const pill = $("#gpfsStatePill");
  pill.dataset.level = ov.level;
  pill.textContent = `${ov.label} · 指数 ${ov.score}%`;
  $("#gpfsReasons").textContent = ov.reasons?.length ? ov.reasons.join(" · ") : "延迟与阻塞线程均在正常范围";
  $("#gpfsReasons").title = $("#gpfsReasons").textContent;

  const io = g.io || {};
  $("#gpfsIoHero").textContent = io.read_bps == null
    ? "采样中…"
    : `读 ${fmtRate(io.read_bps)}  ·  写 ${fmtRate(io.write_bps)}`;
  $("#gpfsIoSub").textContent = `IOPS：读 ${fmtIops(io.read_iops)} · 写 ${fmtIops(io.write_iops)}  |  本地盘块 I/O：读 ${fmtRate(io.blk_read_bps)} / 写 ${fmtRate(io.blk_write_bps)}`;
  const psi = g.psi || {};
  const iow = g.host?.iowait_pct != null ? `${g.host.iowait_pct.toFixed(1)}%` : "–";
  const la = g.host?.loadavg?.length ? g.host.loadavg[0].toFixed(0) : "–";
  $("#gpfsPsiSub").textContent = `Pod IO 压力 (PSI)：some ${psi.some10 ?? "–"}% / full ${psi.full10 ?? "–"}% · 宿主机 iowait ${iow} · load ${la}`;
  const ioMax = Math.max(10, ...state.gpfsHist.map((h) => h.ioMBs));
  sparkline($("#gpfsIoSpark"), state.gpfsHist.map((h) => ({ t: h.t, v: h.ioMBs })), ioMax, "MiB/s");

  const lat = g.latency || {};
  const blk = g.blocked || {};
  setMeter($("#gpfsMeterBig"), ov.score || 0, ov.level);
  $("#gpfsLoadHero").textContent = `${ov.label}  ·  过载指数 ${ov.score}%${blk.gpfs_d_threads ? `  ·  ${blk.gpfs_d_threads} 阻塞线程` : ""}`;
  const wcStr = (blk.wchans || []).slice(0, 3).map((w) => `${w.name}×${w.count}`).join(", ");
  $("#gpfsLatSub").textContent = `元数据 ${fmtMs(lat.meta_ms, lat.meta_timeout)} · 写+fsync ${fmtMs(lat.write_total_ms, lat.rw_timeout)}`
    + (lat.fsync_ms != null ? ` (fsync ${fmtMs(lat.fsync_ms)})` : "")
    + (lat.read_ms != null ? ` · 读 ${fmtMs(lat.read_ms)}` : "")
    + (wcStr ? `  |  D 状态：${blk.d_procs} 进程 / ${blk.d_threads} 线程 (${wcStr})` : `  |  D 状态：0`);
  const cap = g.capacity;
  $("#gpfsCapSub").textContent = cap
    ? `容量：${fmtTiB(cap.used)} / ${fmtTiB(cap.total)} (${cap.used_pct}%) · 可用 ${fmtTiB(cap.avail)}  |  Inode：${fmtCount(cap.inodes_used)} / ${fmtCount(cap.inodes_total)} (${cap.inodes_pct}%)`
    : "容量：statvfs 暂不可用";
  sparkline($("#gpfsLatSpark"), state.gpfsHist.map((h) => ({ t: h.t, v: h.latMs })), 150, "ms");

  const td = (text, cls) => el("td", cls, text);
  const tbody = $("#gpfsTable tbody");
  const rows = g.top || [];
  if (!rows.length) {
    const tr = el("tr");
    const cell = td("暂无活跃 GPFS I/O 或阻塞进程", "cmd");
    cell.colSpan = 7;
    tr.append(cell);
    tbody.replaceChildren(tr);
    return;
  }
  tbody.replaceChildren(...rows.map((p) => {
    const tr = el("tr");
    const stCell = el("td");
    const badgeCls = p.gpfs_d_threads >= 3 ? "crit" : (p.d_threads > 0 ? "warn" : "");
    const badgeText = p.d_threads > 0 ? `D×${p.d_threads} ${p.wchan || ""}`.trim() : "正常";
    const badge = el("span", "gpfs-blk " + badgeCls, badgeText);
    badge.title = p.d_threads > 0 ? `${p.d_threads} 个线程处于不可中断睡眠 (D)，wchan=${p.wchan}` : "无 D 状态阻塞";
    stCell.append(badge);
    const cmd = td(p.cmd, "cmd");
    cmd.title = `${p.cmd}\n累计读 ${fmtMiB(p.rchar || 0)} · 累计写 ${fmtMiB(p.wchar || 0)}`;
    const sess = el("td");
    if (p.session) {
      const b = el("button", "link", p.session_title || p.session);
      b.onclick = () => { $("#monDlg").close(); select(p.session); };
      sess.append(b);
    } else sess.textContent = p.group;
    tr.append(
      stCell,
      td(fmtRate(p.read_bps), "num"),
      td(fmtRate(p.write_bps), "num"),
      td(fmtIops(p.iops), "num"),
      td(String(p.pid), "num"),
      cmd,
      sess,
    );
    return tr;
  }));
}

function sparkline(box, points, limit, unit) {
  // one series, its own title names it; the dashed line is the Pod's limit
  const W = 300, H = 56, pad = 2;
  const max = Math.max(limit, ...points.map((p) => p.v)) || 1;
  const x = (i) => pad + (i / Math.max(1, HIST_N - 1)) * (W - 2 * pad);
  const y = (v) => H - pad - (v / max) * (H - 2 * pad);
  const off = HIST_N - points.length;
  const line = points.map((p, i) => `${x(i + off).toFixed(1)},${y(p.v).toFixed(1)}`).join(" ");
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("role", "img");
  const last = points.at(-1);
  svg.setAttribute("aria-label", `最近 ${points.length * 3} 秒走势，当前 ${last ? last.v.toFixed(1) : 0} ${unit}，上限 ${limit.toFixed(0)} ${unit}`);
  const mk = (tag, attrs) => { const e = document.createElementNS(ns, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); svg.append(e); return e; };
  mk("line", { x1: 0, x2: W, y1: y(limit), y2: y(limit), class: "spark-limit" });
  if (points.length > 1) {
    mk("polygon", { points: `${x(off)},${H - pad} ${line} ${x(HIST_N - 1)},${H - pad}`, class: "spark-area" });
    mk("polyline", { points: line, class: "spark-line" });
  }
  const cross = mk("line", { x1: 0, x2: 0, y1: 0, y2: H, class: "spark-cross", visibility: "hidden" });
  const tip = el("div", "spark-tip");
  tip.hidden = true;
  box.replaceChildren(svg, tip);
  // hover: crosshair + value at the nearest sample (the hit area is the whole chart)
  svg.addEventListener("pointermove", (e) => {
    const r = svg.getBoundingClientRect();
    const i = Math.round(((e.clientX - r.left) / r.width) * (HIST_N - 1)) - off;
    const p = points[Math.min(points.length - 1, Math.max(0, i))];
    if (!p) return;
    const px = x(points.indexOf(p) + off);
    cross.setAttribute("x1", px); cross.setAttribute("x2", px); cross.setAttribute("visibility", "visible");
    tip.hidden = false;
    tip.textContent = `${new Date(p.t * 1000).toLocaleTimeString("zh-CN", { hour12: false })} · ${p.v.toFixed(1)} ${unit}`;
    tip.style.left = `${Math.min(r.width - 110, Math.max(0, (px / W) * r.width - 55))}px`;
  });
  svg.addEventListener("pointerleave", () => { cross.setAttribute("visibility", "hidden"); tip.hidden = true; });
}

function renderMonPanel() {
  renderGpfsPanel();
  const m = state.stats;
  if (!m || m.cpu.used == null) return;
  const c = m.cpu, mem = m.mem;
  const cpuPct = (c.used / c.limit) * 100, memPct = (mem.used / mem.limit) * 100;
  const lvC = setMeter($("#cpuMeterBig"), cpuPct), lvM = setMeter($("#memMeterBig"), memPct);
  $("#cpuHero").textContent = `${c.used.toFixed(2)} / ${+c.limit.toFixed(1)} 核  ·  ${cpuPct.toFixed(0)}%${LEVEL_TEXT[lvC] ? "  ⚠ " + LEVEL_TEXT[lvC] : ""}`;
  $("#memHero").textContent = `${fmtGiB(mem.used)} / ${fmtGiB(mem.limit)} GiB  ·  ${memPct.toFixed(0)}%${LEVEL_TEXT[lvM] ? "  ⚠ " + LEVEL_TEXT[lvM] : ""}`;
  $("#cpuSub").textContent = `被限流 ${(c.throttled || 0).toFixed(0)}% 的时间片 · 等 CPU 的压力 ${c.pressure ?? "–"}%`;
  $("#memSub").textContent = `内存压力 ${mem.pressure ?? "–"}% · ${m.procs} 个进程`;
  $("#monSub").textContent = `更新于 ${new Date(m.time * 1000).toLocaleTimeString("zh-CN", { hour12: false })}`;
  sparkline($("#cpuSpark"), state.statsHist.map((h) => ({ t: h.t, v: h.cpu })), c.limit, "核");
  sparkline($("#memSpark"), state.statsHist.map((h) => ({ t: h.t, v: h.mem })), mem.limit / GiB, "GiB");

  const td = (text, cls) => { const e = el("td", cls, text); return e; };
  const gb = $("#grpTable tbody");
  const maxCpu = Math.max(1, ...m.groups.map((g) => g.cpu));
  gb.replaceChildren(...m.groups.slice(0, 12).map((g) => {
    const tr = el("tr");
    const share = el("td", "num");
    const bar = el("span", "cell-bar");
    bar.style.width = `${(g.cpu / maxCpu) * 40}px`; // relative to the busiest category
    share.append(bar, document.createTextNode(`${g.cpu.toFixed(1)}%`));
    tr.append(td(g.name), share, td(fmtMiB(g.rss), "num"), td(String(g.n), "num"));
    return tr;
  }));
  const tb = $("#topTable tbody");
  tb.replaceChildren(...m.top.map((p) => {
    const tr = el("tr");
    const cmd = td(p.cmd, "cmd");
    cmd.title = p.cmd;
    const sess = el("td");
    if (p.session) {
      const b = el("button", "link", p.session_title || p.session);
      b.onclick = () => { $("#monDlg").close(); select(p.session); };
      sess.append(b);
    } else sess.textContent = p.group;
    tr.append(td(`${p.cpu.toFixed(1)}%`, "num"), td(fmtMiB(p.rss), "num"), td(String(p.pid), "num"), cmd, sess);
    return tr;
  }));
}

const openMon = () => {
  $("#monDlg").showModal();
  renderMonPanel();
  if (!state.gpfsNative) pollGpfsFallback({ probe: "full" });
};
$("#monBtn").onclick = openMon;
$("#loadChip").onclick = openMon;
$("#monClose").onclick = () => $("#monDlg").close();
$("#monDlg").addEventListener("click", (e) => { if (e.target === $("#monDlg")) $("#monDlg").close(); });
$("#monDlg").addEventListener("close", () => { if (!state.gpfsNative && !document.hidden) scheduleGpfsFallback(12000); });
$("#gpfsProbeBtn").onclick = async () => {
  const btn = $("#gpfsProbeBtn");
  btn.disabled = true;
  btn.textContent = "探测中…";
  try {
    await pollGpfsFallback({ probe: "full", manual: true });
  } finally {
    btn.disabled = false;
    btn.textContent = "立即探测延迟";
  }
};
document.addEventListener("visibilitychange", () => {
  if (document.hidden) stopGpfsFallbackPoll();
  else if (!state.gpfsNative) scheduleGpfsFallback(1500);
});

// ---------- Persona ----------
const personaDlg = $("#personaDlg");
const persona = {
  sessions: [], selected: null, busy: false, doctorLoaded: false, diagLoaded: false,
  editing: null, scopeEdit: null, signature: null, generation: 0,
  request: null, diagReq: null, outputReq: null, timer: null, justClosed: false,
  diagData: null, recoverTimer: null,
};
const personaStates = {
  connected: "已连接", disconnected: "未连接", connecting: "连接中",
  listening: "等待连接", initializing: "初始化中", pending: "排队中",
  degraded: "部分异常", muted: "未配置",
  ok: "通过", warn: "有提醒", error: "异常", failed: "未通过",
  idle: "空闲", done: "已完成", working: "运行中", running: "运行中",
  blocked: "等待确认", unknown: "未知",
};
const personaModes = { passive: "被动模式", active: "主动模式" };
const personaActions = {
  prompt: { submit: "发送 Prompt", success: "消息已提交给 Agent" },
  rename: { submit: "保存名称", success: "已重命名" },
  focus: { success: "已在 herdr 中聚焦" },
  close: { submit: "确认结束", success: "已结束 Agent" },
};
const personaV2 = () => (state.meta?.persona_version || 1) >= 2;
const personaTitle = (a) => a.terminal_title_stripped || a.terminal_title;
const personaName = (a) => a.name || personaTitle(a) || KIND_LABEL[a.agent] || a.agent || a.pane_id;
const personaLabel = (obj, kind) => obj.label || `${kind} ${obj.number ?? obj.workspace_id ?? obj.tab_id ?? ""}`;
const personaReady = (a) => ["idle", "done"].includes(a?.agent_status);
const personaIdentity = (a) => ({ terminal_id: a.terminal_id, agent: a.agent });
const personaAgentKey = (sid, a) => `${sid}/${a.pane_id}/${a.terminal_id}`;

function personaBadge(status, label = personaStates[status] || status || "未知") {
  const node = el("span");
  const dot = el("i", "dot persona-state");
  dot.dataset.state = status || "";
  dot.setAttribute("aria-hidden", "true");
  node.append(dot, label);
  return node;
}

function personaAgentBadges(a) {
  const kind = el("span");
  kind.append(el("i", `dot k-${a.agent || "shell"}`), KIND_LABEL[a.agent] || a.agent || "Agent");
  const nodes = [kind, personaBadge(a.agent_status)];
  if (a.focused) nodes.push(el("span", "", "已聚焦"));
  return nodes;
}

function personaSelection() {
  const sel = persona.selected;
  if (!sel) return [null, null];
  const s = persona.sessions.find((s) => s.id === sel.session);
  const a = s?.agents?.find((a) => a.pane_id === sel.id && a.terminal_id === sel.terminal_id && a.agent === sel.agent);
  return [s || null, a || null];
}

function personaAllAgents() {
  const out = [];
  for (const s of persona.sessions) {
    for (const a of s.agents || []) out.push([s, a]);
  }
  return out;
}

function personaFeedback(text = "", error = false) {
  const p = $("#personaFeedback");
  p.textContent = text;
  p.dataset.error = String(error);
}

function closePersonaEditor() {
  $("#personaEditor").hidden = true;
  $("#personaRenameInput").value = "";
  $("#personaPromptInput").value = "";
  persona.editing = null;
}

function closePersonaScopeEditor() {
  $("#personaScopeEditor").hidden = true;
  $("#personaScopeInput").value = "";
  persona.scopeEdit = null;
}

function openPersonaScopeEditor(session, kind, id, current) {
  if (persona.busy) return;
  closePersonaEditor();
  persona.scopeEdit = { session, kind, id, current: current || "" };
  $("#personaScopeLabel").textContent = kind === "workspace" ? "重命名工作区" : "重命名标签页";
  const input = $("#personaScopeInput");
  input.value = current || "";
  $("#personaScopeEditor").hidden = false;
  input.focus();
  input.select();
}

function openPersonaEditor(action, a) {
  if (persona.busy || !a) return;
  closePersonaScopeEditor();
  closePersonaEditor();
  persona.editing = action;
  const rename = $("#personaRenameInput");
  const promptInput = $("#personaPromptInput");
  const confirmEl = $("#personaConfirm");
  const submit = $("#personaSubmit");
  $("#personaEditor").hidden = false;
  $("#personaEditorField").hidden = action === "close";
  $("#personaEditorLabel").textContent = action === "rename"
    ? "Agent 名称（小写字母开头，最多 32 字）"
    : "发给 Agent 的消息";
  rename.hidden = action !== "rename";
  promptInput.hidden = action !== "prompt";
  if (action === "rename") rename.value = a.name || "";
  confirmEl.hidden = action !== "close";
  confirmEl.textContent = `结束「${personaName(a)}」会关闭它在 herdr 中的终端。`;
  submit.className = `btn ${action === "close" ? "danger" : "primary"}`;
  submit.textContent = personaActions[action].submit;
  updatePersonaButtons();
  if (action === "rename") { rename.focus(); rename.select(); }
  else if (action === "prompt") promptInput.focus();
  else $("#personaCancel").focus();
}

function updatePersonaButtons() {
  const [, a] = personaSelection();
  const ready = personaReady(a);
  const v2 = personaV2();
  const promptBtn = $("#personaPromptBtn");
  promptBtn.disabled = persona.busy || !a || !ready;
  promptBtn.title = a && !ready ? "Agent 空闲或完成后可发送" : "";
  $("#personaRenameBtn").disabled = persona.busy || !a;
  $("#personaFocusBtn").disabled = persona.busy || !a;
  const closeBtn = $("#personaCloseBtn");
  closeBtn.disabled = persona.busy || !a || !v2;
  closeBtn.title = v2 ? "" : "重启 webcli 后可用";
  for (const b of $("#personaTree").querySelectorAll(".btn")) b.disabled = persona.busy;
  for (const node of $("#personaScopeEditor").querySelectorAll("button, input")) node.disabled = persona.busy;
  for (const node of $("#personaEditor").querySelectorAll("button, input, textarea")) node.disabled = persona.busy;
  if (!persona.busy && persona.editing === "prompt" && a && !ready) {
    $("#personaSubmit").disabled = true;
  }
}

function renderPersonaDetail() {
  const [s, a] = personaSelection();
  $("#personaEmpty").hidden = !!a;
  $("#personaAgent").hidden = !a;
  const key = a ? personaAgentKey(s.id, a) : null;
  for (const b of $("#personaTree").querySelectorAll(".persona-row")) {
    b.setAttribute("aria-pressed", String(b.dataset.key === key));
  }
  if (a) {
    const w = s.workspaces.find((w) => w.workspace_id === a.workspace_id);
    const t = s.tabs.find((t) => t.tab_id === a.tab_id);
    $("#personaDetailMeta").replaceChildren(...personaAgentBadges(a));
    $("#personaAgentName").textContent = personaName(a);
    const termTitle = personaTitle(a) || "";
    const titleEl = $("#personaTerminalTitle");
    titleEl.textContent = termTitle;
    titleEl.hidden = !termTitle || termTitle === personaName(a);
    const cwdEl = $("#personaCwd");
    cwdEl.textContent = a.cwd || "";
    cwdEl.hidden = !a.cwd;
    const scopeText = [w && personaLabel(w, "工作区"), t && personaLabel(t, "标签页")].filter(Boolean).join(" · ");
    const scopeEl = $("#personaScopeMeta");
    scopeEl.textContent = scopeText;
    scopeEl.hidden = !scopeText;
    const todoEl = $("#personaTodo");
    todoEl.textContent = a.persona_todo ? `任务 · ${a.persona_todo}` : "";
    todoEl.hidden = !a.persona_todo;
  }
  updatePersonaButtons();
}

function cancelPersonaOutput() {
  persona.outputReq?.abort();
  persona.outputReq = null;
}

async function loadPersonaOutput() {
  const [s, a] = personaSelection();
  const screen = $("#personaOutput");
  const msg = $("#personaOutputMessage");
  if (!a) return;
  if (!personaV2()) {
    screen.hidden = true;
    msg.hidden = false;
    msg.textContent = "重启 webcli 服务后可查看实时终端输出。";
    return;
  }
  if (!personaVisible() || persona.outputReq) return;
  const req = persona.outputReq = new AbortController();
  const panePath = a.pane_id.split(":").map(encodeURIComponent).join(":");
  const path = `api/persona/${encodeURIComponent(s.id)}/${panePath}/${encodeURIComponent(a.terminal_id)}`;
  try {
    const { output } = await api(path, { signal: req.signal });
    if (req.signal.aborted) return;
    const follow = screen.hidden || screen.scrollTop + screen.clientHeight >= screen.scrollHeight - 4;
    screen.hidden = !output?.trim();
    msg.hidden = !screen.hidden;
    if (screen.hidden) msg.textContent = "终端暂无输出。";
    if (screen.textContent !== output) {
      const top = screen.scrollTop;
      screen.textContent = output;
      screen.scrollTop = follow ? screen.scrollHeight : top;
    }
  } catch (e) {
    if (req.signal.aborted) return;
    screen.hidden = true;
    msg.hidden = false;
    msg.textContent = `无法读取终端：${e.message}`;
  } finally {
    if (persona.outputReq === req) persona.outputReq = null;
  }
}

function selectPersonaAgent(sessionId, a, { user = false } = {}) {
  const next = a ? { session: sessionId, id: a.pane_id, terminal_id: a.terminal_id, agent: a.agent } : null;
  const prevKey = persona.selected ? `${persona.selected.session}/${persona.selected.id}/${persona.selected.terminal_id}` : null;
  const nextKey = next ? `${next.session}/${next.id}/${next.terminal_id}` : null;
  const changed = prevKey !== nextKey;
  persona.selected = next;
  renderPersonaDetail();
  if (changed) {
    cancelPersonaOutput();
    closePersonaEditor();
    if (user) personaFeedback();
    const screen = $("#personaOutput");
    const msg = $("#personaOutputMessage");
    screen.textContent = "";
    screen.hidden = true;
    msg.hidden = !next;
    if (next) {
      msg.textContent = personaV2() ? "正在读取终端…" : "重启 webcli 服务后可查看实时终端输出。";
      loadPersonaOutput();
      if (user && matchMedia("(max-width: 760px)").matches) {
        $("#personaDetail").scrollIntoView({ block: "nearest" });
      }
    }
  }
}

function renderPersonaTree() {
  const tree = $("#personaTree");
  const scroll = tree.scrollTop;
  const previous = new Map([...tree.querySelectorAll("details")].map((g) => [g.dataset.target, g.open]));
  const focus = document.activeElement?.dataset.target || document.activeElement?.dataset.key;
  tree.replaceChildren();
  const totalAgents = personaAllAgents().length;
  $("#personaCount").textContent = `${totalAgents} 个 Agent`;
  if (!persona.sessions.length) {
    tree.append(el("p", "persona-empty", "未找到 Persona 的 herdr 会话。"));
    return;
  }
  for (const s of persona.sessions) {
    const section = el("section", "persona-session");
    section.append(el("h4", "", s.id));
    if (s.error) section.append(el("p", "form-err", s.error));
    else if (!s.workspaces.length) section.append(el("p", "tile-sub", "暂无工作区。"));
    for (const w of s.workspaces || []) {
      const group = el("details", "persona-workspace");
      group.dataset.target = `${s.id}/${w.workspace_id}`;
      const summary = el("summary", "", personaLabel(w, "工作区"));
      summary.dataset.target = group.dataset.target;
      const tabs = el("div", "persona-tabs");
      const renameWorkspace = el("button", "btn ghost", "重命名工作区");
      renameWorkspace.type = "button";
      renameWorkspace.onclick = () => openPersonaScopeEditor(s.id, "workspace", w.workspace_id, w.label);
      tabs.append(renameWorkspace);
      const agents = (s.agents || []).filter((a) => a.workspace_id === w.workspace_id);
      group.open = previous.get(group.dataset.target) ?? !!agents.length;
      for (const t of (s.tabs || []).filter((t) => t.workspace_id === w.workspace_id)) {
        const row = el("div", "persona-tab");
        const label = personaLabel(t, "标签页");
        const renameTab = el("button", "btn ghost", "重命名");
        renameTab.type = "button";
        renameTab.setAttribute("aria-label", `重命名标签页 ${label}`);
        renameTab.onclick = () => openPersonaScopeEditor(s.id, "tab", t.tab_id, t.label);
        row.append(el("span", "", label), renameTab);
        tabs.append(row);
        for (const a of agents.filter((a) => a.tab_id === t.tab_id)) {
          const b = el("button", "persona-row");
          b.type = "button";
          b.dataset.key = personaAgentKey(s.id, a);
          const meta = el("span", "persona-agent-meta");
          meta.append(...personaAgentBadges(a));
          const title = el("strong", "", personaName(a));
          title.title = title.textContent;
          b.append(meta, title);
          if (a.cwd) {
            const p = el("span", "persona-path", shortPath(a.cwd));
            p.title = a.cwd;
            b.append(p);
          }
          if (a.persona_todo) {
            const todo = el("span", "persona-agent-todo", a.persona_todo);
            todo.title = a.persona_todo;
            b.append(todo);
          }
          b.onclick = () => { if (!persona.busy) selectPersonaAgent(s.id, a, { user: true }); };
          tabs.append(b);
        }
      }
      group.append(summary, tabs);
      section.append(group);
    }
    tree.append(section);
  }
  tree.scrollTop = scroll;
  if (focus) {
    [...tree.querySelectorAll("summary, .persona-row")]
      .find((node) => node.dataset.target === focus || node.dataset.key === focus)?.focus({ preventScroll: true });
  }
}

function renderPersonaDoctor(data) {
  const docEl = $("#personaDoctor");
  const metaEl = $("#personaDoctorMeta");
  const details = $("#personaChecks");
  const list = $("#personaCheckList");
  list.replaceChildren();
  const warnings = data.warnings || 0;
  const failed = data.failed ?? Math.max(0, (data.total || 0) - (data.passed || 0) - warnings);
  const stateKey = !data.ok ? "failed" : (warnings > 0 ? "warn" : "ok");
  const label = !data.ok ? "未通过" : (warnings > 0 ? "通过，有提醒" : "通过");
  docEl.replaceChildren(personaBadge(stateKey, label));
  const parts = [`${data.passed} / ${data.total} 项通过`, `${warnings} 项提醒`];
  if (failed > 0) parts.push(`${failed} 项失败`);
  metaEl.textContent = parts.join(" · ");
  const checks = Array.isArray(data.checks) ? data.checks : [];
  details.hidden = !checks.length;
  if (checks.length) {
    const rank = { failed: 0, error: 0, warn: 1, ok: 2 };
    const ordered = [...checks].sort((a, b) => (rank[a.status] ?? 1) - (rank[b.status] ?? 1));
    for (const c of ordered) {
      const li = el("li");
      li.dataset.status = c.status || "";
      li.append(el("span", "", c.name || "检查项"), el("span", "", personaStates[c.status] || c.status || "未知"));
      list.append(li);
    }
  }
}

function renderPersonaOverview(data) {
  const link = data.link || {};
  if (!Array.isArray(data.sessions)) throw new Error("后端尚未提供 Persona API");
  const linkEl = $("#personaLink");
  const fields = $("#personaLinkFields");
  fields.replaceChildren();
  if (link.error) {
    linkEl.replaceChildren(personaBadge("error", link.error));
  } else {
    linkEl.replaceChildren(personaBadge(link.state));
    const seen = link.last_seen && new Date(link.last_seen);
    const rows = [
      ["模式", personaModes[link.mode] || link.mode],
      ["Hub", link.hub_name],
      ["机器", link.machine_name || link.machine],
      ["最后在线", link.last_seen && (seen && !isNaN(seen) ? seen.toLocaleString("zh-CN") : link.last_seen)],
      ["版本", link.version],
      ["待处理", link.needs_you > 0 ? `${link.needs_you} 项` : null],
    ];
    for (const [label, value] of rows) {
      if (value == null || value === "") continue;
      const item = el("div");
      item.append(el("dt", "", label), el("dd", "", String(value)));
      fields.append(item);
    }
  }
  $("#personaUpdated").textContent = `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
  $("#personaError").textContent = "";

  const signature = JSON.stringify(data.sessions);
  if (signature !== persona.signature) {
    persona.signature = signature;
    persona.sessions = data.sessions;
    renderPersonaTree();
    const hadSelected = !!persona.selected;
    const [curSession, curAgent] = personaSelection();
    if (curAgent) {
      selectPersonaAgent(curSession.id, curAgent);
    } else {
      const first = personaAllAgents()[0];
      if (hadSelected && !persona.justClosed) {
        personaFeedback("Agent 已离开或暂时不可用。", true);
      }
      persona.justClosed = false;
      if (first) selectPersonaAgent(first[0].id, first[1]);
      else selectPersonaAgent(null, null);
    }
  }
  if (personaSelection()[1]) loadPersonaOutput();
}

function renderPersonaLayers(container, layers) {
  container.replaceChildren();
  for (const lay of Array.isArray(layers) ? layers : []) {
    const card = el("div", "persona-layer");
    card.dataset.status = lay.status || "muted";
    const head = el("span", "persona-layer-label", lay.label || "");
    const val = el("strong", "persona-layer-val");
    const dot = el("i", "dot persona-state");
    dot.dataset.state = lay.status || "muted";
    dot.setAttribute("aria-hidden", "true");
    val.append(dot, lay.value || "未知");
    card.append(head, val);
    if (lay.detail) {
      const det = el("span", "persona-layer-detail", lay.detail);
      det.title = lay.detail;
      card.append(det);
    }
    container.append(card);
  }
}

function renderPersonaTimelineItems(listEl, items, { isCluster = false } = {}) {
  listEl.replaceChildren();
  for (const item of items) {
    const li = el("li", "persona-event-item");
    li.dataset.level = item.level || (item.type === "Warning" ? "warn" : "info");
    const meta = el("div", "persona-event-meta");
    if (item.time) meta.append(el("span", "persona-event-time", item.time));
    const tagText = isCluster
      ? `${item.reason || "Event"}${item.count > 1 ? ` ×${item.count}` : ""}`
      : ({ local: "本机", hub: "Hub", cluster: "集群" }[item.source] || item.source || "");
    if (tagText) meta.append(el("span", "persona-event-tag", tagText));
    const body = el("div", "persona-event-text", isCluster ? (item.message || "") : (item.text || ""));
    li.append(meta, body);
    listEl.append(li);
  }
}

function buildPersonaLogExcerpt(diag) {
  const sections = [];
  const push = (title, lines) => {
    const clean = (Array.isArray(lines) ? lines : []).filter(Boolean);
    if (clean.length) sections.push(`=== ${title} ===\n${clean.join("\n")}`);
  };
  push("link.log", diag?.local?.link_log?.tail);
  push("node-attach.log", diag?.local?.node_log?.alerts);
  push("reconnect.log", diag?.local?.reconnect_tail);
  push("boot.log", diag?.hub?.shared_logs?.boot_tail);
  push("hub.log", diag?.hub?.shared_logs?.hub_tail);
  push("postgres.log", diag?.hub?.shared_logs?.pg_tail);
  return sections.join("\n\n");
}

function personaHubFeedback(text = "", error = false) {
  const elNode = $("#personaHubFeedback");
  elNode.textContent = text;
  elNode.dataset.error = String(error);
  const fbNode = $("#personaFallbackProgress");
  if (fbNode && !$("#personaFallbackDiag").hidden) {
    fbNode.textContent = text;
    fbNode.dataset.error = String(error);
  }
}

function closePersonaHubConfirms() {
  $("#personaHubConfirm").hidden = true;
  $("#personaFallbackConfirm").hidden = true;
}

function stopPersonaRecoveryPoll() {
  clearTimeout(persona.recoverTimer);
  persona.recoverTimer = null;
}

async function fetchPersonaDiag({ signal } = {}) {
  if (state.meta?.persona_diag) {
    return api("api/persona/diagnose", { signal });
  }
  const { data } = await runTool({ action: "persona_diagnose" }, { signal, label: "persona_diag" });
  return data;
}

async function runPersonaHubAction(op, { pod = "", confirmed = false } = {}) {
  if (state.meta?.persona_diag) {
    return api("api/persona/hub-action", {
      method: "POST",
      body: { action: op, pod, confirmed },
    });
  }
  const { data } = await runTool(
    { action: "persona_hub_action", op, pod, confirmed },
    { label: `persona_${op.replace(/-/g, "_")}` },
  );
  return data;
}

function renderPersonaDiagIntoDialog(diag) {
  persona.diagData = diag;
  const v = diag?.verdict || {};
  const badgeState = v.level === "ok" ? "ok" : (v.level === "warn" ? "warn" : "error");
  $("#personaVerdictBadge").replaceChildren(personaBadge(badgeState, v.title || "未知"));
  $("#personaVerdictDetail").textContent = v.detail || "";
  const hintEl = $("#personaVerdictHint");
  hintEl.textContent = v.suggestion ? `建议：${v.suggestion}` : "";
  hintEl.hidden = !v.suggestion || v.level === "ok";
  const warns = Array.isArray(v.warnings) ? v.warnings.filter(Boolean) : [];
  const warnEl = $("#personaVerdictWarnings");
  warnEl.textContent = warns.length ? `非致命提醒：${warns.join("；")}` : "";
  warnEl.hidden = !warns.length;

  renderPersonaLayers($("#personaLayers"), diag?.layers);

  const actions = diag?.actions || {};
  const restartBtn = $("#personaRestartHubBtn");
  restartBtn.hidden = !actions.restart_pod?.available;
  restartBtn.dataset.pod = actions.restart_pod?.pod || "";
  restartBtn.title = actions.restart_pod?.recommended
    ? "推荐：重启当前异常 Pod 以重新调度（不改变服务地址）"
    : "重启当前 Hub Pod 以重新调度（不删除服务）";

  const reconnectBtn = $("#personaReconnectBtn");
  reconnectBtn.hidden = !actions.reconnect?.available;

  $("#personaCopyDiagBtn").hidden = !diag?.summary_text;

  const timeline = Array.isArray(diag?.timeline) ? diag.timeline : [];
  const events = Array.isArray(diag?.cluster?.events) ? diag.cluster.events : [];
  const logText = buildPersonaLogExcerpt(diag);

  $("#personaTimelineWrap").hidden = !timeline.length;
  renderPersonaTimelineItems($("#personaTimelineList"), timeline);
  $("#personaClusterEventsWrap").hidden = !events.length;
  renderPersonaTimelineItems($("#personaClusterEventList"), events, { isCluster: true });
  $("#personaLogExcerptsWrap").hidden = !logText;
  $("#personaLogExcerpts").textContent = logText;

  const details = $("#personaOutageDetails");
  details.hidden = !timeline.length && !events.length && !logText;
  if (v.level === "error") details.open = true;
}

function renderPersonaDiagIntoFallback(diag) {
  personaWeb.diagData = diag;
  const v = diag?.verdict || {};
  if (v.title) $("#personaFallbackTitle").textContent = v.title;
  if (v.detail) $("#personaFallbackDesc").textContent = v.detail;
  $("#personaFallbackDiag").hidden = false;
  renderPersonaLayers($("#personaFallbackLayers"), diag?.layers);
  const sug = $("#personaFallbackSuggestion");
  sug.textContent = v.suggestion ? `建议：${v.suggestion}` : "";
  sug.hidden = !v.suggestion;

  const actions = diag?.actions || {};
  const restartBtn = $("#personaFallbackRestartBtn");
  restartBtn.hidden = !actions.restart_pod?.available;
  restartBtn.dataset.pod = actions.restart_pod?.pod || "";
  $("#personaFallbackReconnectBtn").hidden = !actions.reconnect?.available;
  $("#personaFallbackCopyBtn").hidden = !diag?.summary_text;

  const timeline = Array.isArray(diag?.timeline) ? diag.timeline : [];
  const wrap = $("#personaFallbackEventsWrap");
  wrap.hidden = !timeline.length;
  renderPersonaTimelineItems($("#personaFallbackEvents"), timeline);
  if (timeline.length) wrap.open = true;
}

function schedulePersonaRecoveryPoll(deadlineMs) {
  stopPersonaRecoveryPoll();
  if (Date.now() > deadlineMs) {
    personaHubFeedback("等待超时：Hub 尚未完成恢复，请点击「刷新」查看最新状态。", true);
    return;
  }
  if (!personaDlg.open && state.view !== "persona") return;
  persona.recoverTimer = setTimeout(async () => {
    persona.recoverTimer = null;
    if (!personaDlg.open && state.view !== "persona") return;
    try {
      const proxyBase = new URL(state.meta?.persona_web_path || "persona-app/", BASE).href;
      const healthRes = await fetch(new URL("api/v1/health", proxyBase), { cache: "no-store" });
      if (healthRes.ok) {
        const hd = await healthRes.json().catch(() => ({}));
        if (hd && hd.ok) {
          personaHubFeedback("Persona Hub 已恢复在线！");
          toast("Persona Hub 已恢复在线");
          closePersonaHubConfirms();
          if (state.view === "persona") probePersonaWeb({ forceReload: true });
          if (personaDlg.open) refreshPersona(true);
          return;
        }
      }
    } catch (_) {
      // still restarting
    }
    try {
      const diag = await fetchPersonaDiag();
      if (personaDlg.open) renderPersonaDiagIntoDialog(diag);
      if (state.view === "persona" && !$("#personaFallback").hidden) renderPersonaDiagIntoFallback(diag);
      const pod = diag?.cluster?.pods?.[0];
      const msg = diag?.verdict?.title
        ? `恢复中：${diag.verdict.title}${pod?.node ? `（${pod.node}）` : ""}…`
        : "等待 Hub 重新调度与启动…";
      personaHubFeedback(msg);
      if (diag?.verdict?.code === "healthy") {
        toast("Persona Hub 已恢复在线");
        closePersonaHubConfirms();
        if (state.view === "persona") probePersonaWeb({ forceReload: true });
        if (personaDlg.open) refreshPersona(true);
        return;
      }
    } catch (_) {
      // keep polling briefly
    }
    schedulePersonaRecoveryPoll(deadlineMs);
  }, 5000);
}

async function executePersonaRestartPod(podName) {
  closePersonaHubConfirms();
  personaHubFeedback(`正在请求重启 Hub Pod${podName ? ` (${podName})` : ""}…`);
  $("#personaRestartHubBtn").disabled = true;
  $("#personaFallbackRestartBtn").disabled = true;
  try {
    const res = await runPersonaHubAction("restart-pod", { pod: podName, confirmed: true });
    personaHubFeedback(`已触发 Pod 重启（${res.pod || podName || "新实例"}），正在等待重新调度与启动…`);
    toast("已触发 Persona Hub Pod 重启");
    schedulePersonaRecoveryPoll(Date.now() + 150000);
  } catch (e) {
    personaHubFeedback(`重启失败：${e.message}`, true);
  } finally {
    $("#personaRestartHubBtn").disabled = false;
    $("#personaFallbackRestartBtn").disabled = false;
  }
}

async function executePersonaReconnect() {
  personaHubFeedback("正在执行重新配对 Link…");
  $("#personaReconnectBtn").disabled = true;
  $("#personaFallbackReconnectBtn").disabled = true;
  try {
    const res = await runPersonaHubAction("reconnect", { confirmed: true });
    personaHubFeedback(res.message || "已完成重新配对");
    toast("Persona Link 重新配对成功");
    if (personaDlg.open) refreshPersona(true);
    if (state.view === "persona") probePersonaWeb({ forceReload: true });
  } catch (e) {
    personaHubFeedback(`重新配对失败：${e.message}`, true);
  } finally {
    $("#personaReconnectBtn").disabled = false;
    $("#personaFallbackReconnectBtn").disabled = false;
  }
}

function openPersonaRestartConfirm(target) {
  const pod = (target === "fallback" ? $("#personaFallbackRestartBtn") : $("#personaRestartHubBtn")).dataset.pod || "";
  const label = pod ? ` ${pod}` : "";
  const msg = `将重启 Hub Pod${label}，让集群重新调度到健康节点（不会删除服务或改变外部地址）。确认继续？`;
  closePersonaHubConfirms();
  if (target === "fallback") {
    $("#personaFallbackConfirmText").textContent = msg;
    $("#personaFallbackConfirm").hidden = false;
    $("#personaFallbackConfirmOk").dataset.pod = pod;
    $("#personaFallbackConfirmCancel").focus();
  } else {
    $("#personaHubConfirmText").textContent = msg;
    $("#personaHubConfirm").hidden = false;
    $("#personaHubConfirmOk").dataset.pod = pod;
    $("#personaHubConfirmCancel").focus();
  }
}

const personaVisible = () => personaDlg.open && !document.hidden && document.hasFocus();
function stopPersonaPoll() {
  clearTimeout(persona.timer);
  persona.request?.abort();
  persona.request = null;
  persona.diagReq?.abort();
  persona.diagReq = null;
  cancelPersonaOutput();
}

async function refreshPersona(checkDoctor = false) {
  if (!personaVisible()) return;
  stopPersonaPoll();
  const req = persona.request = new AbortController();
  const opts = { signal: req.signal };
  const overview = api("api/persona", opts).then((data) => {
    if (!req.signal.aborted) renderPersonaOverview(data);
  }).catch((e) => {
    if (!req.signal.aborted) $("#personaError").textContent = `无法读取 Persona 状态：${e.message}`;
  });
  let diagPromise = Promise.resolve();
  if (checkDoctor || !persona.diagLoaded) {
    const diagCtl = persona.diagReq = new AbortController();
    $("#personaVerdictBadge").textContent = "诊断中…";
    $("#personaVerdictDetail").textContent = "正在检查本机进程、Link、Hub 连通性与集群状态…";
    $("#personaVerdictHint").hidden = true;
    $("#personaVerdictWarnings").hidden = true;
    diagPromise = fetchPersonaDiag({ signal: diagCtl.signal }).then((data) => {
      if (diagCtl.signal.aborted || req.signal.aborted) return;
      renderPersonaDiagIntoDialog(data);
      persona.diagLoaded = true;
    }).catch((e) => {
      if (diagCtl.signal.aborted || req.signal.aborted) return;
      $("#personaVerdictBadge").replaceChildren(personaBadge("error", "诊断暂不可用"));
      $("#personaVerdictDetail").textContent = e.message || "无法运行失联诊断";
      persona.diagLoaded = true;
    }).finally(() => {
      if (persona.diagReq === diagCtl) persona.diagReq = null;
    });
  }
  if (checkDoctor || !persona.doctorLoaded) {
    $("#personaDoctor").textContent = "读取中…";
    $("#personaDoctorMeta").textContent = "";
    $("#personaChecks").hidden = true;
    await api("api/persona/doctor", opts).then((data) => {
      if (req.signal.aborted) return;
      renderPersonaDoctor(data);
      persona.doctorLoaded = true;
    }).catch((e) => {
      if (req.signal.aborted) return;
      $("#personaDoctor").replaceChildren(personaBadge("error", "暂不可用"));
      $("#personaDoctorMeta").textContent = e.message;
      $("#personaChecks").hidden = true;
      persona.doctorLoaded = true;
    });
  }
  await Promise.all([overview, diagPromise]);
  if (persona.request === req && personaVisible()) {
    persona.request = null;
    persona.timer = setTimeout(refreshPersona, 4000);
  }
}

async function personaAction(session, action, body, success, { scope = false } = {}) {
  if (persona.busy) return;
  const gen = persona.generation;
  persona.busy = true;
  if (!scope) personaFeedback("正在提交…");
  else $("#personaError").textContent = "";
  updatePersonaButtons();
  try {
    await api(`api/persona/${encodeURIComponent(session)}/${action}`, { method: "POST", body });
    if (!personaDlg.open || gen !== persona.generation) return;
    if (scope) closePersonaScopeEditor();
    else closePersonaEditor();
    if (action === "close") persona.justClosed = true;
    personaFeedback(success);
    if (scope) toast(success);
    refreshPersona();
  } catch (e) {
    if (personaDlg.open && gen === persona.generation) {
      if (scope) $("#personaError").textContent = e.message;
      else personaFeedback(e.message, true);
    }
  } finally {
    persona.busy = false;
    updatePersonaButtons();
  }
}

$("#personaActions").onclick = (e) => {
  const action = e.target.closest("button")?.dataset.action;
  const [s, a] = personaSelection();
  if (!action || !a || persona.busy) return;
  personaFeedback();
  if (action === "focus") {
    closePersonaEditor();
    personaAction(s.id, "focus", { kind: "agent", id: a.pane_id, ...personaIdentity(a) }, personaActions.focus.success);
  } else {
    openPersonaEditor(action, a);
  }
};

$("#personaEditor").onsubmit = (e) => {
  e.preventDefault();
  const action = persona.editing;
  const [s, a] = personaSelection();
  if (!action || !a) return;
  if (action === "close") {
    personaAction(s.id, "close", { kind: "agent", id: a.pane_id, confirmed: true, ...personaIdentity(a) }, personaActions.close.success);
    return;
  }
  const input = action === "rename" ? $("#personaRenameInput") : $("#personaPromptInput");
  const text = action === "rename" ? input.value.trim() : input.value;
  if (!text.trim()) {
    personaFeedback("请输入内容", true);
    input.focus();
    return;
  }
  if (action === "rename" && text === (a.name || "")) {
    closePersonaEditor();
    return;
  }
  personaAction(s.id, action, { kind: "agent", id: a.pane_id, text, ...personaIdentity(a) }, personaActions[action].success);
};

$("#personaCancel").onclick = () => {
  const btn = $("#personaActions").querySelector(`[data-action="${persona.editing}"]`);
  closePersonaEditor();
  personaFeedback();
  btn?.focus();
};

$("#personaScopeEditor").onsubmit = (e) => {
  e.preventDefault();
  const edit = persona.scopeEdit;
  if (!edit) return;
  const text = $("#personaScopeInput").value.trim();
  if (!text) {
    $("#personaError").textContent = "请输入名称";
    $("#personaScopeInput").focus();
    return;
  }
  if (text === edit.current) {
    closePersonaScopeEditor();
    return;
  }
  personaAction(edit.session, "rename", { kind: edit.kind, id: edit.id, text }, "已重命名", { scope: true });
};

$("#personaScopeCancel").onclick = () => {
  closePersonaScopeEditor();
  $("#personaError").textContent = "";
};

// ---------- Persona official Web UI view ----------
const personaWeb = {
  loadedUrl: null,
  resolvedBase: null,
  probeCtl: null,
  diagCtl: null,
  diagData: null,
};

function normalizePersonaUrl(raw) {
  const trimmed = (raw || "").trim();
  if (!trimmed) return "";
  try {
    const u = new URL(trimmed);
    if (!["http:", "https:"].includes(u.protocol)) return "";
    if (!u.pathname.endsWith("/")) u.pathname += "/";
    return u.href;
  } catch (_) {
    return "";
  }
}

function setPersonaViewStatus(stateKey, text, tip = "") {
  $("#personaViewDot").dataset.state = stateKey;
  const meta = $("#personaViewMeta");
  meta.textContent = text;
  meta.title = tip || text;
}

function showPersonaFallback({ title, desc, cmd = "", showUrlForm = false, stateKey = "error", badge = "未连接" }) {
  setPersonaViewStatus(stateKey, badge);
  $("#personaFrame").hidden = true;
  $("#personaFallback").hidden = false;
  $("#personaFallbackTitle").textContent = title;
  $("#personaFallbackDesc").textContent = desc;
  const cmdEl = $("#personaFallbackCmd");
  cmdEl.textContent = cmd;
  cmdEl.hidden = !cmd;
  const custom = localStorage.getItem("webcli.personaUrl") || "";
  $("#personaUrlForm").hidden = !showUrlForm;
  $("#personaCustomUrl").value = custom;
  $("#personaClearUrlBtn").hidden = !custom;
  $("#personaViewTab").hidden = !personaWeb.resolvedBase;
  $("#personaFallbackDiag").hidden = true;
  $("#personaFallbackRestartBtn").hidden = true;
  $("#personaFallbackReconnectBtn").hidden = true;
  $("#personaFallbackCopyBtn").hidden = true;
  $("#personaFallbackConfirm").hidden = true;
  $("#personaFallbackProgress").textContent = "";
}

async function loadPersonaFallbackDiag() {
  personaWeb.diagCtl?.abort();
  const ctl = personaWeb.diagCtl = new AbortController();
  const sug = $("#personaFallbackSuggestion");
  $("#personaFallbackDiag").hidden = false;
  $("#personaFallbackLayers").replaceChildren();
  $("#personaFallbackEventsWrap").hidden = true;
  sug.hidden = false;
  sug.textContent = "正在自动排查失联原因（本机进程 / Link / Hub 连通 / 集群 Pod）…";
  try {
    const diag = await fetchPersonaDiag({ signal: ctl.signal });
    if (ctl.signal.aborted || state.view !== "persona" || !$("#personaFrame").hidden) return;
    renderPersonaDiagIntoFallback(diag);
  } catch (e) {
    if (ctl.signal.aborted) return;
    sug.textContent = `自动诊断暂不可用：${e.message || "请打开节点诊断查看详情"}`;
  } finally {
    if (personaWeb.diagCtl === ctl) personaWeb.diagCtl = null;
  }
}

function mountPersonaFrame(url, { forceReload = false, badge = "官方网页端", tip = "" } = {}) {
  const frame = $("#personaFrame");
  personaWeb.resolvedBase = url;
  setPersonaViewStatus("connected", badge, tip);
  $("#personaFallback").hidden = true;
  $("#personaViewTab").hidden = false;
  frame.hidden = false;
  if (forceReload || personaWeb.loadedUrl !== url || !frame.getAttribute("src")) {
    personaWeb.loadedUrl = url;
    frame.src = url;
  }
}

async function probePersonaWeb({ forceReload = false } = {}) {
  personaWeb.probeCtl?.abort();
  const ctl = personaWeb.probeCtl = new AbortController();
  syncBaseCookie();

  const proxyBase = new URL(state.meta?.persona_web_path || "persona-app/", BASE).href;
  const customUrl = normalizePersonaUrl(localStorage.getItem("webcli.personaUrl") || "");

  if (!personaWeb.loadedUrl || forceReload) {
    setPersonaViewStatus("connecting", "正在连接官方网页端…");
    if (!personaWeb.loadedUrl) {
      showPersonaFallback({
        title: "正在连接 Persona 官方网页端…",
        desc: "正在通过内置代理检查 Persona Hub 状态。",
        stateKey: "connecting",
        badge: "连接中…",
      });
    }
  }

  try {
    const healthUrl = new URL("api/v1/health", proxyBase);
    const res = await fetch(healthUrl, { cache: "no-store", signal: ctl.signal });
    if (ctl.signal.aborted) return;
    if (res.ok) {
      const data = await res.json().catch(() => ({}));
      if (data && data.ok) {
        if (customUrl) localStorage.removeItem("webcli.personaUrl");
        const ver = data.version ? `v${data.version}` : "";
        const badge = ver ? `官方网页端 · ${ver}` : "官方网页端";
        mountPersonaFrame(proxyBase, { forceReload, badge, tip: data.hub_name || proxyBase });
        return;
      }
    }
    if (customUrl) {
      mountPersonaFrame(customUrl, { forceReload, badge: "自定义地址", tip: customUrl });
      return;
    }
    if (res.status === 404) {
      personaWeb.resolvedBase = null;
      personaWeb.loadedUrl = null;
      $("#personaFrame").removeAttribute("src");
      showPersonaFallback({
        title: "需要重启 webcli 以启用内置 Persona 网页端代理",
        desc: "当前运行中的 webcli 后端仍是旧进程，尚未加载 /persona-app/ 反向代理路由。重启后即可在当前页面直接使用完整的 Persona 官方网页端（现有对话重启后可在左侧「可恢复」中继续）；如果本机已通过 SSH 转发 18660 端口，也可以在下方直接填入地址立刻打开。",
        cmd: `bash ${(state.meta?.app_dir || ".").replace(/\/+$/, "")}/webcli.sh restart`,
        showUrlForm: true,
        stateKey: "warn",
        badge: "待重启后端",
      });
      return;
    }
    const err = await res.json().catch(() => ({}));
    personaWeb.resolvedBase = null;
    personaWeb.loadedUrl = null;
    $("#personaFrame").removeAttribute("src");
    showPersonaFallback({
      title: "无法连接到 Persona Hub",
      desc: err.error || `内置代理返回 HTTP ${res.status}，请确认 Persona Hub 服务正在运行。`,
      showUrlForm: true,
      stateKey: "error",
      badge: `连接失败 (${res.status})`,
    });
    loadPersonaFallbackDiag();
  } catch (e) {
    if (ctl.signal.aborted) return;
    personaWeb.resolvedBase = null;
    personaWeb.loadedUrl = null;
    $("#personaFrame").removeAttribute("src");
    showPersonaFallback({
      title: "连接 Persona 官方网页端失败",
      desc: e.message || "网络异常，请重试或打开节点诊断查看详情。",
      showUrlForm: true,
      stateKey: "error",
      badge: "连接失败",
    });
    loadPersonaFallbackDiag();
  } finally {
    if (personaWeb.probeCtl === ctl) personaWeb.probeCtl = null;
  }
}

function openPersonaView({ forceReload = false } = {}) {
  state.view = "persona";
  $("#app").classList.remove("side-open");
  renderTree();
  renderBar();
  if (!forceReload && personaWeb.loadedUrl && !$("#personaFrame").hidden) {
    return;
  }
  probePersonaWeb({ forceReload });
}

function closePersonaView() {
  if (state.view !== "persona") return;
  personaWeb.probeCtl?.abort();
  personaWeb.diagCtl?.abort();
  stopPersonaRecoveryPoll();
  state.view = "term";
  renderTree();
  renderBar();
  const t = state.terms.get(state.active);
  if (t) {
    safeFit(t);
    t.term.focus();
  }
}

function openPersonaDiag() {
  ++persona.generation;
  persona.doctorLoaded = false;
  persona.diagLoaded = false;
  closePersonaHubConfirms();
  personaHubFeedback("");
  personaDlg.showModal();
  refreshPersona(true);
}

$("#personaBtn").onclick = () => openPersonaView();
$("#personaSideBtn").onclick = toggleSide;
$("#personaBackBtn").onclick = closePersonaView;
$("#personaViewReload").onclick = () => openPersonaView({ forceReload: true });
$("#personaRetryBtn").onclick = () => probePersonaWeb({ forceReload: true });
$("#personaDiagBtn").onclick = openPersonaDiag;
$("#personaFallbackDiagBtn").onclick = openPersonaDiag;
$("#personaViewTab").onclick = () => {
  const url = personaWeb.resolvedBase || new URL(state.meta?.persona_web_path || "persona-app/", BASE).href;
  window.open(url, "_blank", "noopener");
};
$("#personaUrlForm").onsubmit = (e) => {
  e.preventDefault();
  const normalized = normalizePersonaUrl($("#personaCustomUrl").value);
  if (!normalized) {
    toast("请输入有效的 http:// 或 https:// 地址");
    $("#personaCustomUrl").focus();
    return;
  }
  localStorage.setItem("webcli.personaUrl", normalized);
  probePersonaWeb({ forceReload: true });
};
$("#personaClearUrlBtn").onclick = () => {
  localStorage.removeItem("webcli.personaUrl");
  personaWeb.loadedUrl = null;
  personaWeb.resolvedBase = null;
  probePersonaWeb({ forceReload: true });
};
$("#personaRefresh").onclick = () => refreshPersona(true);
$("#personaRestartHubBtn").onclick = () => openPersonaRestartConfirm("dialog");
$("#personaFallbackRestartBtn").onclick = () => openPersonaRestartConfirm("fallback");
$("#personaHubConfirmCancel").onclick = () => closePersonaHubConfirms();
$("#personaFallbackConfirmCancel").onclick = () => closePersonaHubConfirms();
$("#personaHubConfirmOk").onclick = (e) => executePersonaRestartPod(e.currentTarget.dataset.pod || "");
$("#personaFallbackConfirmOk").onclick = (e) => executePersonaRestartPod(e.currentTarget.dataset.pod || "");
$("#personaReconnectBtn").onclick = executePersonaReconnect;
$("#personaFallbackReconnectBtn").onclick = executePersonaReconnect;
$("#personaCopyDiagBtn").onclick = () => {
  if (persona.diagData?.summary_text) copyText(persona.diagData.summary_text, "失联诊断报告已复制");
};
$("#personaFallbackCopyBtn").onclick = () => {
  if (personaWeb.diagData?.summary_text) copyText(personaWeb.diagData.summary_text, "失联诊断报告已复制");
};
$("#personaClose").onclick = () => personaDlg.close();
personaDlg.addEventListener("click", (e) => { if (e.target === personaDlg) personaDlg.close(); });
personaDlg.addEventListener("cancel", (e) => {
  if (!$("#personaHubConfirm").hidden) {
    e.preventDefault();
    closePersonaHubConfirms();
  } else if (!$("#personaEditor").hidden) {
    e.preventDefault();
    $("#personaCancel").click();
  } else if (!$("#personaScopeEditor").hidden) {
    e.preventDefault();
    $("#personaScopeCancel").click();
  }
});
personaDlg.addEventListener("close", () => {
  if (personaDlg.open) return;
  stopPersonaPoll();
  stopPersonaRecoveryPoll();
  closePersonaHubConfirms();
  closePersonaEditor();
  closePersonaScopeEditor();
  personaFeedback();
  personaHubFeedback("");
  $("#personaChecks").open = false;
  $("#personaOutageDetails").open = false;
});
const syncPersonaPoll = () => { if (personaVisible()) refreshPersona(); else stopPersonaPoll(); };
document.addEventListener("visibilitychange", syncPersonaPoll);
window.addEventListener("focus", syncPersonaPoll);
window.addEventListener("blur", stopPersonaPoll);
window.addEventListener("pagehide", stopPersonaPoll);

window.webcli = state; // handy from devtools, used by tests/e2e.py

// ---------- zero-restart helper runner (runs webcli/tools.py over existing shell PTY API) ----------
const INTERNAL_TOOL_PREFIX = "__webcli_tool_";
const TOOL_RES_START = "__WEBCLI_RES__";
const TOOL_RES_END = "__END__";
const activeToolIds = new Set();
const reapedToolIds = new Set();
const isInternalSession = (s) => s?.kind === "shell" && typeof s.name === "string" && s.name.startsWith(INTERNAL_TOOL_PREFIX);
const ANSI_RE = /\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]/g;
const EXIT_NOTE_RE = /\n?\[进程已退出，代码 -?\d+\]\n?/g;

function utf8ToBase64(str) {
  const bytes = new TextEncoder().encode(str);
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
  return new TextDecoder("utf-8").decode(bytes);
}

function fmtBytes(n) {
  if (n == null || n < 0) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KiB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MiB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GiB`;
}

async function copyText(text, okMsg = "已复制") {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      throw new Error("no clipboard");
    }
    toast(okMsg);
  } catch (_) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.cssText = "position:fixed;opacity:0;pointer-events:none";
    document.body.append(ta);
    ta.select();
    try { document.execCommand("copy"); toast(okMsg); }
    catch (__) { toast("复制失败"); }
    ta.remove();
  }
}

function fileApiUrl(path, bust = false) {
  const q = "api/file?path=" + encodeURIComponent(path) + (bust ? "&t=" + Date.now() : "");
  return String(new URL(q, BASE));
}

async function downloadServerFile(path) {
  const name = path.split("/").pop() || "download";
  try {
    const res = await fetch(fileApiUrl(path, true), { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  } catch (e) {
    toast("下载失败：" + e.message);
  }
}

function insertPathToTerm(path, dlgToClose) {
  const t = state.terms.get(state.active);
  const s = byId(state.active);
  if (!t || !s?.alive) {
    toast("先打开一个运行中的会话");
    return false;
  }
  const quoted = /\s/.test(path) ? `"${path.replace(/"/g, '\\"')}"` : path;
  t.term.paste(quoted);
  if (dlgToClose?.open) dlgToClose.close();
  t.term.focus();
  toast("路径已填进终端输入框");
  return true;
}

async function loadPdfIntoFrame(path, frameEl, msgEl, holder, { note } = {}) {
  if (holder.blobUrl) {
    URL.revokeObjectURL(holder.blobUrl);
    holder.blobUrl = null;
  }
  frameEl.hidden = true;
  frameEl.removeAttribute("src");
  msgEl.hidden = false;
  msgEl.textContent = "正在加载 PDF 预览…";
  try {
    const res = await fetch(fileApiUrl(path, true), { cache: "no-store", signal: holder.previewAbort?.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const buf = await res.arrayBuffer();
    if (holder.previewAbort?.signal?.aborted) return false;
    const blob = new Blob([buf], { type: "application/pdf" });
    const url = URL.createObjectURL(blob);
    holder.blobUrl = url;
    frameEl.src = url + "#navpanes=0";
    frameEl.hidden = false;
    msgEl.hidden = true;
    if (note) msgEl.textContent = note;
    return true;
  } catch (e) {
    if (e.name === "AbortError") return false;
    frameEl.hidden = true;
    msgEl.hidden = false;
    msgEl.textContent = `无法加载 PDF 预览：${e.message}（可点「新标签页打开」）`;
    return false;
  }
}

const shQuote = (s) => "'" + String(s).replace(/'/g, "'\\''") + "'";

async function runTool(req, { onLog, signal, label } = {}) {
  if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
  const root = state.meta?.root || "";
  const safeCwd = state.meta?.recent?.[0] || root;
  const toolsPath = state.meta?.tools_path || (root ? `${root}/webcli/tools.py` : "tools.py");
  const b64 = utf8ToBase64(JSON.stringify(req));
  const envPrefix = root ? `WEBCLI_ROOT=${shQuote(root)} ` : "";
  const cmd = `${envPrefix}exec python3 -I ${shQuote(toolsPath)} ${b64}`;
  const sess = await api("api/sessions", {
    method: "POST",
    body: {
      kind: "shell",
      cwd: safeCwd,
      args: `-c ${shQuote(cmd)}`,
      name: `${INTERNAL_TOOL_PREFIX}${label || req.action || "op"}`,
    },
  });
  const sid = sess.id;
  activeToolIds.add(sid);

  let ws = null;
  let fullRaw = "";
  let emittedLogLen = 0;
  let foundSentinel = false;
  let deleted = false;
  const decoder = new TextDecoder("utf-8");
  const cleanupSession = () => {
    if (deleted) return Promise.resolve();
    deleted = true;
    reapedToolIds.add(sid);
    return fetch(new URL(`api/sessions/${sid}`, BASE), { method: "DELETE" }).catch(() => {});
  };

  const flushLog = (final = false) => {
    if (!onLog) return;
    if (foundSentinel) return;
    const clean = fullRaw.replace(ANSI_RE, "").replace(/\r/g, "");
    const idx = clean.indexOf(TOOL_RES_START);
    if (idx >= 0) {
      foundSentinel = true;
      const chunk = clean.slice(emittedLogLen, idx).replace(EXIT_NOTE_RE, "");
      emittedLogLen = idx;
      if (chunk) onLog(chunk);
      return;
    }
    const safeEnd = final ? clean.length : Math.max(emittedLogLen, clean.length - TOOL_RES_START.length);
    if (safeEnd > emittedLogLen) {
      let chunk = clean.slice(emittedLogLen, safeEnd);
      if (final) chunk = chunk.replace(EXIT_NOTE_RE, "");
      emittedLogLen = safeEnd;
      if (chunk) onLog(chunk);
    }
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
        flushLog(true);
        try { ws?.close(); } catch (_) {}
        if (err) reject(err);
        else resolve(code);
      };

      const onAbort = () => {
        cleanupSession();
        finish(new DOMException("Aborted", "AbortError"));
      };
      if (signal) {
        if (signal.aborted) { onAbort(); return; }
        signal.addEventListener("abort", onAbort, { once: true });
      }

      ws = new WebSocket(WS_BASE + "ws/term/" + sid);
      ws.binaryType = "arraybuffer";
      ws.onmessage = (e) => {
        if (typeof e.data === "string") {
          const m = JSON.parse(e.data);
          if (m.t === "hello") {
            helloAlive = !!m.session?.alive;
            code = m.session?.exit_code ?? null;
            if (!helloAlive) {
              fallbackTimer = setTimeout(() => finish(), 200);
            }
          } else if (m.t === "replay_done") {
            if (!helloAlive) finish();
          } else if (m.t === "exit") {
            code = m.code;
            finish();
          }
          return;
        }
        fullRaw += decoder.decode(new Uint8Array(e.data), { stream: true });
        flushLog(false);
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
    const data = JSON.parse(base64ToUtf8(clean.slice(start + TOOL_RES_START.length, end)));
    return { data, log, exitCode };
  } finally {
    try { ws?.close(); } catch (_) {}
    await cleanupSession();
    activeToolIds.delete(sid);
  }
}

// ---------- File Browser (打开文件) ----------
const COMPILABLE_EXTS = new Set([".tex", ".ltx", ".md", ".markdown", ".html", ".htm"]);
const IMAGE_EXTS = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico"]);
const TEXT_EXTS = new Set([
  ".txt", ".log", ".md", ".markdown", ".tex", ".ltx", ".bib", ".bst", ".sty", ".cls",
  ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env",
  ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".css", ".scss", ".html", ".htm", ".xml", ".svg",
  ".sh", ".bash", ".zsh", ".c", ".h", ".cpp", ".hpp", ".cc", ".rs", ".go", ".java", ".rb", ".php", ".sql",
  ".csv", ".tsv", ".r", ".lua", ".mk", ".makefile", ".dockerfile", ".gitignore", ".patch", ".diff",
  ".sv", ".svh", ".v", ".vhdl", ".aux", ".bbl", ".blg", ".out", ".fls",
]);
const TEXT_NAMES = new Set(["Makefile", "Dockerfile", "README", "LICENSE", "CHANGELOG", "CMakeLists.txt"]);
const TEXT_PREVIEW_LIMIT = 1024 * 1024; // 1 MiB auto-load threshold
const TEXT_PARTIAL_BYTES = 256 * 1024;

const filesDlg = $("#filesDlg");
const filesState = {
  dir: "",
  parent: null,
  entries: [],
  selected: null,
  sort: localStorage.getItem("webcli.filesSort") || "name",
  searchMode: false,
  searchQuery: "",
  reqAbort: null,
  previewAbort: null,
  blobUrl: null,
  pickerForPdf: false,
};

function fileTagInfo(entry) {
  if (entry.is_dir) return ["DIR", "t-dir"];
  const ext = entry.ext || "";
  if (ext === ".pdf") return ["PDF", "t-pdf"];
  if (ext === ".tex" || ext === ".ltx" || ext === ".bib" || ext === ".sty") return [ext.slice(1), "t-tex"];
  if (ext === ".md" || ext === ".markdown") return ["MD", "t-md"];
  if (IMAGE_EXTS.has(ext)) return ["IMG", "t-img"];
  if (ext) return [ext.slice(1, 5), ""];
  return ["FILE", ""];
}

function isTextEntry(entry) {
  if (entry.is_dir) return false;
  if (entry.ext === ".svg") return false; // preview SVG as image
  if (TEXT_EXTS.has(entry.ext) || TEXT_NAMES.has(entry.name)) return true;
  return !entry.ext && entry.size <= 64 * 1024;
}

function revokeFilesBlob() {
  if (filesState.blobUrl) {
    URL.revokeObjectURL(filesState.blobUrl);
    filesState.blobUrl = null;
  }
}

function renderFilesRecent() {
  const box = $("#filesRecent");
  const curCwd = byId(state.active)?.cwd;
  const dirs = [];
  for (const d of [curCwd, ...(state.meta?.recent || []), state.meta?.root]) {
    if (d && !dirs.includes(d)) dirs.push(d);
  }
  box.replaceChildren(...dirs.slice(0, 5).map((d) => {
    const b = el("button", null, shortPath(d));
    b.type = "button";
    b.title = d;
    b.onclick = () => browsePath(d);
    return b;
  }));
  const cwdBtn = $("#filesCwdBtn");
  cwdBtn.hidden = !curCwd || curCwd === filesState.dir;
}

function renderFilesCrumbs(dir) {
  const nav = $("#filesCrumbs");
  nav.replaceChildren();
  const root = state.meta?.root || "";
  const parts = dir === root ? [] : dir.slice(root.length + 1).split("/").filter(Boolean);
  const addCrumb = (label, target) => {
    const b = el("button", null, label);
    b.type = "button";
    b.title = target;
    b.onclick = () => browsePath(target);
    nav.append(b);
  };
  addCrumb("~", root);
  let acc = root;
  for (const p of parts) {
    nav.append(el("span", "sep", "/"));
    acc += "/" + p;
    addCrumb(p, acc);
  }
}

function renderFilesList() {
  const box = $("#filesList");
  const q = filesState.searchMode ? "" : $("#filesFilter").value.trim().toLowerCase();
  const items = q
    ? filesState.entries.filter((e) => e.name.toLowerCase().includes(q))
    : filesState.entries;

  const sorted = [...items];
  if (!filesState.searchMode) {
    if (filesState.sort === "mtime") {
      sorted.sort((a, b) => Number(b.is_dir) - Number(a.is_dir) || b.mtime - a.mtime || a.name.localeCompare(b.name));
    } else {
      sorted.sort((a, b) => Number(b.is_dir) - Number(a.is_dir) || a.name.localeCompare(b.name));
    }
  }

  $("#filesCount").textContent = filesState.searchMode
    ? `搜索「${filesState.searchQuery}」：找到 ${sorted.length} 项`
    : `${sorted.length} 项${q ? `（共 ${filesState.entries.length}）` : ""}`;
  $("#filesExitSearch").hidden = !filesState.searchMode;
  $("#filesSortBtn").textContent = filesState.sort === "mtime" ? "按时间" : "按名称";

  if (!sorted.length) {
    box.replaceChildren(el("p", "tool-empty", filesState.searchMode ? "未找到匹配的文件。" : (q ? "没有匹配的文件名。" : "空目录。")));
    return;
  }

  const frag = document.createDocumentFragment();
  const selPath = filesState.selected?.path;
  for (const entry of sorted) {
    const row = el("button", "file-row" + (entry.is_dir ? " is-dir" : ""));
    row.type = "button";
    row.setAttribute("role", "option");
    row.setAttribute("aria-selected", String(entry.path === selPath));
    row.dataset.path = entry.path;
    row.title = entry.path;

    const [tagText, tagCls] = fileTagInfo(entry);
    const tag = el("span", "file-tag " + tagCls, tagText);
    const main = el("span", "file-main");
    main.append(el("span", "file-name", entry.name));
    if (filesState.searchMode && entry.rel && entry.rel !== entry.name) {
      main.append(el("span", "file-sub", entry.rel));
    }
    const meta = el("span", "file-meta", entry.is_dir ? "目录" : fmtBytes(entry.size));
    row.append(tag, main, meta);

    row.onclick = () => {
      if (entry.is_dir) browsePath(entry.path);
      else selectFileEntry(entry);
    };
    row.ondblclick = () => {
      if (entry.is_dir) return;
      if (filesState.pickerForPdf && COMPILABLE_EXTS.has(entry.ext)) {
        filesDlg.close();
        openPdf({ source: entry.path, autoCompile: true });
      } else {
        window.open(fileApiUrl(entry.path, true), "_blank", "noopener");
      }
    };
    frag.append(row);
  }
  box.replaceChildren(frag);
}

function hideAllPreviewPanes() {
  $("#filesPreviewMsg").hidden = true;
  $("#filesTextWrap").hidden = true;
  $("#filesImgWrap").hidden = true;
  $("#filesPdfFrame").hidden = true;
  $("#filesBinWrap").hidden = true;
}

async function loadTextPreview(entry, { partial = false } = {}) {
  const ctl = filesState.previewAbort;
  hideAllPreviewPanes();
  const msg = $("#filesPreviewMsg");
  msg.hidden = false;
  msg.textContent = "正在读取文件内容…";
  try {
    const res = await fetch(fileApiUrl(entry.path, true), { cache: "no-store", signal: ctl?.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    let text = "";
    let truncated = false;
    if (partial && res.body?.getReader) {
      const reader = res.body.getReader();
      const chunks = [];
      let total = 0;
      while (total < TEXT_PARTIAL_BYTES) {
        const { done, value } = await reader.read();
        if (done) break;
        const remain = TEXT_PARTIAL_BYTES - total;
        chunks.push(value.length > remain ? value.subarray(0, remain) : value);
        total += Math.min(value.length, remain);
      }
      try { await reader.cancel(); } catch (_) {}
      const merged = new Uint8Array(total);
      let off = 0;
      for (const c of chunks) { merged.set(c, off); off += c.length; }
      text = new TextDecoder("utf-8", { fatal: false }).decode(merged);
      truncated = entry.size > total;
    } else {
      text = await res.text();
    }
    if (ctl?.signal?.aborted) return;
    hideAllPreviewPanes();
    $("#filesTextWrap").hidden = false;
    const lines = text ? text.split("\n").length : 0;
    $("#filesTextInfo").textContent = truncated
      ? `已加载前 ${fmtBytes(TEXT_PARTIAL_BYTES)}（共 ${fmtBytes(entry.size)}）`
      : `${lines} 行 · ${fmtBytes(entry.size)}`;
    $("#filesLoadPartialBtn").hidden = true;
    $("#filesText").textContent = text;
    $("#filesText").scrollTop = 0;
  } catch (e) {
    if (e.name === "AbortError") return;
    hideAllPreviewPanes();
    msg.hidden = false;
    msg.textContent = `无法读取文件：${e.message}`;
  }
}

async function selectFileEntry(entry) {
  filesState.selected = entry;
  filesState.previewAbort?.abort();
  filesState.previewAbort = new AbortController();
  revokeFilesBlob();

  for (const row of $("#filesList").querySelectorAll(".file-row")) {
    row.setAttribute("aria-selected", String(row.dataset.path === entry.path));
  }

  $("#filesEmpty").hidden = true;
  $("#filesViewer").hidden = false;
  $("#filesFileName").textContent = entry.name;
  $("#filesFileMeta").textContent = `${fmtBytes(entry.size)} · 更新于 ${ago(entry.mtime)}`;
  $("#filesFilePath").textContent = entry.path;
  $("#filesFilePath").title = entry.path;

  const compilable = COMPILABLE_EXTS.has(entry.ext);
  const compBtn = $("#filesCompileBtn");
  compBtn.hidden = !compilable;
  compBtn.textContent = filesState.pickerForPdf ? "选择并编译 PDF" : "编译 PDF";
  $("#filesOverleafBtn").hidden = ![".tex", ".ltx", ".bib", ".sty", ".cls"].includes(entry.ext);
  $("#filesInsertBtn").disabled = !byId(state.active)?.alive;

  hideAllPreviewPanes();
  if (entry.ext === ".pdf") {
    await loadPdfIntoFrame(entry.path, $("#filesPdfFrame"), $("#filesPreviewMsg"), filesState);
    return;
  }
  if (IMAGE_EXTS.has(entry.ext)) {
    const msg = $("#filesPreviewMsg");
    msg.hidden = false;
    msg.textContent = "正在加载图片…";
    try {
      const res = await fetch(fileApiUrl(entry.path, true), { cache: "no-store", signal: filesState.previewAbort.signal });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const blob = await res.blob();
      if (filesState.previewAbort.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      filesState.blobUrl = url;
      const img = $("#filesImg");
      img.alt = entry.name;
      img.onload = () => {
        $("#filesImgMeta").textContent = `${img.naturalWidth} × ${img.naturalHeight} · ${fmtBytes(entry.size)}`;
      };
      img.src = url;
      hideAllPreviewPanes();
      $("#filesImgWrap").hidden = false;
    } catch (e) {
      if (e.name === "AbortError") return;
      hideAllPreviewPanes();
      msg.hidden = false;
      msg.textContent = `无法加载图片：${e.message}`;
    }
    return;
  }
  if (isTextEntry(entry)) {
    if (entry.size > TEXT_PREVIEW_LIMIT) {
      $("#filesTextWrap").hidden = false;
      $("#filesTextInfo").textContent = `文件较大（${fmtBytes(entry.size)}），未自动全文加载`;
      $("#filesLoadPartialBtn").hidden = false;
      $("#filesText").textContent = "";
      return;
    }
    await loadTextPreview(entry);
    return;
  }
  $("#filesBinWrap").hidden = false;
  $("#filesBinMsg").textContent = `「${entry.name}」（${fmtBytes(entry.size)}）暂不支持页内预览，可在新标签页打开或直接下载。`;
}

async function browsePath(targetPath, { cwd } = {}) {
  filesState.reqAbort?.abort();
  const ctl = filesState.reqAbort = new AbortController();
  $("#filesError").textContent = "";
  $("#filesCount").textContent = "读取中…";
  filesState.searchMode = false;
  filesState.searchQuery = "";
  try {
    const { data } = await runTool(
      { action: "ls", path: targetPath || state.meta?.root || "", cwd: cwd || filesState.dir, sort: filesState.sort },
      { signal: ctl.signal, label: "ls" },
    );
    if (ctl.signal.aborted) return;
    if (!data.ok) throw new Error(data.error || "无法读取目录");
    filesState.dir = data.dir;
    filesState.parent = data.parent;
    filesState.entries = data.entries || [];
    $("#filesPathInput").value = data.dir;
    $("#filesUpBtn").disabled = !data.parent;
    renderFilesCrumbs(data.dir);
    renderFilesRecent();
    renderFilesList();
    if (data.kind === "file" && data.file) {
      selectFileEntry(data.file);
    } else if (filesState.selected && !filesState.entries.some((e) => e.path === filesState.selected.path)) {
      filesState.selected = null;
      $("#filesEmpty").hidden = false;
      $("#filesViewer").hidden = true;
      revokeFilesBlob();
    }
  } catch (e) {
    if (e.name === "AbortError") return;
    $("#filesError").textContent = e.message;
    $("#filesCount").textContent = "读取失败";
  }
}

async function searchFilesSubdirs() {
  const q = $("#filesFilter").value.trim();
  if (!q) {
    if (filesState.searchMode) browsePath(filesState.dir);
    else toast("请先输入要搜索的文件名关键字");
    return;
  }
  filesState.reqAbort?.abort();
  const ctl = filesState.reqAbort = new AbortController();
  $("#filesError").textContent = "";
  $("#filesCount").textContent = "正在搜索子目录…";
  try {
    const { data } = await runTool(
      { action: "find", dir: filesState.dir || state.meta?.root, query: q },
      { signal: ctl.signal, label: "find" },
    );
    if (ctl.signal.aborted) return;
    if (!data.ok) throw new Error(data.error || "搜索失败");
    filesState.searchMode = true;
    filesState.searchQuery = q;
    filesState.entries = data.entries || [];
    renderFilesList();
  } catch (e) {
    if (e.name === "AbortError") return;
    $("#filesError").textContent = e.message;
    $("#filesCount").textContent = "搜索失败";
  }
}

function openFiles(startPath, { pickerForPdf = false } = {}) {
  filesState.pickerForPdf = pickerForPdf;
  $("#filesTitle").textContent = pickerForPdf ? "选择要编译的源文件" : "打开文件";
  $("#filesFilter").value = "";
  const target = startPath || byId(state.active)?.cwd || filesState.dir || state.meta?.recent?.[0] || state.meta?.root || "";
  if (!filesDlg.open) filesDlg.showModal();
  browsePath(target);
}

$("#filesBtn").onclick = () => openFiles();
$("#sideFilesBtn").onclick = () => { $("#app").classList.remove("side-open"); openFiles(); };
$("#filesClose").onclick = () => filesDlg.close();
filesDlg.addEventListener("click", (e) => { if (e.target === filesDlg) filesDlg.close(); });
filesDlg.addEventListener("close", () => {
  filesState.reqAbort?.abort();
  filesState.previewAbort?.abort();
  filesState.pickerForPdf = false;
  $("#filesPdfFrame").removeAttribute("src");
  revokeFilesBlob();
});
$("#filesJumpForm").onsubmit = (e) => {
  e.preventDefault();
  const raw = $("#filesPathInput").value.trim();
  if (raw) browsePath(raw, { cwd: filesState.dir });
};
let filesCompleteTimer;
$("#filesPathInput").addEventListener("input", () => {
  clearTimeout(filesCompleteTimer);
  filesCompleteTimer = setTimeout(async () => {
    try {
      const { dirs } = await api("api/complete?q=" + encodeURIComponent($("#filesPathInput").value));
      $("#filesDirList").replaceChildren(...dirs.map((d) => Object.assign(document.createElement("option"), { value: d + "/" })));
    } catch (_) {}
  }, 150);
});
$("#filesUpBtn").onclick = () => { if (filesState.parent) browsePath(filesState.parent); };
$("#filesCwdBtn").onclick = () => { const c = byId(state.active)?.cwd; if (c) browsePath(c); };
$("#filesRefreshBtn").onclick = () => {
  if (filesState.searchMode) searchFilesSubdirs();
  else browsePath(filesState.dir);
};
$("#filesSortBtn").onclick = () => {
  filesState.sort = filesState.sort === "name" ? "mtime" : "name";
  localStorage.setItem("webcli.filesSort", filesState.sort);
  renderFilesList();
};
$("#filesFilter").addEventListener("input", () => { if (!filesState.searchMode) renderFilesList(); });
$("#filesFilter").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); searchFilesSubdirs(); }
  else if (e.key === "Escape" && $("#filesFilter").value) {
    e.stopPropagation();
    $("#filesFilter").value = "";
    if (filesState.searchMode) browsePath(filesState.dir);
    else renderFilesList();
  }
});
$("#filesSearchBtn").onclick = searchFilesSubdirs;
$("#filesExitSearch").onclick = () => { $("#filesFilter").value = ""; browsePath(filesState.dir); };
$("#filesWrapToggle").onchange = (e) => $("#filesText").classList.toggle("wrap", e.target.checked);
$("#filesLoadPartialBtn").onclick = () => { if (filesState.selected) loadTextPreview(filesState.selected, { partial: true }); };
$("#filesCopyTextBtn").onclick = () => copyText($("#filesText").textContent, "已复制文件内容");
$("#filesOpenTabBtn").onclick = () => { if (filesState.selected) window.open(fileApiUrl(filesState.selected.path, true), "_blank", "noopener"); };
$("#filesBinOpenBtn").onclick = () => { if (filesState.selected) window.open(fileApiUrl(filesState.selected.path, true), "_blank", "noopener"); };
$("#filesDownloadBtn").onclick = () => { if (filesState.selected) downloadServerFile(filesState.selected.path); };
$("#filesBinDownloadBtn").onclick = () => { if (filesState.selected) downloadServerFile(filesState.selected.path); };
$("#filesCopyPathBtn").onclick = () => { if (filesState.selected) copyText(filesState.selected.path, "已复制文件路径"); };
$("#filesInsertBtn").onclick = () => { if (filesState.selected) insertPathToTerm(filesState.selected.path, filesDlg); };
$("#filesCompileBtn").onclick = () => {
  const sel = filesState.selected;
  if (!sel) return;
  filesDlg.close();
  openPdf({ source: sel.path, autoCompile: true });
};
function openOverleaf(dir, file) {
  const url = new URL("overleaf.html", BASE);
  const root = state.meta?.root || "";
  if (dir && dir !== root) url.searchParams.set("dir", dir);
  if (file) url.searchParams.set("file", file);
  window.open(url, "_blank", "noopener");
}
$("#filesOverleafBtn").onclick = () => {
  const sel = filesState.selected;
  if (!sel) return;
  const dir = sel.path.slice(0, sel.path.lastIndexOf("/"));
  openOverleaf(dir, sel.path);
};
$("#overleafBtn").onclick = () => openOverleaf(byId(state.active)?.cwd);
$("#sideOverleafBtn").onclick = () => { $("#app").classList.remove("side-open"); openOverleaf(byId(state.active)?.cwd); };

// ---------- PDF Compiler (编译 PDF) ----------
const pdfDlg = $("#pdfDlg");
const pdfState = {
  dir: "",
  candidates: [],
  compilers: [],
  compiling: false,
  abortCtl: null,
  detectAbort: null,
  previewAbort: null,
  timer: null,
  startedAt: 0,
  pdfPath: null,
  lastLog: "",
  lastError: "",
  blobUrl: null,
  recent: loadPref("webcli.pdfRecent", []),
  byCwd: loadPref("webcli.pdfByCwd", {}),
};

function setPdfStatus(stateName, text) {
  const elStatus = $("#pdfStatus");
  elStatus.dataset.state = stateName;
  elStatus.textContent = text;
}

function revokePdfBlob() {
  if (pdfState.blobUrl) {
    URL.revokeObjectURL(pdfState.blobUrl);
    pdfState.blobUrl = null;
  }
}

function updatePdfOutputActions() {
  const hasPdf = !!pdfState.pdfPath;
  $("#pdfRecompileBtn").hidden = !$("#pdfSource").value.trim();
  $("#pdfOpenTabBtn").hidden = !hasPdf;
  $("#pdfDownloadBtn").hidden = !hasPdf;
  $("#pdfInsertBtn").hidden = !hasPdf;
  $("#pdfCopyPathBtn").hidden = !hasPdf;
  $("#pdfInsertBtn").disabled = !byId(state.active)?.alive;
}

function renderPdfCandidates() {
  const box = $("#pdfCandidates");
  const curVal = $("#pdfSource").value.trim();
  const seen = new Set();
  const chips = [];
  for (const c of pdfState.candidates) {
    if (seen.has(c.path)) continue;
    seen.add(c.path);
    chips.push({
      path: c.path,
      label: c.rel + (c.kind === "tex" && c.is_main ? " ★" : ""),
      tip: c.path + (c.existing_pdf ? `\n已有 PDF: ${c.existing_pdf}` : ""),
      existingPdf: c.existing_pdf,
    });
  }
  for (const r of pdfState.recent) {
    if (seen.has(r)) continue;
    seen.add(r);
    chips.push({ path: r, label: "最近 · " + shortPath(r), tip: r, existingPdf: null });
  }
  box.replaceChildren(...chips.slice(0, 12).map((c) => {
    const b = el("button", c.path === curVal ? "active" : null, c.label);
    b.type = "button";
    b.title = c.tip;
    b.onclick = () => {
      $("#pdfSource").value = c.path;
      renderPdfCandidates();
      updatePdfOutputActions();
      if (c.existingPdf && !pdfState.compiling) {
        showExistingPdfPreview(c.existingPdf);
      }
    };
    return b;
  }));
  $("#pdfSourceList").replaceChildren(...chips.map((c) => Object.assign(document.createElement("option"), { value: c.path })));
}

function showExistingPdfPreview(pdfPath) {
  pdfState.pdfPath = pdfPath;
  $("#pdfOutInfo").textContent = `${shortPath(pdfPath)}（已有）`;
  $("#pdfOutInfo").title = pdfPath;
  updatePdfOutputActions();
  pdfState.previewAbort?.abort();
  pdfState.previewAbort = new AbortController();
  loadPdfIntoFrame(pdfPath, $("#pdfFrame"), $("#pdfPreviewMsg"), pdfState);
}

function renderPdfCompilers() {
  const sel = $("#pdfEngine");
  const prev = sel.value || "auto";
  const opts = [Object.assign(document.createElement("option"), { value: "auto", textContent: "引擎：自动" })];
  for (const c of pdfState.compilers) {
    const o = document.createElement("option");
    o.value = c.id;
    o.textContent = c.available ? c.label : `${c.label}（未安装）`;
    o.disabled = !c.available;
    opts.push(o);
  }
  sel.replaceChildren(...opts);
  if ([...sel.options].some((o) => o.value === prev && !o.disabled)) sel.value = prev;
  else sel.value = "auto";
}

async function detectPdfSources(dir, { preferredSource, autoCompile } = {}) {
  pdfState.detectAbort?.abort();
  const ctl = pdfState.detectAbort = new AbortController();
  pdfState.dir = dir;
  if (!pdfState.compiling) setPdfStatus("idle", "正在扫描源文件…");
  try {
    const { data } = await runTool({ action: "detect", dir }, { signal: ctl.signal, label: "detect" });
    if (ctl.signal.aborted) return;
    if (!data.ok) throw new Error(data.error || "扫描失败");
    pdfState.compilers = data.compilers || [];
    pdfState.candidates = data.candidates || [];
    renderPdfCompilers();
    if (preferredSource) {
      $("#pdfSource").value = preferredSource;
    } else if (!$("#pdfSource").value.trim() || pdfState.lastAutoDir !== dir) {
      const remembered = pdfState.byCwd[dir];
      const best = pdfState.candidates.find((c) => c.path === remembered)
        || pdfState.candidates[0];
      if (best) {
        $("#pdfSource").value = best.path;
        if (best.existing_pdf && !pdfState.compiling && !autoCompile) {
          showExistingPdfPreview(best.existing_pdf);
        }
      } else if (remembered) {
        $("#pdfSource").value = remembered;
      } else if (pdfState.recent[0] && !$("#pdfSource").value.trim()) {
        $("#pdfSource").value = pdfState.recent[0];
      }
      pdfState.lastAutoDir = dir;
    }
    renderPdfCandidates();
    updatePdfOutputActions();
    if (!pdfState.compiling) {
      setPdfStatus("idle", pdfState.candidates.length ? `找到 ${pdfState.candidates.length} 个可编译文件` : "就绪");
    }
    if (autoCompile && $("#pdfSource").value.trim()) {
      compilePdf();
    }
  } catch (e) {
    if (e.name === "AbortError") return;
    if (!pdfState.compiling) setPdfStatus("idle", "就绪");
    $("#pdfError").textContent = e.message;
  }
}

async function compilePdf() {
  if (pdfState.compiling) return;
  const source = $("#pdfSource").value.trim();
  if (!source) {
    $("#pdfError").textContent = "请先输入或选择要编译的源文件（.tex / .md / .html）";
    $("#pdfSource").focus();
    return;
  }
  const engine = $("#pdfEngine").value || "auto";
  const outdir = $("#pdfOutDir").value.trim();
  const offline = $("#pdfOffline").checked;
  const keepLogs = $("#pdfKeepLogs").checked;
  const cwd = byId(state.active)?.cwd || pdfState.dir || state.meta?.root || "";

  pdfState.compiling = true;
  pdfState.abortCtl = new AbortController();
  pdfState.startedAt = performance.now();
  pdfState.lastLog = "";
  pdfState.lastError = "";

  $("#pdfError").textContent = "";
  $("#pdfLogStats").textContent = "";
  $("#pdfSendErrBtn").hidden = true;
  const logEl = $("#pdfLog");
  logEl.textContent = `正在启动编译：${source}\n`;
  $("#pdfRunBtn").hidden = true;
  $("#pdfCancelBtn").hidden = false;
  $("#pdfRecompileBtn").disabled = true;
  for (const node of $("#pdfForm").querySelectorAll("input, select")) node.disabled = true;

  const tick = () => {
    const sec = ((performance.now() - pdfState.startedAt) / 1000).toFixed(1);
    setPdfStatus("running", `编译中 ${sec}s…`);
  };
  tick();
  pdfState.timer = setInterval(tick, 200);

  try {
    const { data, log } = await runTool(
      { action: "compile", source, cwd, engine, outdir, offline, keep_logs: keepLogs },
      {
        signal: pdfState.abortCtl.signal,
        label: "pdf",
        onLog(chunk) {
          const follow = logEl.scrollTop + logEl.clientHeight >= logEl.scrollHeight - 16;
          pdfState.lastLog += chunk;
          logEl.textContent = pdfState.lastLog;
          if (follow) logEl.scrollTop = logEl.scrollHeight;
        },
      },
    );
    if (!pdfState.lastLog && log) {
      pdfState.lastLog = log;
      logEl.textContent = log;
    }
    const statParts = [];
    if (data.engine) statParts.push(data.engine);
    if (data.warnings) statParts.push(`${data.warnings} 警告`);
    if (data.errors) statParts.push(`${data.errors} 错误`);
    $("#pdfLogStats").textContent = statParts.join(" · ");

    if (!data.ok) {
      pdfState.lastError = data.error || "编译失败";
      setPdfStatus("error", `编译失败 (${data.elapsed ?? ""}s)`);
      $("#pdfError").textContent = pdfState.lastError;
      $("#pdfSendErrBtn").hidden = !byId(state.active)?.alive;
      return;
    }

    const pagesText = data.pages ? `${data.pages} 页 · ` : "";
    setPdfStatus("ok", `编译成功 · ${pagesText}${fmtBytes(data.size)} · ${data.elapsed}s`);
    pdfState.pdfPath = data.pdf_path;
    $("#pdfSource").value = data.source || source;
    $("#pdfOutInfo").textContent = `${shortPath(data.pdf_path)} · ${pagesText}${fmtBytes(data.size)}`;
    $("#pdfOutInfo").title = data.pdf_path;

    // Persist recent compiled sources
    const srcUsed = data.source || source;
    pdfState.recent = [srcUsed, ...pdfState.recent.filter((p) => p !== srcUsed)].slice(0, 8);
    localStorage.setItem("webcli.pdfRecent", JSON.stringify(pdfState.recent));
    if (pdfState.dir) {
      pdfState.byCwd[pdfState.dir] = srcUsed;
      localStorage.setItem("webcli.pdfByCwd", JSON.stringify(pdfState.byCwd));
    }
    renderPdfCandidates();
    updatePdfOutputActions();

    pdfState.previewAbort?.abort();
    pdfState.previewAbort = new AbortController();
    await loadPdfIntoFrame(data.pdf_path, $("#pdfFrame"), $("#pdfPreviewMsg"), pdfState);
    toast(`PDF 编译完成（${data.elapsed}s）`);
  } catch (e) {
    if (e.name === "AbortError") {
      setPdfStatus("idle", "已取消编译");
      logEl.textContent += "\n[已取消编译]";
    } else {
      pdfState.lastError = e.message;
      setPdfStatus("error", "编译出错");
      $("#pdfError").textContent = e.message;
      $("#pdfSendErrBtn").hidden = !byId(state.active)?.alive;
    }
  } finally {
    clearInterval(pdfState.timer);
    pdfState.timer = null;
    pdfState.compiling = false;
    pdfState.abortCtl = null;
    $("#pdfRunBtn").hidden = false;
    $("#pdfCancelBtn").hidden = true;
    $("#pdfRecompileBtn").disabled = false;
    for (const node of $("#pdfForm").querySelectorAll("input, select")) node.disabled = false;
    updatePdfOutputActions();
  }
}

function openPdf({ source, outdir, autoCompile = false } = {}) {
  const curCwd = byId(state.active)?.cwd || state.meta?.recent?.[0] || state.meta?.root || "";
  const dir = (source && source.includes("/")) ? (source.slice(0, source.lastIndexOf("/")) || curCwd) : curCwd;
  if (outdir != null) $("#pdfOutDir").value = outdir;
  if (source) $("#pdfSource").value = source;
  $("#pdfError").textContent = "";
  if (!pdfDlg.open) pdfDlg.showModal();
  updatePdfOutputActions();
  if (pdfState.pdfPath && !pdfState.blobUrl && !autoCompile) {
    showExistingPdfPreview(pdfState.pdfPath);
  }
  detectPdfSources(dir, { preferredSource: source, autoCompile });
}

$("#pdfBtn").onclick = () => openPdf();
$("#sidePdfBtn").onclick = () => { $("#app").classList.remove("side-open"); openPdf(); };
$("#pdfForm").onsubmit = (e) => { e.preventDefault(); compilePdf(); };
$("#pdfRecompileBtn").onclick = () => compilePdf();
$("#pdfCancelBtn").onclick = () => pdfState.abortCtl?.abort();
$("#pdfSource").addEventListener("input", () => { renderPdfCandidates(); updatePdfOutputActions(); });
$("#pdfBrowseBtn").onclick = () => {
  const cur = $("#pdfSource").value.trim();
  const dir = cur && cur.includes("/") ? cur.slice(0, cur.lastIndexOf("/")) : (byId(state.active)?.cwd || state.meta?.root);
  pdfDlg.close();
  openFiles(dir, { pickerForPdf: true });
};
$("#pdfCopyLogBtn").onclick = () => copyText($("#pdfLog").textContent, "已复制编译日志");
$("#pdfOpenTabBtn").onclick = () => { if (pdfState.pdfPath) window.open(fileApiUrl(pdfState.pdfPath, true), "_blank", "noopener"); };
$("#pdfDownloadBtn").onclick = () => { if (pdfState.pdfPath) downloadServerFile(pdfState.pdfPath); };
$("#pdfCopyPathBtn").onclick = () => { if (pdfState.pdfPath) copyText(pdfState.pdfPath, "已复制 PDF 路径"); };
$("#pdfInsertBtn").onclick = () => { if (pdfState.pdfPath) insertPathToTerm(pdfState.pdfPath, pdfDlg); };
$("#pdfSendErrBtn").onclick = () => {
  const src = $("#pdfSource").value.trim();
  const tail = (pdfState.lastLog || $("#pdfLog").textContent).split("\n").filter(Boolean).slice(-25).join("\n");
  const msg = `编译 ${src} 失败，请帮我排查并修复以下报错：\n\n${tail}`;
  const t = state.terms.get(state.active);
  const s = byId(state.active);
  if (!t || !s?.alive) { toast("没有运行中的会话"); return; }
  pdfDlg.close();
  t.term.paste(msg);
  t.term.focus();
  toast("编译报错已填进终端输入框");
};
pdfDlg.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && !pdfState.compiling) {
    e.preventDefault();
    compilePdf();
  }
});
const requestClosePdf = () => {
  if (pdfState.compiling) {
    if (!confirm("正在编译 PDF，关闭将取消本次编译，确认关闭？")) return;
    pdfState.abortCtl?.abort();
  }
  pdfDlg.close();
};
$("#pdfClose").onclick = requestClosePdf;
pdfDlg.addEventListener("click", (e) => { if (e.target === pdfDlg) requestClosePdf(); });
pdfDlg.addEventListener("cancel", (e) => {
  if (pdfState.compiling) {
    e.preventDefault();
    requestClosePdf();
  }
});
pdfDlg.addEventListener("close", () => {
  pdfState.detectAbort?.abort();
  pdfState.previewAbort?.abort();
  $("#pdfFrame").removeAttribute("src");
  $("#pdfFrame").hidden = true;
  revokePdfBlob();
});

// ---------- Remote Browser (noVNC) ----------
const BROWSER_BRIDGE_NAME = "__webcli_tool_browser_bridge";
let browserCtl = null;
let browserModPromise = null;

function setBrowserEntriesVisible(visible) {
  $("#browserSideEntry").hidden = !visible;
  $("#browserBtn").hidden = !visible;
}

function setBrowserSideDot(key) {
  const dot = $("#browserSideDot");
  if (dot) dot.dataset.state = key || "idle";
}

async function ensureBrowserCtl() {
  if (browserCtl) return browserCtl;
  if (!browserModPromise) {
    browserModPromise = import(new URL("browser-client.js?v=2", BASE).href);
  }
  const mod = await browserModPromise;
  browserCtl = mod.createBrowserController({
    els: {
      screen: $("#browserScreen"),
      overlay: $("#browserOverlay"),
      overlayTitle: $("#browserOverlayTitle"),
      overlayDesc: $("#browserOverlayDesc"),
      overlayPrimaryBtn: $("#browserOverlayPrimaryBtn"),
      overlayRefreshBtn: $("#browserOverlayRefreshBtn"),
      statusDot: $("#browserViewDot"),
      statusMeta: $("#browserViewMeta"),
      urlForm: $("#browserUrlForm"),
      urlInput: $("#browserUrlInput"),
      textBtn: $("#browserTextBtn"),
      textBar: $("#browserTextBar"),
      textForm: $("#browserTextForm"),
      textInput: $("#browserTextInput"),
      textCloseBtn: $("#browserTextCloseBtn"),
      clipPreview: $("#browserClipPreview"),
      clipCopyBtn: $("#browserClipCopyBtn"),
      scaleBtn: $("#browserScaleBtn"),
      reconnectBtn: $("#browserReconnectBtn"),
      restartChromeBtn: $("#browserRestartChromeBtn"),
      powerBtn: $("#browserPowerBtn"),
    },
    base: BASE,
    wsBase: WS_BASE,
    getMeta: () => state.meta,
    runTool,
    activeToolIds,
    toast,
    copyText,
    onStatusChange: (key) => setBrowserSideDot(key),
  });
  return browserCtl;
}

async function openBrowserView() {
  state.view = "browser";
  $("#app").classList.remove("side-open");
  renderTree();
  renderBar();
  try {
    const ctl = await ensureBrowserCtl();
    await ctl.open({ autoConnect: true });
  } catch (err) {
    $("#browserOverlay").hidden = false;
    $("#browserOverlayTitle").textContent = "加载远程浏览器模块失败";
    $("#browserOverlayDesc").textContent = err.message || String(err);
    $("#browserOverlayPrimaryBtn").hidden = true;
    setBrowserSideDot("error");
    $("#browserViewDot").dataset.state = "error";
    $("#browserViewMeta").textContent = "加载失败";
  }
}

function closeBrowserView() {
  if (state.view !== "browser") return;
  state.view = "term";
  renderTree();
  renderBar();
  const t = state.terms.get(state.active);
  if (t) {
    safeFit(t);
    t.term.focus();
  }
}

async function probeBrowserAvailability() {
  if (state.meta?.browser) {
    setBrowserEntriesVisible(!!state.meta.browser.enabled);
    if (state.meta.browser.enabled) {
      fetch(new URL("api/browser/status", BASE), { cache: "no-store" })
        .then((r) => r.json())
        .then((st) => {
          if (st?.ok) setBrowserSideDot((st.running ?? st.sock_ready) ? "connected" : "idle");
        })
        .catch(() => {});
    }
    return;
  }
  // Zero-restart fallback: backend PID has not restarted yet, so probe via tools.py.
  try {
    const { data } = await runTool({ action: "browser_status" }, { label: "browser_probe" });
    if (data?.ok && data.enabled) {
      state.browserMeta = data;
      setBrowserEntriesVisible(true);
      setBrowserSideDot((data.running ?? data.sock_ready) ? "connected" : "idle");
      if (state.view === "browser") openBrowserView();
    }
  } catch (_) {
    // browser integration not configured
  }
}

$("#browserSideEntry").onclick = () => openBrowserView();
$("#browserBtn").onclick = () => openBrowserView();
$("#browserBarSideBtn").onclick = toggleSide;
$("#browserBackBtn").onclick = closeBrowserView;
$("#browserTabBtn").onclick = () => {
  window.open(new URL("browser.html", BASE), "_blank", "noopener");
};

// ---------- WeChat Desktop (noVNC) ----------
let wechatCtl = null;

function setWechatEntriesVisible(visible) {
  $("#wechatSideEntry").hidden = !visible;
  $("#wechatBtn").hidden = !visible;
}

function setWechatSideDot(key) {
  const dot = $("#wechatSideDot");
  if (dot) dot.dataset.state = key || "idle";
}

async function ensureWechatCtl() {
  if (wechatCtl) return wechatCtl;
  if (!browserModPromise) {
    browserModPromise = import(new URL("browser-client.js?v=2", BASE).href);
  }
  const mod = await browserModPromise;
  wechatCtl = mod.createBrowserController({
    kind: "wechat",
    els: {
      screen: $("#wechatScreen"),
      overlay: $("#wechatOverlay"),
      overlayTitle: $("#wechatOverlayTitle"),
      overlayDesc: $("#wechatOverlayDesc"),
      overlayPrimaryBtn: $("#wechatOverlayPrimaryBtn"),
      overlayRefreshBtn: $("#wechatOverlayRefreshBtn"),
      statusDot: $("#wechatViewDot"),
      statusMeta: $("#wechatViewMeta"),
      textBtn: $("#wechatTextBtn"),
      textBar: $("#wechatTextBar"),
      textForm: $("#wechatTextForm"),
      textInput: $("#wechatTextInput"),
      textCloseBtn: $("#wechatTextCloseBtn"),
      clipPreview: $("#wechatClipPreview"),
      clipCopyBtn: $("#wechatClipCopyBtn"),
      scaleBtn: $("#wechatScaleBtn"),
      reconnectBtn: $("#wechatReconnectBtn"),
      restartChromeBtn: $("#wechatRestartAppBtn"),
      powerBtn: $("#wechatPowerBtn"),
    },
    base: BASE,
    wsBase: WS_BASE,
    getMeta: () => state.meta,
    runTool,
    activeToolIds,
    toast,
    copyText,
    onStatusChange: (key) => setWechatSideDot(key),
  });
  return wechatCtl;
}

async function openWechatView() {
  state.view = "wechat";
  $("#app").classList.remove("side-open");
  renderTree();
  renderBar();
  try {
    const ctl = await ensureWechatCtl();
    await ctl.open({ autoConnect: true });
  } catch (err) {
    $("#wechatOverlay").hidden = false;
    $("#wechatOverlayTitle").textContent = "加载微信桌面模块失败";
    $("#wechatOverlayDesc").textContent = err.message || String(err);
    $("#wechatOverlayPrimaryBtn").hidden = true;
    setWechatSideDot("error");
    $("#wechatViewDot").dataset.state = "error";
    $("#wechatViewMeta").textContent = "加载失败";
  }
}

function closeWechatView() {
  if (state.view !== "wechat") return;
  state.view = "term";
  renderTree();
  renderBar();
  const t = state.terms.get(state.active);
  if (t) {
    safeFit(t);
    t.term.focus();
  }
}

async function probeWechatAvailability() {
  if (state.meta?.wechat) {
    setWechatEntriesVisible(!!state.meta.wechat.enabled);
    if (state.meta.wechat.enabled) {
      fetch(new URL("api/wechat/status", BASE), { cache: "no-store" })
        .then((r) => r.json())
        .then((st) => {
          if (st?.ok) setWechatSideDot((st.running ?? st.sock_ready) ? "connected" : "idle");
        })
        .catch(() => {});
    }
    return;
  }
  // Zero-restart fallback: probe via tools.py when backend PID has not restarted yet.
  try {
    const { data } = await runTool({ action: "wechat_status" }, { label: "wechat_probe" });
    if (data?.ok && data.enabled) {
      state.wechatMeta = data;
      setWechatEntriesVisible(true);
      setWechatSideDot((data.running ?? data.sock_ready) ? "connected" : "idle");
      if (state.view === "wechat") openWechatView();
    }
  } catch (_) {
    // wechat integration not configured
  }
}

$("#wechatSideEntry").onclick = () => openWechatView();
$("#wechatBtn").onclick = () => openWechatView();
$("#wechatBarSideBtn").onclick = toggleSide;
$("#wechatBackBtn").onclick = closeWechatView;
$("#wechatTabBtn").onclick = () => {
  window.open(new URL("wechat.html", BASE), "_blank", "noopener");
};

// ---------- One-Click Resource Broadcast ----------
const broadcastDlg = $("#broadcastDlg");
const broadcastState = { targets: [], selected: new Set(), preset: "balanced", busy: false, loading: false };
const BROADCAST_STATE_LABEL = {
  working: "运行中", running: "运行中", idle: "空闲", done: "已完成", blocked: "等待确认", unknown: "未知",
};

function currentResourceSummary() {
  const m = state.stats;
  if (!m || m.cpu?.used == null) return { cpuPct: 0, memPct: 0, throttled: 0, text: "当前开发机负载偏高", pill: "读取中…", lv: "ok" };
  const c = m.cpu, mem = m.mem;
  const cpuPct = c.limit ? (c.used / c.limit) * 100 : 0;
  const memPct = mem.limit ? (mem.used / mem.limit) * 100 : 0;
  const throttled = c.throttled || 0;
  const lv = (cpuPct >= 90 || memPct >= 90 || throttled > 20) ? "crit" : ((cpuPct >= 70 || memPct >= 70) ? "warn" : "ok");
  const cpuTxt = `${c.used.toFixed(1)}/${+c.limit.toFixed(1)} 核 (${cpuPct.toFixed(0)}%)`;
  const memTxt = `${fmtGiB(mem.used)}/${fmtGiB(mem.limit)} GiB (${memPct.toFixed(0)}%)`;
  const thrTxt = throttled > 5 ? `，限流 ${throttled.toFixed(0)}%` : "";
  return {
    cpuPct,
    memPct,
    throttled,
    lv,
    pill: `CPU ${cpuPct.toFixed(0)}% · 内存 ${fmtGiB(mem.used)}/${fmtGiB(mem.limit)} GiB`,
    text: `当前开发机 CPU ${cpuTxt}、内存 ${memTxt}${thrTxt}`,
  };
}

function buildBroadcastPreset(preset) {
  const r = currentResourceSummary();
  if (preset === "mem") {
    return `[资源紧急提醒] ${r.text}，接近 OOM。请立即停止高内存任务/多余并发与多余浏览器实例，清理不再使用的子进程，检查 /sys/fs/cgroup/memory.current，暂缓大编译或批量脚本，待内存回落后再串行继续。`;
  }
  if (preset === "cpu") {
    return `[资源提醒] ${r.text}，CPU 已严重打满。请立即降低并发（改为串行或最多 1–2 个 worker/线程，避免 -j$(nproc) / pytest -n auto），检查是否有失控子进程需要停止，避免触发卡顿或 OOM。`;
  }
  return `[资源提醒] ${r.text}。请立即控制并发（默认最多 1–2 线程/worker，不要用 -j$(nproc) 或 pytest -n auto），先查看 /sys/fs/cgroup/memory.current 与 memory.max，清理闲置子进程或多余无头浏览器，重任务串行执行以防 OOM。`;
}

function updateBroadcastStatsPill() {
  const pill = $("#broadcastStatsPill");
  if (!pill) return;
  const r = currentResourceSummary();
  pill.textContent = r.pill;
  pill.dataset.level = r.lv;
}

function syncBroadcastPresetBtns() {
  document.querySelectorAll("#broadcastPresets [data-preset]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.preset === broadcastState.preset);
  });
}

function computeSessionUsage() {
  const usage = new Map();
  const top = state.stats?.top || [];
  for (const p of top) {
    if (!p.session) continue;
    const prev = usage.get(p.session) || { cpu: 0, rss: 0 };
    prev.cpu += p.cpu || 0;
    prev.rss += p.rss || 0;
    usage.set(p.session, prev);
  }
  return usage;
}

function applyBroadcastSelection(mode) {
  const next = new Set();
  for (const t of broadcastState.targets) {
    if (t.disabled) continue;
    if (mode === "none") continue;
    if (mode === "recommended") {
      if (t.source === "webcli" || ["working", "running", "idle"].includes(t.status)) next.add(t.key);
    } else if (mode === "working") {
      if (t.source === "webcli" || ["working", "running"].includes(t.status)) next.add(t.key);
    } else if (mode === "all") {
      next.add(t.key);
    }
  }
  broadcastState.selected = next;
  renderBroadcastTargets();
}

function renderBroadcastTargets() {
  const box = $("#broadcastTargets");
  const countEl = $("#broadcastSelCount");
  const sendBtn = $("#broadcastSendBtn");
  const sel = broadcastState.selected;
  if (!broadcastState.targets.length) {
    box.replaceChildren(el("p", "broadcast-empty", broadcastState.loading ? "正在读取在线 Agent…" : "暂无可广播的在线 Agent（claude / codex / agy）。"));
    countEl.textContent = "已选 0";
    sendBtn.disabled = true;
    return;
  }
  const usage = computeSessionUsage();
  const groups = [
    ["webcli 会话", broadcastState.targets.filter((t) => t.source === "webcli")],
    ["Persona Agent (herdr)", broadcastState.targets.filter((t) => t.source === "persona")],
  ];
  const nodes = [];
  for (const [heading, items] of groups) {
    if (!items.length) continue;
    nodes.push(el("div", "broadcast-group-h", `${heading} (${items.length})`));
    for (const t of items) {
      const row = el("label", "broadcast-item" + (t.disabled ? " disabled" : ""));
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = sel.has(t.key);
      cb.disabled = t.disabled || broadcastState.busy;
      cb.onchange = () => {
        if (cb.checked) sel.add(t.key);
        else sel.delete(t.key);
        countEl.textContent = `已选 ${sel.size}`;
        sendBtn.disabled = broadcastState.busy || sel.size === 0;
      };
      const kindBadge = el("span", "broadcast-badge", KIND_LABEL[t.agent] || t.agent || "agent");
      const title = el("span", "broadcast-title", t.title);
      title.title = t.title;
      row.append(cb, kindBadge, title);
      if (t.source === "webcli") {
        const u = usage.get(t.id);
        if (u && (u.cpu >= 15 || u.rss >= 512 * 1024 * 1024)) {
          const hot = el("span", "broadcast-badge hot", `${u.cpu.toFixed(0)}% · ${fmtMiB(u.rss)}`);
          row.append(hot);
        }
      }
      const stBadge = el("span", "broadcast-badge", BROADCAST_STATE_LABEL[t.status] || t.status || "在线");
      stBadge.dataset.state = t.status || "";
      row.append(stBadge);
      nodes.push(row);
    }
  }
  box.replaceChildren(...nodes);
  countEl.textContent = `已选 ${sel.size}`;
  sendBtn.disabled = broadcastState.busy || sel.size === 0;
}

async function refreshBroadcastTargets({ preserveSelection = false } = {}) {
  broadcastState.loading = true;
  if (!preserveSelection) renderBroadcastTargets();
  const prevSel = new Set(broadcastState.selected);
  const targets = [];
  for (const s of state.sessions) {
    if (!s.alive || (s.name || "").startsWith("__webcli_tool_") || !["claude", "codex", "agy"].includes(s.kind)) continue;
    targets.push({
      key: `webcli:${s.id}`,
      source: "webcli",
      id: s.id,
      agent: s.kind,
      status: "running",
      disabled: false,
      title: `${titleOf(s)} · ${shortPath(s.cwd || "")}`,
    });
  }
  try {
    const pData = await fetch(new URL("api/persona", BASE), { cache: "no-store" }).then((r) => (r.ok ? r.json() : null));
    for (const ps of pData?.sessions || []) {
      for (const a of ps.agents || []) {
        const st = a.agent_status || "unknown";
        const name = personaName(a);
        targets.push({
          key: `persona:${ps.id}:${a.pane_id}:${a.terminal_id}`,
          source: "persona",
          session: ps.id,
          pane_id: a.pane_id,
          terminal_id: a.terminal_id,
          agent: a.agent,
          status: st,
          disabled: st === "blocked",
          title: `${name}${a.cwd ? ` · ${shortPath(a.cwd)}` : ""}`,
        });
      }
    }
  } catch (_) {
    // Persona offline is non-fatal; keep webcli targets
  }
  broadcastState.targets = targets;
  broadcastState.loading = false;
  if (preserveSelection) {
    const valid = new Set(targets.filter((t) => !t.disabled).map((t) => t.key));
    broadcastState.selected = new Set([...prevSel].filter((k) => valid.has(k)));
    renderBroadcastTargets();
  } else {
    applyBroadcastSelection("recommended");
  }
}

async function openBroadcast() {
  if (!broadcastDlg) return;
  const r = currentResourceSummary();
  broadcastState.preset = r.memPct >= 80 ? "mem" : (r.cpuPct >= 80 && r.memPct < 70 ? "cpu" : "balanced");
  syncBroadcastPresetBtns();
  $("#broadcastText").value = buildBroadcastPreset(broadcastState.preset);
  $("#broadcastResults").hidden = true;
  $("#broadcastResults").replaceChildren();
  updateBroadcastStatsPill();
  if (!broadcastDlg.open) broadcastDlg.showModal();
  await refreshBroadcastTargets({ preserveSelection: false });
}

function sendTermBroadcastFallback(sid, clean, submit) {
  const payload = `\x1b[200~${clean}\x1b[201~`;
  const existing = state.terms.get(sid);
  if (existing?.ws?.readyState === WebSocket.OPEN) {
    existing.ws.send(JSON.stringify({ t: "i", d: payload }));
    if (submit) setTimeout(() => { if (existing.ws?.readyState === WebSocket.OPEN) existing.ws.send(JSON.stringify({ t: "i", d: "\r" })); }, 160);
    return Promise.resolve({ ok: true, source: "webcli", id: sid });
  }
  return new Promise((resolve) => {
    let settled = false;
    const finish = (res) => { if (!settled) { settled = true; resolve(res); } };
    const ws = new WebSocket(WS_BASE + "ws/term/" + sid);
    const timer = setTimeout(() => { try { ws.close(); } catch (_) {} finish({ ok: false, source: "webcli", id: sid, error: "连接超时" }); }, 5000);
    ws.onopen = () => {
      // Do NOT send {"t":"r"} resize so background sessions never flicker or SIGWINCH.
      ws.send(JSON.stringify({ t: "i", d: payload }));
      if (submit) {
        setTimeout(() => {
          try { if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ t: "i", d: "\r" })); } catch (_) {}
          setTimeout(() => { clearTimeout(timer); try { ws.close(); } catch (_) {} finish({ ok: true, source: "webcli", id: sid }); }, 140);
        }, 160);
      } else {
        setTimeout(() => { clearTimeout(timer); try { ws.close(); } catch (_) {} finish({ ok: true, source: "webcli", id: sid }); }, 140);
      }
    };
    ws.onerror = () => { clearTimeout(timer); try { ws.close(); } catch (_) {} finish({ ok: false, source: "webcli", id: sid, error: "WebSocket 失败" }); };
    ws.onclose = () => { clearTimeout(timer); finish({ ok: false, source: "webcli", id: sid, error: "连接提前关闭" }); };
  });
}

function renderBroadcastResults(sent, failed, results) {
  const box = $("#broadcastResults");
  const targetByKey = new Map();
  for (const t of broadcastState.targets) {
    if (t.source === "webcli") targetByKey.set(`webcli:${t.id}`, t.title);
    else targetByKey.set(`persona:${t.session}:${t.pane_id}`, t.title);
  }
  const sum = el("div", "broadcast-results-sum", `广播完成：成功 ${sent} 个，失败/跳过 ${failed} 个`);
  const rows = results.map((res) => {
    const label = res.source === "webcli"
      ? (targetByKey.get(`webcli:${res.id}`) || res.id)
      : (targetByKey.get(`persona:${res.session}:${res.pane_id}`) || `${res.session}/${res.pane_id}`);
    return el("div", "broadcast-res-row " + (res.ok ? "ok" : "err"), `${res.ok ? "✓" : "✗"} ${label}${res.ok ? "" : ` — ${res.error || "失败"}`}`);
  });
  box.replaceChildren(sum, ...rows);
  box.hidden = false;
}

async function sendBroadcast() {
  if (broadcastState.busy) return;
  const raw = ($("#broadcastText").value || "").trim();
  const clean = raw.replace(/\s*\r?\n\s*/g, " ").trim();
  if (!clean) { toast("请输入要广播的提醒内容"); return; }
  const picked = broadcastState.targets.filter((t) => broadcastState.selected.has(t.key) && !t.disabled);
  if (!picked.length) { toast("请至少选择一个 Agent"); return; }
  const submit = !!$("#broadcastSubmit").checked;
  const webcliTargets = picked.filter((t) => t.source === "webcli");
  const personaTargets = picked.filter((t) => t.source === "persona");

  broadcastState.busy = true;
  $("#broadcastSendBtn").disabled = true;
  $("#broadcastSendBtn").textContent = "广播中…";
  renderBroadcastTargets();
  try {
    let sent = 0;
    let failed = 0;
    let results = [];
    if (state.meta?.broadcast) {
      const resp = await api("api/broadcast", {
        method: "POST",
        body: {
          text: clean,
          submit,
          webcli_ids: webcliTargets.map((t) => t.id),
          persona_targets: personaTargets.map((t) => ({
            session: t.session, pane_id: t.pane_id, terminal_id: t.terminal_id, agent: t.agent,
          })),
        },
      });
      sent = resp.sent || 0;
      failed = resp.failed || 0;
      results = resp.results || [];
    } else {
      // Zero-restart fallback against live server.py without /api/broadcast
      const wRes = await Promise.all(webcliTargets.map((t) => sendTermBroadcastFallback(t.id, clean, submit)));
      for (const r of wRes) {
        if (r.ok) sent++; else failed++;
        results.push(r);
      }
      if (personaTargets.length) {
        try {
          const { data } = await runTool({
            action: "persona_broadcast",
            text: clean,
            targets: personaTargets.map((t) => ({
              session: t.session, pane_id: t.pane_id, terminal_id: t.terminal_id, agent: t.agent,
            })),
          }, { label: "broadcast" });
          sent += data.sent || 0;
          failed += data.failed || 0;
          results.push(...(data.results || []));
        } catch (err) {
          failed += personaTargets.length;
          for (const pt of personaTargets) {
            results.push({ ok: false, source: "persona", session: pt.session, pane_id: pt.pane_id, error: err.message });
          }
        }
      }
    }
    renderBroadcastResults(sent, failed, results);
    toast(failed ? `已广播给 ${sent} 个 Agent（失败/跳过 ${failed}）` : `已广播给 ${sent} 个 Agent`);
  } catch (err) {
    toast("广播失败：" + err.message);
  } finally {
    broadcastState.busy = false;
    $("#broadcastSendBtn").textContent = "立即广播";
    renderBroadcastTargets();
  }
}

$("#sideBroadcastTool")?.addEventListener("click", openBroadcast);
$("#sideBroadcastBtn")?.addEventListener("click", openBroadcast);
$("#broadcastChip")?.addEventListener("click", openBroadcast);
$("#personaBroadcastBtn")?.addEventListener("click", openBroadcast);
$("#monBroadcastBtn")?.addEventListener("click", openBroadcast);
$("#broadcastClose")?.addEventListener("click", () => broadcastDlg.close());
$("#broadcastCancelBtn")?.addEventListener("click", () => broadcastDlg.close());
broadcastDlg?.addEventListener("click", (e) => { if (e.target === broadcastDlg) broadcastDlg.close(); });
$("#broadcastRefreshBtn")?.addEventListener("click", () => refreshBroadcastTargets({ preserveSelection: true }));
$("#broadcastSendBtn")?.addEventListener("click", sendBroadcast);
document.querySelectorAll("#broadcastPresets [data-preset]").forEach((btn) => {
  btn.onclick = () => {
    broadcastState.preset = btn.dataset.preset;
    syncBroadcastPresetBtns();
    $("#broadcastText").value = buildBroadcastPreset(broadcastState.preset);
  };
});
document.querySelectorAll("#broadcastDlg [data-sel]").forEach((btn) => {
  btn.onclick = () => applyBroadcastSelection(btn.dataset.sel);
});
window.addEventListener("pagehide", () => { browserCtl?.destroy(); wechatCtl?.destroy(); });

// ---------- boot ----------
const IS_MAC = /Mac|iPhone|iPad/i.test(navigator.userAgentData?.platform || navigator.platform || navigator.userAgent);
if (IS_MAC) {
  document.querySelectorAll(".keys kbd").forEach((k) => { if (k.textContent === "Alt") k.textContent = "⌥"; });
  document.querySelectorAll("[title*='Alt+']").forEach((node) => {
    node.title = node.title.replace(/Alt\+/g, "⌥");
  });
}
(async () => {
  try {
    state.meta = await api("api/meta");
    state.folded = state.meta.folded || {};
    $("#host").textContent = state.meta.host;
    $("#personaBtn").hidden = !state.meta.persona;
    if (state.meta.browser?.enabled) setBrowserEntriesVisible(true);
    if (state.meta.wechat?.enabled) setWechatEntriesVisible(true);
  } catch (e) {
    toast("连不上后端：" + e.message);
    state.meta = { recent: [], kinds: {}, root: "" };
  }
  const initView = new URLSearchParams(location.search).get("view");
  if (initView === "persona" || location.hash === "#persona") {
    openPersonaView();
  } else if (initView === "browser" || location.hash === "#browser") {
    openBrowserView();
  } else if (initView === "wechat" || location.hash === "#wechat") {
    openWechatView();
  }
  connectEvents();
  loadHistory();
  probeBrowserAvailability();
  probeWechatAvailability();
  setTimeout(() => { if (!state.gpfsNative && !document.hidden) pollGpfsFallback({ probe: "full" }); }, 1500);
})();
