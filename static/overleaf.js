import * as pdfjsLib from "./vendor/pdfjs/pdf.min.mjs";

const $ = (s) => document.querySelector(s);
const BASE = new URL(".", location.href);
const WS_BASE = BASE.href.replace(/^http/, "ws");
pdfjsLib.GlobalWorkerOptions.workerSrc = new URL("vendor/pdfjs/pdf.worker.min.mjs", BASE).href;

const INTERNAL_PREFIX = "__webcli_tool_";
const TOOL_RES_START = "__WEBCLI_RES__";
const TOOL_RES_END = "__END__";
const ANSI_RE = /\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]/g;
const EXIT_NOTE_RE = /\n?\[进程已退出，代码 -?\d+\]\n?/g;

const IMAGE_EXTS = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"]);
const BINARY_EXTS = new Set([".pdf", ".zip", ".tar", ".gz", ".xz", ".xlsx", ".docx", ".pptx", ".whl", ".so", ".o", ".pyc", ".ttf", ".otf", ".woff", ".woff2", ".mp4", ".mp3", ".wav"]);
const TEX_COMMANDS = [
  "\\section{}", "\\subsection{}", "\\subsubsection{}", "\\paragraph{}",
  "\\textbf{}", "\\textit{}", "\\emph{}", "\\texttt{}", "\\underline{}",
  "\\cite{}", "\\citep{}", "\\citet{}", "\\ref{}", "\\eqref{}", "\\label{}",
  "\\includegraphics[width=\\linewidth]{}", "\\caption{}", "\\centering",
  "\\input{}", "\\include{}", "\\footnote{}", "\\url{}", "\\href{}{}",
  "\\begin{figure}[t]\n  \\centering\n  \\includegraphics[width=\\linewidth]{}\n  \\caption{}\n  \\label{fig:}\n\\end{figure}",
  "\\begin{table}[t]\n  \\centering\n  \\caption{}\n  \\label{tab:}\n  \\begin{tabular}{ll}\n    \\toprule\n    A & B \\\\\n    \\midrule\n    1 & 2 \\\\\n    \\bottomrule\n  \\end{tabular}\n\\end{table}",
  "\\begin{equation}\n  \n\\end{equation}",
  "\\begin{itemize}\n  \\item \n\\end{itemize}",
  "\\begin{enumerate}\n  \\item \n\\end{enumerate}",
];

const loadPref = (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch (_) { return d; } };
const savePref = (k, v) => localStorage.setItem(k, JSON.stringify(v));

const state = {
  meta: { root: "", recent: [] },
  projectDir: "",
  projectName: "",
  entries: [],
  expandedDirs: new Set(),
  mainCandidates: [],
  mainTex: "",
  compilers: [],
  bibKeys: [],
  labels: [],
  tabs: [],         // ordered list of open file paths
  activePath: null, // currently shown file path (text buffer or asset)
  buffers: new Map(), // path -> { path, rel, name, doc, savedText, mtime, dirty, conflict }
  diagnostics: [],
  lastLog: "",
  compiling: false,
  compileAbort: null,
  compileTimer: null,
  pdfPath: null,
  synctexPath: null,
  synctex: null,
  pdfDoc: null,
  pdfScaleMode: "fit", // "fit" or number
  pdfScale: 1.0,
  pdfPageCount: 0,
  pdfCurrentPage: 1,
  pdfObserver: null,
  pdfPageEls: [],
  pdfRenderTokens: new Map(),
  pdfRenderTasks: new Map(),
  assetBlobUrl: null,
  settings: loadPref("webcli.overleaf.settings", {
    engine: "auto",
    outdir: "",
    offline: false,
    keepLogs: false,
    autoCompile: true,
    wrap: true,
    fontSize: 13,
  }),
};

// ---------- Theme ----------
function currentTheme() {
  const saved = localStorage.getItem("webcli.theme");
  if (saved) return saved;
  return matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
}
function applyTheme(name) {
  document.documentElement.dataset.theme = name;
}
$("#themeBtn").onclick = () => {
  const next = currentTheme() === "dark" ? "light" : "dark";
  localStorage.setItem("webcli.theme", next);
  applyTheme(next);
};
applyTheme(currentTheme());

// ---------- Helpers ----------
let toastTimer;
function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("on");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("on"), 2400);
}
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}
function fmtBytes(n) {
  if (n == null || n < 0) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KiB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MiB`;
}
function ago(ts) {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "刚刚";
  if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
  if (s < 86400) return `${Math.floor(s / 3600)} 小时前`;
  return `${Math.floor(s / 86400)} 天前`;
}
function shortPath(p) {
  const root = state.meta.root || "";
  if (!root) return p;
  if (p === root) return "~";
  return p.startsWith(root + "/") ? "~/" + p.slice(root.length + 1) : p;
}
function relPath(p) {
  if (!state.projectDir) return p;
  return p.startsWith(state.projectDir + "/") ? p.slice(state.projectDir.length + 1) : p;
}
function extOf(name) {
  const i = name.lastIndexOf(".");
  return i > 0 ? name.slice(i).toLowerCase() : "";
}
function fileApiUrl(path, bust = false) {
  return String(new URL("api/file?path=" + encodeURIComponent(path) + (bust ? "&t=" + Date.now() : ""), BASE));
}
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
function utf8ToBase64(str) {
  const bytes = new TextEncoder().encode(str);
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}
function base64ToUtf8(b64) {
  const bin = atob(b64.replace(/\s+/g, ""));
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new TextDecoder("utf-8").decode(bytes);
}
async function copyText(text, okMsg = "已复制") {
  try {
    await navigator.clipboard.writeText(text);
    toast(okMsg);
  } catch (_) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.cssText = "position:fixed;opacity:0";
    document.body.append(ta);
    ta.select();
    try { document.execCommand("copy"); toast(okMsg); } catch (__) { toast("复制失败"); }
    ta.remove();
  }
}

const shQuote = (s) => "'" + String(s).replace(/'/g, "'\\''") + "'";

// ---------- Zero-Restart Tool Runner ----------
async function runTool(req, { onLog, signal, label } = {}) {
  if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
  const root = state.meta.root || "";
  const safeCwd = state.meta.recent?.[0] || root;
  const toolsPath = state.meta.tools_path || (root ? `${root}/webcli/tools.py` : "tools.py");
  const b64 = utf8ToBase64(JSON.stringify(req));
  const envPrefix = root ? `WEBCLI_ROOT=${shQuote(root)} ` : "";
  const cmd = `${envPrefix}exec python3 -I ${shQuote(toolsPath)} ${b64}`;
  const sess = await api("api/sessions", {
    method: "POST",
    body: {
      kind: "shell",
      cwd: safeCwd,
      args: `-c ${shQuote(cmd)}`,
      name: `${INTERNAL_PREFIX}ol_${label || req.action || "op"}`,
    },
  });
  const sid = sess.id;
  let ws = null;
  let fullRaw = "";
  let emittedLogLen = 0;
  let foundSentinel = false;
  let deleted = false;
  const decoder = new TextDecoder("utf-8");

  const cleanupSession = () => {
    if (deleted) return Promise.resolve();
    deleted = true;
    return fetch(new URL(`api/sessions/${sid}`, BASE), { method: "DELETE" }).catch(() => {});
  };

  const flushLog = (final = false) => {
    if (!onLog || foundSentinel) return;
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
      throw new Error(log.split("\n").filter(Boolean).slice(-3).join(" / ") || `工具异常退出 (${exitCode})`);
    }
    const data = JSON.parse(base64ToUtf8(clean.slice(start + TOOL_RES_START.length, end)));
    return { data, log, exitCode };
  } finally {
    try { ws?.close(); } catch (_) {}
    await cleanupSession();
  }
}

async function uploadToStaging(blobOrFile, filename) {
  const res = await fetch(new URL("api/upload", BASE), {
    method: "POST",
    headers: { "X-Filename": encodeURIComponent(filename) },
    body: blobOrFile,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `上传失败 HTTP ${res.status}`);
  return data.path;
}

// ---------- SyncTeX v1 Pure-JS Parser ----------
function normalizeSyncPath(raw, baseDir) {
  let p = (raw || "").trim();
  if (!p) return "";
  if (!p.startsWith("/") && baseDir) p = baseDir + "/" + p;
  const parts = [];
  for (const seg of p.split("/")) {
    if (!seg || seg === ".") continue;
    if (seg === "..") parts.pop();
    else parts.push(seg);
  }
  return "/" + parts.join("/");
}

async function decompressMaybeGzip(buf) {
  const bytes = new Uint8Array(buf);
  if (bytes.length >= 2 && bytes[0] === 0x1f && bytes[1] === 0x8b && typeof DecompressionStream !== "undefined") {
    const ds = new DecompressionStream("gzip");
    const stream = new Blob([bytes]).stream().pipeThrough(ds);
    return await new Response(stream).text();
  }
  return new TextDecoder("utf-8", { fatal: false }).decode(bytes);
}

function parseSyncTeX(text, projectDir) {
  const inputs = new Map(); // tag -> normalized path
  let unit = 1;
  let mag = 1000;
  let xOffset = 0;
  let yOffset = 0;
  let page = 0;
  const pages = new Map(); // page -> [{ tag, line, x, y, w, h, kind }]
  const byFileLine = new Map(); // tag -> Map<line, box[]>

  // Header + Content pass
  const lines = text.split(/\r?\n/);
  let inContent = false;
  let scale = 1 / 65781.76;
  let xOffPt = 0;
  let yOffPt = 0;
  let hboxLeft = 0;
  let hboxRight = 612;
  let hboxTop = 0;
  let hboxHeight = 12;

  const pushBox = (tag, line, x, y, w, h, kind) => {
    if (!tag || !line || !page) return;
    const box = { page, tag, line, x, y, w: Math.max(w, 8), h: Math.max(h, 9), kind };
    let plist = pages.get(page);
    if (!plist) { plist = []; pages.set(page, plist); }
    plist.push(box);
    let fl = byFileLine.get(tag);
    if (!fl) { fl = new Map(); byFileLine.set(tag, fl); }
    let bl = fl.get(line);
    if (!bl) { bl = []; fl.set(line, bl); }
    bl.push(box);
  };

  for (let i = 0; i < lines.length; i++) {
    const ln = lines[i];
    if (!ln) continue;
    if (!inContent) {
      if (ln.startsWith("Input:")) {
        const rest = ln.slice(6);
        const c = rest.indexOf(":");
        if (c > 0) {
          const tag = Number(rest.slice(0, c));
          const fp = normalizeSyncPath(rest.slice(c + 1), projectDir);
          if (tag && fp) inputs.set(tag, fp);
        }
      } else if (ln.startsWith("Unit:")) {
        unit = Number(ln.slice(5)) || 1;
      } else if (ln.startsWith("Magnification:")) {
        mag = Number(ln.slice(14)) || 1000;
      } else if (ln.startsWith("X Offset:")) {
        xOffset = Number(ln.slice(9)) || 0;
      } else if (ln.startsWith("Y Offset:")) {
        yOffset = Number(ln.slice(9)) || 0;
      } else if (ln === "Content:") {
        inContent = true;
        scale = (unit * (mag / 1000)) / 65781.76;
        xOffPt = xOffset * scale;
        yOffPt = yOffset * scale;
      }
      continue;
    }

    const ch = ln[0];
    if (ch === "{") {
      page = Number(ln.slice(1)) || 0;
      continue;
    }
    if (ch === "}") {
      page = 0;
      continue;
    }
    if (ch === "P" && ln.startsWith("Postamble:")) break;
    if (!page) continue;

    // Parse hbox '(', void hbox 'h', math '$', current 'x', glue 'g'
    // (Skip 'k' kerns which in SyncTeX include trailing right-margin fill glue/kerns.)
    if (ch === "(" || ch === "h") {
      const colon1 = ln.indexOf(":");
      const colon2 = ln.indexOf(":", colon1 + 1);
      if (colon1 < 0 || colon2 < 0) continue;
      const head = ln.slice(1, colon1).split(",");
      const tag = Number(head[0]);
      const line = Number(head[1]);
      const pos = ln.slice(colon1 + 1, colon2).split(",");
      const dim = ln.slice(colon2 + 1).split(",");
      const h = Number(pos[0]) * scale + xOffPt;
      const v = Number(pos[1]) * scale + yOffPt;
      const W = Math.abs(Number(dim[0])) * scale;
      const H = Math.max(0, Number(dim[1])) * scale;
      const D = Math.max(0, Number(dim[2])) * scale;
      const top = v - (H || 9);
      const height = (H + D) || 12;
      if (ch === "(" && W > 0 && height < 60) {
        hboxLeft = h;
        hboxRight = h + W;
        hboxTop = top;
        hboxHeight = height;
      }
      if (W > 0 && W < 650 && height < 120) {
        pushBox(tag, line, h, top, W, height, ch);
      }
    } else if (ch === "x" || ch === "$" || ch === "g") {
      const colon1 = ln.indexOf(":");
      if (colon1 < 0) continue;
      const colon2 = ln.indexOf(":", colon1 + 1);
      const head = ln.slice(1, colon1).split(",");
      const tag = Number(head[0]);
      const line = Number(head[1]);
      const posStr = colon2 > 0 ? ln.slice(colon1 + 1, colon2) : ln.slice(colon1 + 1);
      const pos = posStr.split(",");
      const h = Number(pos[0]) * scale + xOffPt;
      const v = Number(pos[1]) * scale + yOffPt;
      const top = hboxTop && Math.abs(v - (hboxTop + hboxHeight)) < 24 ? hboxTop : v - 10;
      const height = hboxHeight && hboxHeight < 40 ? hboxHeight : 12;
      const clampedX = Math.max(hboxLeft, Math.min(h, Math.max(hboxLeft, hboxRight - 14)));
      const w = Math.min(28, Math.max(12, hboxRight - clampedX));
      pushBox(tag, line, clampedX, top, w, height, ch);
    }
  }

  // Reverse lookup helper: path -> matching tags
  const findTagsForFile = (filePath) => {
    const norm = normalizeSyncPath(filePath, projectDir);
    const out = [];
    for (const [tag, p] of inputs) {
      if (p === norm) out.push(tag);
    }
    return out;
  };

  return {
    inputs,
    forward(filePath, targetLine) {
      const tags = findTagsForFile(filePath);
      if (!tags.length) return null;
      let bestBoxes = null;
      let bestDist = Infinity;
      for (const tag of tags) {
        const fl = byFileLine.get(tag);
        if (!fl) continue;
        if (fl.has(targetLine)) {
          bestBoxes = fl.get(targetLine);
          bestDist = 0;
          break;
        }
        for (const [ln, boxes] of fl) {
          const d = Math.abs(ln - targetLine);
          if (d < bestDist && d <= 20) {
            bestDist = d;
            bestBoxes = boxes;
          }
        }
      }
      if (!bestBoxes || !bestBoxes.length) return null;
      // Prefer hbox/point boxes ('(', 'h', 'x', '$') for accurate line bounds
      const hboxes = bestBoxes.filter((b) => b.kind === "(" || b.kind === "x" || b.kind === "$" || b.kind === "h");
      const use = hboxes.length ? hboxes : bestBoxes;
      const pageNum = use[0].page;
      const samePage = use.filter((b) => b.page === pageNum);
      let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
      for (const b of samePage) {
        minX = Math.min(minX, b.x);
        minY = Math.min(minY, b.y);
        maxX = Math.max(maxX, b.x + b.w);
        maxY = Math.max(maxY, b.y + b.h);
      }
      return {
        page: pageNum,
        x: Math.max(0, minX - 3),
        y: Math.max(0, minY - 2),
        w: Math.max(24, maxX - minX + 6),
        h: Math.max(14, maxY - minY + 4),
      };
    },
    inverse(pageNum, xPt, yPt) {
      const plist = pages.get(pageNum);
      if (!plist || !plist.length) return null;
      const isProjectTex = (tag) => {
        const p = inputs.get(tag);
        return p && (!projectDir || p.startsWith(projectDir + "/")) && !p.endsWith(".sty") && !p.endsWith(".cls");
      };
      let best = null;
      let bestScore = Infinity;
      for (const b of plist) {
        const fp = inputs.get(b.tag);
        if (!fp) continue;
        const projBonus = isProjectTex(b.tag) ? 0 : 5000;
        const dx = xPt < b.x ? b.x - xPt : (xPt > b.x + b.w ? xPt - (b.x + b.w) : 0);
        const dy = yPt < b.y ? b.y - yPt : (yPt > b.y + b.h ? yPt - (b.y + b.h) : 0);
        // Weight vertical distance heavier so clicks stay on the clicked line
        const dist = dx + dy * 3.5;
        const areaPenalty = (b.w * b.h) / 50000;
        const score = projBonus + dist * 10 + areaPenalty;
        if (score < bestScore) {
          bestScore = score;
          best = { file: fp, line: b.line };
        }
      }
      return best;
    },
  };
}

// ---------- CodeMirror 5 Editor ----------
let cm = null;
let outlineTimer = null;
let syncLineHandle = null;

function modeForFile(name) {
  const ext = extOf(name);
  if ([".tex", ".ltx", ".sty", ".cls", ".bib", ".bst"].includes(ext)) return "stex";
  if (ext === ".md" || ext === ".markdown") return "markdown";
  if (ext === ".py") return "python";
  if (ext === ".js" || ext === ".mjs" || ext === ".json") return "javascript";
  if (ext === ".css") return "css";
  if (ext === ".html" || ext === ".htm" || ext === ".xml" || ext === ".svg") return "xml";
  if (ext === ".sh" || ext === ".bash") return "shell";
  if (ext === ".yml" || ext === ".yaml") return "yaml";
  return null;
}

function latexHint(editor) {
  const cur = editor.getCursor();
  const lineText = editor.getLine(cur.line).slice(0, cur.ch);

  // \cite{...} autocomplete from project .bib keys
  const citeM = lineText.match(/\\cite[a-z*]*\{([^}]*)$/);
  if (citeM) {
    const raw = citeM[1];
    const lastComma = raw.lastIndexOf(",");
    const prefix = raw.slice(lastComma + 1).trim();
    const fromCh = cur.ch - prefix.length;
    const list = state.bibKeys
      .filter((k) => k.toLowerCase().includes(prefix.toLowerCase()))
      .slice(0, 40);
    if (list.length) return { list, from: CodeMirror.Pos(cur.line, fromCh), to: cur };
  }

  // \ref{...} / \eqref{...} autocomplete from project \label{}
  const refM = lineText.match(/\\(?:eq|page|auto|c|C)?ref\{([^}]*)$/);
  if (refM) {
    const prefix = refM[1];
    const fromCh = cur.ch - prefix.length;
    const list = state.labels
      .filter((lb) => lb.label.toLowerCase().includes(prefix.toLowerCase()))
      .slice(0, 40)
      .map((lb) => ({ text: lb.label, displayText: `${lb.label}  (${lb.rel}:${lb.line})` }));
    if (list.length) return { list, from: CodeMirror.Pos(cur.line, fromCh), to: cur };
  }

  // \command autocomplete
  const cmdM = lineText.match(/(\\[a-zA-Z]*)$/);
  if (cmdM) {
    const prefix = cmdM[1];
    const fromCh = cur.ch - prefix.length;
    const list = TEX_COMMANDS.filter((c) => c.toLowerCase().startsWith(prefix.toLowerCase()));
    if (list.length) return { list, from: CodeMirror.Pos(cur.line, fromCh), to: cur };
  }
  return null;
}

function ensureEditor() {
  if (cm) return cm;
  cm = CodeMirror($("#editorHost"), {
    lineNumbers: true,
    styleActiveLine: true,
    matchBrackets: true,
    autoCloseBrackets: true,
    lineWrapping: !!state.settings.wrap,
    foldGutter: true,
    gutters: ["cm-diag-gutter", "CodeMirror-linenumbers", "CodeMirror-foldgutter"],
    tabSize: 2,
    indentUnit: 2,
    extraKeys: {
      "Ctrl-Shift-J": () => doForwardSync(),
      "Cmd-Shift-J": () => doForwardSync(),
      "Ctrl-Space": (ed) => ed.showHint({ hint: latexHint, completeSingle: false }),
      "Ctrl-/": "toggleComment",
      "Cmd-/": "toggleComment",
      Tab: (ed) => {
        if (ed.somethingSelected()) ed.indentSelection("add");
        else ed.replaceSelection("  ", "end");
      },
    },
  });
  cm.on("cursorActivity", () => {
    const c = cm.getCursor();
    $("#cursorInfo").textContent = `行 ${c.line + 1}, 列 ${c.ch + 1}`;
  });
  cm.on("change", () => {
    const buf = state.buffers.get(state.activePath);
    if (!buf) return;
    const dirty = buf.doc.getValue() !== buf.savedText;
    if (dirty !== buf.dirty) {
      buf.dirty = dirty;
      renderTabs();
      updateSaveState();
    }
    clearTimeout(outlineTimer);
    outlineTimer = setTimeout(renderOutline, 250);
  });
  cm.on("inputRead", (ed, change) => {
    if (change.origin !== "+input") return;
    const cur = ed.getCursor();
    const before = ed.getLine(cur.line).slice(0, cur.ch);
    if (/\\(?:cite[a-z*]*|(?:eq|page|auto|c|C)?ref)\{$/.test(before)) {
      ed.showHint({ hint: latexHint, completeSingle: false });
    }
  });
  applyEditorSettings();
  return cm;
}

function applyEditorSettings() {
  document.documentElement.style.setProperty("--cm-size", `${state.settings.fontSize || 13}px`);
  if (cm) {
    cm.setOption("lineWrapping", !!state.settings.wrap);
    cm.refresh();
  }
  $("#autoCompileChk").checked = !!state.settings.autoCompile;
}

function updateSaveState(msg, stateKey) {
  const elS = $("#saveState");
  if (msg != null) {
    elS.textContent = msg;
    elS.dataset.state = stateKey || "";
    return;
  }
  const buf = state.buffers.get(state.activePath);
  if (!buf) { elS.textContent = ""; elS.dataset.state = ""; return; }
  if (buf.dirty) { elS.textContent = "未保存"; elS.dataset.state = "dirty"; }
  else { elS.textContent = "已保存"; elS.dataset.state = "ok"; }
}

// ---------- Outline ----------
function renderOutline() {
  const box = $("#outlineList");
  const buf = state.buffers.get(state.activePath);
  if (!buf) {
    $("#outlineCount").textContent = "";
    box.replaceChildren(el("p", "ol-muted", "打开 .tex / .md 文件后显示章节大纲"));
    return;
  }
  const text = buf.doc.getValue();
  const lines = text.split("\n");
  const items = [];
  const isMd = extOf(buf.name) === ".md" || extOf(buf.name) === ".markdown";

  for (let i = 0; i < lines.length; i++) {
    const raw = lines[i];
    const trimmed = raw.trim();
    if (!trimmed) continue;
    if (isMd) {
      const m = trimmed.match(/^(#{1,3})\s+(.+)$/);
      if (m) items.push({ label: m[2], line: i + 1, lv: m[1].length });
      continue;
    }
    if (trimmed.startsWith("%")) continue;
    const sec = trimmed.match(/\\(section|subsection|subsubsection|paragraph)\*?\{([^}]+)\}/);
    if (sec) {
      const lv = sec[1] === "section" ? 1 : (sec[1] === "subsection" ? 2 : 3);
      items.push({ label: sec[2], line: i + 1, lv });
      continue;
    }
    const inc = trimmed.match(/\\(input|include)\{([^}]+)\}/);
    if (inc) {
      items.push({ label: `↪ ${inc[2]}`, line: i + 1, lv: "in", includeTarget: inc[2] });
    }
  }
  $("#outlineCount").textContent = items.length ? String(items.length) : "";
  if (!items.length) {
    box.replaceChildren(el("p", "ol-muted", "无章节标题"));
    return;
  }
  box.replaceChildren(...items.map((it) => {
    const b = el("button", `ol-outline-item lv-${it.lv}`);
    b.type = "button";
    b.title = `${it.label} (第 ${it.line} 行)`;
    b.append(el("span", null, it.label), el("span", "ol-ln", String(it.line)));
    b.onclick = () => {
      if (it.includeTarget) {
        const base = state.projectDir;
        const cand = it.includeTarget.endsWith(".tex") ? it.includeTarget : it.includeTarget + ".tex";
        const hit = state.entries.find((e) => !e.is_dir && (e.rel === cand || e.rel === it.includeTarget));
        if (hit) { openFile(hit.path); return; }
        // Fallback: jump to the \input line itself
      }
      jumpToLine(buf.path, it.line);
    };
    return b;
  }));
}

// ---------- Tabs & Conflict Banner ----------
function renderTabs() {
  const bar = $("#tabBar");
  bar.replaceChildren(...state.tabs.map((p) => {
    const buf = state.buffers.get(p);
    const name = p.split("/").pop();
    const tab = el("div", "ol-tab" + (p === state.activePath ? " active" : ""));
    tab.setAttribute("role", "tab");
    tab.setAttribute("aria-selected", String(p === state.activePath));
    tab.title = relPath(p);
    tab.append(el("span", null, name));
    if (buf?.dirty) tab.append(el("span", "dirty", "●"));
    const x = el("button", "tab-x", "×");
    x.type = "button";
    x.title = "关闭标签";
    x.onclick = (e) => { e.stopPropagation(); closeTab(p); };
    tab.append(x);
    tab.onclick = () => openFile(p);
    return tab;
  }));
}

function updateConflictBanner() {
  const buf = state.buffers.get(state.activePath);
  const banner = $("#conflictBanner");
  if (!buf?.conflict) { banner.hidden = true; return; }
  banner.hidden = false;
  $("#conflictText").textContent = `「${buf.name}」在磁盘上已被外部修改（例如终端中的 Agent），请选择保留哪一版：`;
}

function closeTab(path) {
  const buf = state.buffers.get(path);
  if (buf?.dirty && !confirm(`「${buf.name}」有未保存的修改，确定关闭？`)) return;
  state.tabs = state.tabs.filter((p) => p !== path);
  state.buffers.delete(path);
  if (state.activePath === path) {
    const next = state.tabs.at(-1) || null;
    if (next) openFile(next);
    else showEmptyEditor();
  } else {
    renderTabs();
  }
}

function showEmptyEditor() {
  state.activePath = null;
  $("#editorEmpty").hidden = false;
  $("#editorHost").hidden = true;
  $("#assetView").hidden = true;
  $("#conflictBanner").hidden = true;
  renderTabs();
  renderOutline();
  updateSaveState();
  highlightTreeSelection();
}

// ---------- Open / Save / External Sync ----------
async function openFile(path, { line } = {}) {
  const ext = extOf(path);
  const name = path.split("/").pop();
  if (!state.tabs.includes(path)) state.tabs.push(path);
  state.activePath = path;
  if (state.assetBlobUrl) { URL.revokeObjectURL(state.assetBlobUrl); state.assetBlobUrl = null; }

  // Images & binary assets
  if (IMAGE_EXTS.has(ext) || BINARY_EXTS.has(ext)) {
    $("#editorEmpty").hidden = true;
    $("#editorHost").hidden = true;
    $("#assetView").hidden = false;
    $("#conflictBanner").hidden = true;
    $("#assetName").textContent = name;
    const entry = state.entries.find((e) => e.path === path);
    $("#assetMeta").textContent = entry ? `${relPath(path)} · ${fmtBytes(entry.size)}` : relPath(path);
    const body = $("#assetBody");
    body.replaceChildren(el("p", "ol-muted", "加载中…"));
    const texBtn = $("#assetCopyTexBtn");
    texBtn.hidden = !IMAGE_EXTS.has(ext) && ext !== ".pdf";
    texBtn.onclick = () => copyText(`\\includegraphics[width=\\linewidth]{${relPath(path)}}`, "已复制 \\includegraphics 代码");
    $("#assetOpenTabBtn").onclick = () => window.open(fileApiUrl(path, true), "_blank", "noopener");
    if (IMAGE_EXTS.has(ext)) {
      try {
        const res = await fetch(fileApiUrl(path, true), { cache: "no-store" });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        state.assetBlobUrl = url;
        const img = document.createElement("img");
        img.alt = name;
        img.src = url;
        body.replaceChildren(img);
      } catch (e) {
        body.replaceChildren(el("p", "ol-muted", `无法加载图片：${e.message}`));
      }
    } else if (ext === ".pdf") {
      body.replaceChildren(el("p", "ol-muted", "这是 PDF 文件，已加载到右侧预览区，也可点右上角在新标签页打开。"));
      loadPdfDocument(path);
    } else {
      body.replaceChildren(el("p", "ol-muted", "此二进制文件不支持代码编辑，请点击右上角在新标签页打开或下载。"));
    }
    renderTabs();
    renderOutline();
    updateSaveState();
    highlightTreeSelection();
    return;
  }

  // Text / LaTeX file -> CodeMirror buffer
  let buf = state.buffers.get(path);
  if (!buf) {
    updateSaveState("读取中…");
    try {
      const [res, stRes] = await Promise.all([
        fetch(fileApiUrl(path, true), { cache: "no-store" }),
        runTool({ action: "stat", paths: [path] }, { label: "stat" }),
      ]);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const text = await res.text();
      const st = stRes.data.stats?.[path];
      const doc = CodeMirror.Doc(text, modeForFile(name));
      buf = { path, rel: relPath(path), name, doc, savedText: text, mtime: st?.mtime ?? null, dirty: false, conflict: false };
      state.buffers.set(path, buf);
    } catch (e) {
      toast("打开文件失败：" + e.message);
      updateSaveState("打开失败", "error");
      return;
    }
  }

  const editor = ensureEditor();
  $("#editorEmpty").hidden = true;
  $("#assetView").hidden = true;
  $("#editorHost").hidden = false;
  editor.swapDoc(buf.doc);
  editor.refresh();
  renderTabs();
  updateConflictBanner();
  updateSaveState();
  renderOutline();
  applyDiagnosticsToEditor();
  highlightTreeSelection();

  if (line && line > 0) {
    const ln = Math.min(line - 1, Math.max(0, editor.lineCount() - 1));
    editor.setCursor({ line: ln, ch: 0 });
    editor.scrollIntoView({ line: ln, ch: 0 }, 160);
    flashEditorLine(ln);
  }
  editor.focus();
}

function flashEditorLine(lineIdx) {
  if (!cm) return;
  if (syncLineHandle) cm.removeLineClass(syncLineHandle, "background", "cm-line-sync");
  syncLineHandle = cm.addLineClass(lineIdx, "background", "cm-line-sync");
  setTimeout(() => {
    if (cm && syncLineHandle) cm.removeLineClass(syncLineHandle, "background", "cm-line-sync");
  }, 1800);
}

async function jumpToLine(filePath, line) {
  await openFile(filePath, { line });
}

async function writeBuffer(buf, { force = false } = {}) {
  if (buf.saving) return await buf.saving;
  buf.saving = (async () => {
    const content = buf.doc.getValue();
    const bytes = new TextEncoder().encode(content);
    const req = {
      action: "write",
      path: buf.path,
      expected_mtime: force ? null : buf.mtime,
      force,
    };
    if (bytes.length >= 30 * 1024) {
      req.from_upload = await uploadToStaging(new Blob([bytes], { type: "text/plain" }), buf.name);
    } else {
      req.content = content;
    }
    const { data } = await runTool(req, { label: "save" });
    if (!data.ok) {
      if (data.code === "conflict") {
        buf.conflict = true;
        updateConflictBanner();
        toast("保存被拦截：文件已在外部更新");
        return false;
      }
      throw new Error(data.error || "保存失败");
    }
    buf.savedText = content;
    buf.mtime = data.mtime;
    buf.dirty = false;
    buf.conflict = false;
    updateConflictBanner();
    renderTabs();
    updateSaveState("已保存", "ok");
    return true;
  })();
  try {
    return await buf.saving;
  } finally {
    buf.saving = null;
  }
}

async function saveActive({ autoCompile = false, force = false } = {}) {
  const buf = state.buffers.get(state.activePath);
  if (!buf) {
    if (autoCompile) compileProject();
    return true;
  }
  if (!buf.dirty && !force) {
    if (autoCompile) compileProject();
    return true;
  }
  updateSaveState("保存中…");
  try {
    const ok = await writeBuffer(buf, { force });
    if (ok) {
      toast(`已保存 ${buf.name}`);
      if (autoCompile) compileProject();
    }
    return ok;
  } catch (e) {
    updateSaveState("保存失败", "error");
    toast("保存失败：" + e.message);
    return false;
  }
}

async function saveAllAndCompile() {
  for (const buf of state.buffers.values()) {
    if (!buf.dirty) continue;
    try {
      const ok = await writeBuffer(buf);
      if (!ok) return;
    } catch (e) {
      toast(`保存 ${buf.name} 失败：${e.message}`);
      return;
    }
  }
  await compileProject();
}

async function reloadBufferFromDisk(buf) {
  const [res, stRes] = await Promise.all([
    fetch(fileApiUrl(buf.path, true), { cache: "no-store" }),
    runTool({ action: "stat", paths: [buf.path] }, { label: "stat" }),
  ]);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const text = await res.text();
  const st = stRes.data.stats?.[buf.path];
  const cur = cm && state.activePath === buf.path ? cm.getCursor() : null;
  const scroll = cm && state.activePath === buf.path ? cm.getScrollInfo() : null;
  buf.doc.setValue(text);
  buf.savedText = text;
  buf.mtime = st?.mtime ?? buf.mtime;
  buf.dirty = false;
  buf.conflict = false;
  if (cur && cm && state.activePath === buf.path) {
    cm.setCursor({ line: Math.min(cur.line, cm.lineCount() - 1), ch: cur.ch });
    if (scroll) cm.scrollTo(scroll.left, scroll.top);
  }
  updateConflictBanner();
  renderTabs();
  updateSaveState("已同步", "ok");
  renderOutline();
}

let pollBusy = false;
async function checkExternalChanges() {
  if (pollBusy || document.hidden || state.compiling) return;
  const buf = state.buffers.get(state.activePath);
  if (!buf || buf.mtime == null) return;
  pollBusy = true;
  try {
    const { data } = await runTool({ action: "stat", paths: [buf.path] }, { label: "watch" });
    const st = data.stats?.[buf.path];
    if (!st?.exists || st.mtime == null) return;
    if (Math.abs(st.mtime - buf.mtime) > 0.05) {
      if (!buf.dirty) {
        await reloadBufferFromDisk(buf);
        toast(`已同步外部更新：${buf.name}`);
      } else {
        buf.conflict = true;
        updateConflictBanner();
      }
    }
  } catch (_) {
    // ignore transient poll failures
  } finally {
    pollBusy = false;
  }
}

$("#conflictReloadBtn").onclick = async () => {
  const buf = state.buffers.get(state.activePath);
  if (!buf) return;
  try {
    await reloadBufferFromDisk(buf);
    toast("已加载磁盘最新版本");
  } catch (e) {
    toast("重新加载失败：" + e.message);
  }
};
$("#conflictOverwriteBtn").onclick = () => saveActive({ force: true, autoCompile: state.settings.autoCompile });

// ---------- File Tree ----------
function tagForEntry(e) {
  if (e.is_dir) return ["DIR", "t-dir"];
  const ext = e.ext || "";
  if (ext === ".tex" || ext === ".ltx") return ["TEX", "t-tex"];
  if (ext === ".bib") return ["BIB", "t-bib"];
  if (ext === ".pdf") return ["PDF", "t-pdf"];
  if (IMAGE_EXTS.has(ext)) return ["IMG", "t-img"];
  return [ext ? ext.slice(1, 4) : "TXT", ""];
}

function renderFileTree() {
  const box = $("#fileTree");
  const q = $("#treeFilter").value.trim().toLowerCase();
  const frag = document.createDocumentFragment();

  if (q) {
    const hits = state.entries.filter((e) => !e.is_dir && e.rel.toLowerCase().includes(q));
    if (!hits.length) { box.replaceChildren(el("p", "ol-muted", "无匹配文件")); return; }
    for (const e of hits) frag.append(makeTreeRow(e, 0, true));
    box.replaceChildren(frag);
    return;
  }

  const byParent = new Map();
  for (const e of state.entries) {
    const p = e.parent_rel || "";
    if (!byParent.has(p)) byParent.set(p, []);
    byParent.get(p).push(e);
  }
  const walk = (parentRel, depth) => {
    const list = byParent.get(parentRel) || [];
    for (const e of list) {
      frag.append(makeTreeRow(e, depth, false));
      if (e.is_dir && state.expandedDirs.has(e.rel)) {
        walk(e.rel, depth + 1);
      }
    }
  };
  walk("", 0);
  if (!frag.childNodes.length) box.replaceChildren(el("p", "ol-muted", "空目录"));
  else box.replaceChildren(frag);
}

function makeTreeRow(entry, depth, showRel) {
  const row = el("div", "ol-node" + (entry.path === state.activePath ? " active" : ""));
  row.dataset.path = entry.path;
  row.style.paddingLeft = `${6 + depth * 14}px`;
  row.tabIndex = 0;
  row.title = entry.path;

  if (entry.is_dir) {
    const open = state.expandedDirs.has(entry.rel);
    row.append(el("span", "ol-node-caret", open ? "▾" : "▸"));
  } else {
    row.append(el("span", "ol-node-caret", ""));
  }
  const [tagText, tagCls] = tagForEntry(entry);
  row.append(el("span", "ol-tag " + tagCls, tagText));
  row.append(el("span", "ol-node-name", showRel ? entry.rel : entry.name));
  if (!entry.is_dir && entry.path === state.mainTex) {
    const star = el("span", "ol-main-star", "★");
    star.title = "当前编译主文件";
    row.append(star);
  }

  const acts = el("span", "ol-node-acts");
  const ren = el("button", null, "✎");
  ren.type = "button";
  ren.title = "重命名";
  ren.onclick = (ev) => { ev.stopPropagation(); renameEntry(entry); };
  const del = el("button", "del", "×");
  del.type = "button";
  del.title = "删除";
  del.onclick = (ev) => { ev.stopPropagation(); deleteEntry(entry); };
  acts.append(ren, del);
  row.append(acts);

  const activate = () => {
    if (entry.is_dir) {
      if (state.expandedDirs.has(entry.rel)) state.expandedDirs.delete(entry.rel);
      else state.expandedDirs.add(entry.rel);
      renderFileTree();
    } else {
      openFile(entry.path);
    }
  };
  row.onclick = activate;
  row.onkeydown = (ev) => { if (ev.key === "Enter") activate(); };
  return row;
}

function highlightTreeSelection() {
  for (const node of $("#fileTree").querySelectorAll(".ol-node")) {
    node.classList.toggle("active", node.dataset.path === state.activePath);
  }
}

async function createNewFile() {
  if (!state.projectDir) return;
  const rel = prompt("新建文件路径（相对项目根目录，如 sections/method.tex）：", "");
  if (!rel || !rel.trim()) return;
  try {
    const { data } = await runTool({
      action: "write",
      cwd: state.projectDir,
      path: rel.trim(),
      content: "",
      create_only: true,
    }, { label: "mkfile" });
    if (!data.ok) throw new Error(data.error || "创建失败");
    await refreshProjectTree({ keepOpen: true });
    openFile(data.path);
    toast(`已新建 ${rel.trim()}`);
  } catch (e) {
    toast("新建失败：" + e.message);
  }
}

async function createNewDir() {
  if (!state.projectDir) return;
  const rel = prompt("新建目录名（相对项目根目录，如 figs）：", "");
  if (!rel || !rel.trim()) return;
  try {
    const { data } = await runTool({ action: "mkdir", cwd: state.projectDir, path: rel.trim() }, { label: "mkdir" });
    if (!data.ok) throw new Error(data.error || "创建失败");
    state.expandedDirs.add(rel.trim().replace(/^\/+|\/+$/g, ""));
    await refreshProjectTree({ keepOpen: true });
    toast(`已新建目录 ${rel.trim()}`);
  } catch (e) {
    toast("新建目录失败：" + e.message);
  }
}

async function renameEntry(entry) {
  const next = prompt("重命名为（相对项目目录）：", entry.rel);
  if (!next || !next.trim() || next.trim() === entry.rel) return;
  try {
    const { data } = await runTool({
      action: "rename",
      cwd: state.projectDir,
      src: entry.path,
      dst: next.trim(),
    }, { label: "rename" });
    if (!data.ok) throw new Error(data.error || "重命名失败");
    if (state.buffers.has(entry.path)) {
      const buf = state.buffers.get(entry.path);
      state.buffers.delete(entry.path);
      buf.path = data.dst;
      buf.rel = relPath(data.dst);
      buf.name = data.dst.split("/").pop();
      state.buffers.set(data.dst, buf);
      state.tabs = state.tabs.map((p) => (p === entry.path ? data.dst : p));
      if (state.activePath === entry.path) state.activePath = data.dst;
    }
    if (state.mainTex === entry.path) state.mainTex = data.dst;
    await refreshProjectTree({ keepOpen: true });
    renderTabs();
    toast("已重命名");
  } catch (e) {
    toast("重命名失败：" + e.message);
  }
}

async function deleteEntry(entry) {
  const kind = entry.is_dir ? "目录及其全部内容" : "文件";
  if (!confirm(`确认从磁盘删除${kind}「${entry.rel}」？此操作不可撤销。`)) return;
  try {
    const { data } = await runTool({
      action: "delete",
      project_dir: state.projectDir,
      path: entry.path,
      recursive: entry.is_dir,
    }, { label: "delete" });
    if (!data.ok) throw new Error(data.error || "删除失败");
    if (state.tabs.includes(entry.path)) {
      state.tabs = state.tabs.filter((p) => p !== entry.path);
      state.buffers.delete(entry.path);
      if (state.activePath === entry.path) {
        if (state.tabs.length) openFile(state.tabs.at(-1));
        else showEmptyEditor();
      }
    }
    await refreshProjectTree({ keepOpen: true });
    renderTabs();
    toast(`已删除 ${entry.rel}`);
  } catch (e) {
    toast("删除失败：" + e.message);
  }
}

async function uploadAssetsToProject(files) {
  if (!state.projectDir || !files?.length) return;
  const targetSub = state.entries.some((e) => e.is_dir && e.rel === "figs") ? "figs" : "";
  const dirLabel = targetSub ? `${targetSub}/` : "项目根目录";
  toast(`正在上传 ${files.length} 个文件到 ${dirLabel}…`);
  let count = 0;
  for (const f of files) {
    try {
      const staging = await uploadToStaging(f, f.name);
      const destRel = targetSub ? `${targetSub}/${f.name}` : f.name;
      const { data } = await runTool({
        action: "write",
        cwd: state.projectDir,
        path: destRel,
        from_upload: staging,
        force: true,
      }, { label: "upload" });
      if (!data.ok) throw new Error(data.error || "写入失败");
      count++;
    } catch (e) {
      toast(`上传 ${f.name} 失败：${e.message}`);
    }
  }
  if (count) {
    if (targetSub) state.expandedDirs.add(targetSub);
    await refreshProjectTree({ keepOpen: true });
    toast(`已上传 ${count} 个文件到 ${dirLabel}`);
  }
}

// ---------- Compilation & Diagnostics ----------
function applyDiagnosticsToEditor() {
  if (!cm) return;
  cm.clearGutter("cm-diag-gutter");
  for (let i = 0; i < cm.lineCount(); i++) {
    cm.removeLineClass(i, "background", "cm-line-error");
    cm.removeLineClass(i, "background", "cm-line-warning");
  }
  const active = state.activePath;
  if (!active) return;
  const seenLine = new Set();
  for (const d of state.diagnostics) {
    if (d.file !== active || !d.line) continue;
    const ln = d.line - 1;
    if (ln < 0 || ln >= cm.lineCount() || seenLine.has(ln)) continue;
    seenLine.add(ln);
    const dot = el("span", `cm-diag-dot ${d.severity}`);
    dot.title = d.message;
    cm.setGutterMarker(ln, "cm-diag-gutter", dot);
    cm.addLineClass(ln, "background", d.severity === "error" ? "cm-line-error" : "cm-line-warning");
  }
}

function renderDiagnostics() {
  const errs = state.diagnostics.filter((d) => d.severity === "error").length;
  const warns = state.diagnostics.filter((d) => d.severity === "warning").length;
  $("#errBadge").hidden = !errs;
  $("#errBadge").textContent = String(errs);
  $("#warnBadge").hidden = !warns;
  $("#warnBadge").textContent = String(warns);
  $("#diagCount").textContent = state.diagnostics.length ? `(${state.diagnostics.length})` : "";

  const box = $("#diagList");
  if (!state.diagnostics.length) {
    box.replaceChildren(el("p", "ol-muted", "无编译错误或警告。"));
  } else {
    box.replaceChildren(...state.diagnostics.map((d) => {
      const card = el("button", `ol-diag-card ${d.severity}`);
      card.type = "button";
      const loc = `${d.rel || d.file.split("/").pop()}${d.line ? ":" + d.line : ""}`;
      card.append(el("span", "ol-diag-loc", loc), el("span", "ol-diag-msg", d.message));
      card.onclick = () => jumpToLine(d.file, d.line || 1);
      return card;
    }));
  }
  applyDiagnosticsToEditor();
}

function openLogsDrawer(tab) {
  $("#logsDrawer").hidden = false;
  if (tab) switchLogsTab(tab);
  if (cm) cm.refresh();
}
function switchLogsTab(tab) {
  for (const b of document.querySelectorAll(".ol-log-tab")) b.classList.toggle("active", b.dataset.tab === tab);
  $("#diagList").hidden = tab !== "diag";
  $("#rawLog").hidden = tab !== "raw";
}

async function compileProject() {
  if (state.compiling) return;
  const source = state.mainTex || state.activePath;
  if (!source) { toast("请先选择要编译的主文件"); return; }

  state.compiling = true;
  state.compileAbort = new AbortController();
  const startedAt = performance.now();
  state.lastLog = "";
  $("#rawLog").textContent = `正在编译 ${relPath(source)}…\n`;
  $("#compileBtn").disabled = true;
  $("#cancelCompileBtn").hidden = false;

  const tick = () => {
    const sec = ((performance.now() - startedAt) / 1000).toFixed(1);
    $("#compileBtn").textContent = `编译中 ${sec}s…`;
  };
  tick();
  state.compileTimer = setInterval(tick, 200);

  try {
    const { data, log } = await runTool({
      action: "compile",
      source,
      cwd: state.projectDir,
      engine: state.settings.engine || "auto",
      outdir: state.settings.outdir || "",
      offline: !!state.settings.offline,
      keep_logs: !!state.settings.keepLogs,
      synctex: true,
    }, {
      signal: state.compileAbort.signal,
      label: "compile",
      onLog(chunk) {
        state.lastLog += chunk;
        const raw = $("#rawLog");
        raw.textContent = state.lastLog;
        raw.scrollTop = raw.scrollHeight;
      },
    });
    if (!state.lastLog && log) {
      state.lastLog = log;
      $("#rawLog").textContent = log;
    }
    state.diagnostics = data.diagnostics || [];
    renderDiagnostics();

    if (!data.ok) {
      $("#compileSummary").textContent = `编译失败 (${data.elapsed ?? ""}s) · ${data.error || ""}`;
      openLogsDrawer(state.diagnostics.length ? "diag" : "raw");
      toast(`编译失败：${data.error || "请查看日志"}`);
      return;
    }

    const pagesText = data.pages ? `${data.pages} 页 · ` : "";
    $("#compileSummary").textContent = `编译成功 · ${data.engine} · ${pagesText}${fmtBytes(data.size)} · ${data.elapsed}s`;
    state.pdfPath = data.pdf_path;
    state.synctexPath = data.synctex_path || null;
    await Promise.all([
      loadPdfDocument(data.pdf_path, { preserveScroll: true }),
      loadSyncTeX(data.synctex_path),
    ]);
    toast(`编译完成（${data.elapsed}s）`);
  } catch (e) {
    if (e.name === "AbortError") {
      $("#compileSummary").textContent = "已取消编译";
      toast("已取消编译");
    } else {
      $("#compileSummary").textContent = `编译出错：${e.message}`;
      openLogsDrawer("raw");
      toast("编译出错：" + e.message);
    }
  } finally {
    clearInterval(state.compileTimer);
    state.compileTimer = null;
    state.compiling = false;
    state.compileAbort = null;
    $("#compileBtn").disabled = false;
    $("#compileBtn").textContent = "重新编译";
    $("#cancelCompileBtn").hidden = true;
  }
}

async function loadSyncTeX(synctexPath) {
  const pill = $("#synctexPill");
  if (!synctexPath) {
    state.synctex = null;
    pill.dataset.ready = "false";
    pill.textContent = "SyncTeX";
    return;
  }
  try {
    const res = await fetch(fileApiUrl(synctexPath, true), { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const text = await decompressMaybeGzip(await res.arrayBuffer());
    state.synctex = parseSyncTeX(text, state.projectDir);
    pill.dataset.ready = "true";
    pill.textContent = "SyncTeX ✓";
  } catch (_) {
    state.synctex = null;
    pill.dataset.ready = "false";
    pill.textContent = "SyncTeX";
  }
}

// ---------- PDF.js Continuous Multi-Page Viewer ----------
function computeEffectiveScale(baseWidthPt) {
  if (state.pdfScaleMode === "fit") {
    const avail = Math.max(240, $("#pdfScroll").clientWidth - 32);
    return Math.min(2.6, Math.max(0.45, avail / baseWidthPt));
  }
  return state.pdfScaleMode;
}

function updateZoomLabel() {
  $("#zoomVal").textContent = state.pdfScaleMode === "fit"
    ? `${Math.round(state.pdfScale * 100)}%`
    : `${Math.round(state.pdfScaleMode * 100)}%`;
}

async function renderPdfPage(pageNum) {
  const doc = state.pdfDoc;
  const wrap = state.pdfPageEls[pageNum - 1];
  if (!doc || !wrap) return;
  const targetScale = String(state.pdfScale);
  if (wrap.dataset.rendered === "1" && wrap.dataset.renderedScale === targetScale) return;
  const activeTask = state.pdfRenderTasks.get(pageNum);
  if (activeTask && activeTask.scale === targetScale && activeTask.doc === doc) return;
  if (activeTask) {
    try { activeTask.task.cancel(); } catch (_) {}
    state.pdfRenderTasks.delete(pageNum);
  }

  const token = (state.pdfRenderTokens.get(pageNum) || 0) + 1;
  state.pdfRenderTokens.set(pageNum, token);

  const page = await doc.getPage(pageNum);
  if (state.pdfRenderTokens.get(pageNum) !== token || state.pdfDoc !== doc) return;

  const vp = page.getViewport({ scale: state.pdfScale });
  const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
  wrap.style.width = `${Math.round(vp.width)}px`;
  wrap.style.height = `${Math.round(vp.height)}px`;
  wrap.dataset.scale = targetScale;

  // Render onto a fresh offscreen canvas, then swap it in so concurrent cancels never corrupt or flash black
  const canvas = document.createElement("canvas");
  canvas.width = Math.round(vp.width * dpr);
  canvas.height = Math.round(vp.height * dpr);
  const ctx = canvas.getContext("2d", { alpha: false });
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const renderTask = page.render({ canvasContext: ctx, viewport: vp });
  state.pdfRenderTasks.set(pageNum, { task: renderTask, scale: targetScale, doc });
  try {
    await renderTask.promise;
    if (state.pdfRenderTokens.get(pageNum) !== token || state.pdfDoc !== doc) return;
    const oldCanvas = wrap.querySelector("canvas");
    if (oldCanvas) oldCanvas.replaceWith(canvas);
    else wrap.prepend(canvas);
    wrap.dataset.rendered = "1";
    wrap.dataset.renderedScale = targetScale;
  } catch (e) {
    if (e?.name !== "RenderingCancelledException") throw e;
  } finally {
    if (state.pdfRenderTasks.get(pageNum)?.task === renderTask) {
      state.pdfRenderTasks.delete(pageNum);
    }
  }
}

async function layoutPdfPages({ preserveScroll = false } = {}) {
  const doc = state.pdfDoc;
  if (!doc) return;
  const scrollEl = $("#pdfScroll");
  const prevRatio = preserveScroll && scrollEl.scrollHeight > scrollEl.clientHeight
    ? scrollEl.scrollTop / (scrollEl.scrollHeight - scrollEl.clientHeight)
    : null;

  const page1 = await doc.getPage(1);
  const vp1 = page1.getViewport({ scale: 1.0 });
  state.pdfScale = computeEffectiveScale(vp1.width);
  updateZoomLabel();

  state.pdfObserver?.disconnect();
  for (const t of state.pdfRenderTasks.values()) {
    try { t.task.cancel(); } catch (_) {}
  }
  state.pdfRenderTasks.clear();
  state.pdfRenderTokens.clear();
  const container = $("#pdfPages");
  container.replaceChildren();
  state.pdfPageEls = [];

  const wPx = Math.round(vp1.width * state.pdfScale);
  const hPx = Math.round(vp1.height * state.pdfScale);

  for (let i = 1; i <= doc.numPages; i++) {
    const wrap = el("div", "pdf-page");
    wrap.dataset.page = String(i);
    wrap.style.width = `${wPx}px`;
    wrap.style.height = `${hPx}px`;
    wrap.append(el("span", "pdf-page-num", `${i} / ${doc.numPages}`));
    wrap.addEventListener("dblclick", (ev) => onPdfDoubleClick(i, wrap, ev));
    container.append(wrap);
    state.pdfPageEls.push(wrap);
  }

  state.pdfObserver = new IntersectionObserver((entries) => {
    for (const ent of entries) {
      if (ent.isIntersecting && ent.target.dataset.rendered !== "1") {
        renderPdfPage(Number(ent.target.dataset.page));
      }
    }
  }, { root: scrollEl, rootMargin: "400px 0px" });

  for (const wrap of state.pdfPageEls) state.pdfObserver.observe(wrap);

  if (prevRatio != null) {
    requestAnimationFrame(() => {
      scrollEl.scrollTop = prevRatio * Math.max(0, scrollEl.scrollHeight - scrollEl.clientHeight);
    });
  }
  // Eagerly render current visible page before resolving so recompile feels flicker-free
  await renderPdfPage(Math.min(state.pdfCurrentPage, doc.numPages));
}

async function loadPdfDocument(pdfPath, { preserveScroll = false } = {}) {
  try {
    const res = await fetch(fileApiUrl(pdfPath, true), { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = new Uint8Array(await res.arrayBuffer());
    const task = pdfjsLib.getDocument({
      data,
      cMapUrl: new URL("vendor/pdfjs/cmaps/", BASE).href,
      cMapPacked: true,
      standardFontDataUrl: new URL("vendor/pdfjs/standard_fonts/", BASE).href,
    });
    const newDoc = await task.promise;
    const oldDoc = state.pdfDoc;
    state.pdfDoc = newDoc;
    state.pdfPath = pdfPath;
    state.pdfPageCount = newDoc.numPages;
    state.pdfCurrentPage = Math.min(state.pdfCurrentPage || 1, newDoc.numPages);
    $("#pdfEmpty").hidden = true;
    $("#pdfPageTotal").textContent = String(newDoc.numPages);
    $("#pdfPageInput").max = String(newDoc.numPages);
    $("#pdfPageInput").value = String(state.pdfCurrentPage);
    $("#pdfPrevBtn").disabled = newDoc.numPages <= 1;
    $("#pdfNextBtn").disabled = newDoc.numPages <= 1;
    $("#downloadPdfBtn").disabled = false;
    $("#openPdfTabBtn").disabled = false;
    await layoutPdfPages({ preserveScroll });
    oldDoc?.destroy?.();
  } catch (e) {
    toast("加载 PDF 失败：" + e.message);
  }
}

function scrollToPdfPage(pageNum, yPt = null) {
  const idx = Math.max(0, Math.min(state.pdfPageEls.length - 1, pageNum - 1));
  const wrap = state.pdfPageEls[idx];
  if (!wrap) return;
  const scrollEl = $("#pdfScroll");
  const top = wrap.offsetTop + (yPt != null ? Math.max(0, yPt * state.pdfScale - 140) : -12);
  scrollEl.scrollTo({ top: Math.max(0, top), behavior: "smooth" });
  renderPdfPage(idx + 1);
  state.pdfCurrentPage = idx + 1;
  $("#pdfPageInput").value = String(state.pdfCurrentPage);
}

function doForwardSync() {
  if (!state.synctex) { toast("请先编译一次 LaTeX 以生成 SyncTeX 数据"); return; }
  if (!cm || !state.activePath) { toast("请先打开一个 .tex 文件"); return; }
  const line = cm.getCursor().line + 1;
  const hit = state.synctex.forward(state.activePath, line);
  if (!hit) { toast("当前行未匹配到 PDF 位置（可能位于导言区或注释）"); return; }
  scrollToPdfPage(hit.page, hit.y);
  const wrap = state.pdfPageEls[hit.page - 1];
  if (!wrap) return;
  for (const old of wrap.querySelectorAll(".synctex-hl")) old.remove();
  const hl = el("div", "synctex-hl");
  hl.style.left = `${hit.x * state.pdfScale}px`;
  hl.style.top = `${hit.y * state.pdfScale}px`;
  hl.style.width = `${hit.w * state.pdfScale}px`;
  hl.style.height = `${hit.h * state.pdfScale}px`;
  wrap.append(hl);
  setTimeout(() => hl.remove(), 2300);
}

function onPdfDoubleClick(pageNum, wrap, ev) {
  if (!state.synctex) { toast("暂无 SyncTeX 数据，请先重新编译"); return; }
  const rect = wrap.getBoundingClientRect();
  const scale = Number(wrap.dataset.scale) || state.pdfScale || 1;
  const xPt = (ev.clientX - rect.left) / scale;
  const yPt = (ev.clientY - rect.top) / scale;
  const hit = state.synctex.inverse(pageNum, xPt, yPt);
  if (!hit) { toast("未找到对应的源码位置"); return; }
  jumpToLine(hit.file, hit.line);
  toast(`已定位到 ${relPath(hit.file)}:${hit.line}`);
}

let scrollPageTimer = null;
$("#pdfScroll").addEventListener("scroll", () => {
  clearTimeout(scrollPageTimer);
  scrollPageTimer = setTimeout(() => {
    if (!state.pdfPageEls.length) return;
    const mid = $("#pdfScroll").scrollTop + $("#pdfScroll").clientHeight * 0.35;
    let cur = 1;
    for (let i = 0; i < state.pdfPageEls.length; i++) {
      if (state.pdfPageEls[i].offsetTop <= mid) cur = i + 1;
      else break;
    }
    state.pdfCurrentPage = cur;
    if (document.activeElement !== $("#pdfPageInput")) $("#pdfPageInput").value = String(cur);
  }, 80);
});

// ---------- Project Loading & Switcher ----------
async function refreshProjectTree({ keepOpen = false } = {}) {
  const { data } = await runTool({ action: "tree", dir: state.projectDir }, { label: "tree" });
  if (!data.ok) throw new Error(data.error || "无法读取项目");
  state.projectDir = data.dir;
  state.projectName = data.name;
  state.entries = data.entries || [];
  state.mainCandidates = data.main_candidates || [];
  state.compilers = data.compilers || [];
  state.bibKeys = data.bib_keys || [];
  state.labels = data.labels || [];

  $("#projectName").textContent = state.projectName;
  document.title = `${state.projectName} · Overleaf Local`;

  // Populate main file selector
  const mainSel = $("#mainSelect");
  const allTex = state.entries.filter((e) => !e.is_dir && [".tex", ".ltx", ".md", ".html"].includes(e.ext));
  const opts = state.mainCandidates.length
    ? state.mainCandidates.map((c) => ({ path: c.path, label: c.rel, pdf: c.existing_pdf }))
    : allTex.slice(0, 20).map((e) => ({ path: e.path, label: e.rel, pdf: null }));
  mainSel.replaceChildren(...opts.map((o) => Object.assign(document.createElement("option"), { value: o.path, textContent: o.label })));

  const rememberedMain = loadPref("webcli.overleaf.mainByDir", {})[state.projectDir];
  if (!keepOpen || !state.mainTex || !opts.some((o) => o.path === state.mainTex)) {
    state.mainTex = (rememberedMain && opts.some((o) => o.path === rememberedMain) ? rememberedMain : opts[0]?.path) || "";
  }
  if (state.mainTex) mainSel.value = state.mainTex;

  renderFileTree();
  populateSettingsCompilers();
  return opts;
}

async function openProject(dir, { initialFile } = {}) {
  // Warn if dirty tabs in previous project
  if (state.projectDir && dir !== state.projectDir) {
    const dirty = [...state.buffers.values()].filter((b) => b.dirty);
    if (dirty.length && !confirm(`当前项目有 ${dirty.length} 个未保存文件，切换项目将丢弃未保存修改，确认继续？`)) return;
    state.tabs = [];
    state.buffers.clear();
    state.activePath = null;
    state.expandedDirs.clear();
    state.diagnostics = [];
    state.pdfDoc?.destroy?.();
    state.pdfDoc = null;
    state.pdfPath = null;
    state.synctex = null;
    $("#pdfPages").replaceChildren();
    $("#pdfEmpty").hidden = false;
    $("#downloadPdfBtn").disabled = true;
    $("#openPdfTabBtn").disabled = true;
    $("#synctexPill").dataset.ready = "false";
    $("#synctexPill").textContent = "SyncTeX";
    renderDiagnostics();
  }

  state.projectDir = dir;
  localStorage.setItem("webcli.overleaf.dir", dir);
  const url = new URL(location.href);
  url.searchParams.set("dir", dir);
  history.replaceState(null, "", url);

  $("#projectName").textContent = dir.split("/").pop() || dir;
  try {
    const opts = await refreshProjectTree({ keepOpen: false });
    const firstFile = initialFile || state.mainTex || state.entries.find((e) => !e.is_dir)?.path;
    if (firstFile) await openFile(firstFile);
    else showEmptyEditor();

    // Load existing PDF & SyncTeX right away if already compiled on disk!
    const mainInfo = opts.find((o) => o.path === state.mainTex);
    const pdfCand = mainInfo?.pdf || (state.mainTex ? state.mainTex.replace(/\.[^.]+$/, ".pdf") : null);
    if (pdfCand && state.entries.some((e) => e.path === pdfCand)) {
      const syncCand = pdfCand.replace(/\.pdf$/i, ".synctex.gz");
      const hasSync = state.entries.some((e) => e.path === syncCand);
      await Promise.all([
        loadPdfDocument(pdfCand),
        hasSync ? loadSyncTeX(syncCand) : Promise.resolve(),
      ]);
    }
  } catch (e) {
    toast("打开项目失败：" + e.message);
  }
}

async function openProjectSwitcher() {
  const dlg = $("#projectDlg");
  $("#projectPathInput").value = state.projectDir || state.meta.root || "";
  $("#projectList").textContent = "正在扫描工作区中的 LaTeX 项目…";
  dlg.showModal();
  try {
    const { data } = await runTool({ action: "projects" }, { label: "projects" });
    const projs = data.projects || [];
    if (!projs.length) {
      $("#projectList").replaceChildren(el("p", "ol-muted", "未自动扫描到 LaTeX 项目，可在上方直接输入目录路径打开。"));
      return;
    }
    $("#projectList").replaceChildren(...projs.map((p) => {
      const b = el("button", "ol-proj-item" + (p.dir === state.projectDir ? " current" : ""));
      b.type = "button";
      const left = el("div");
      left.append(el("strong", null, p.name), el("span", "ol-proj-path", shortPath(p.dir)));
      const right = el("div", "ol-proj-meta", `${p.main_rel} · ${p.tex_count} tex · ${ago(p.mtime)}`);
      b.append(left, right);
      b.onclick = () => { dlg.close(); openProject(p.dir); };
      return b;
    }));
  } catch (e) {
    $("#projectList").textContent = `扫描失败：${e.message}`;
  }
}

// ---------- Settings ----------
function populateSettingsCompilers() {
  const sel = $("#setEngine");
  const opts = [Object.assign(document.createElement("option"), { value: "auto", textContent: "自动（优先 Tectonic）" })];
  for (const c of state.compilers) {
    if (c.id === "chrome") continue;
    const o = document.createElement("option");
    o.value = c.id;
    o.textContent = c.available ? c.label : `${c.label}（未安装）`;
    o.disabled = !c.available;
    opts.push(o);
  }
  sel.replaceChildren(...opts);
  sel.value = [...sel.options].some((o) => o.value === state.settings.engine && !o.disabled) ? state.settings.engine : "auto";
}

function openSettings() {
  populateSettingsCompilers();
  $("#setOutDir").value = state.settings.outdir || "";
  $("#setOffline").checked = !!state.settings.offline;
  $("#setKeepLogs").checked = !!state.settings.keepLogs;
  $("#setWrap").checked = !!state.settings.wrap;
  $("#setFontSize").value = String(state.settings.fontSize || 13);
  $("#settingsDlg").showModal();
}

// ---------- Resizable Split Panes ----------
function setupResizer(handle, onMove) {
  handle.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    handle.classList.add("dragging");
    handle.setPointerCapture(e.pointerId);
    const move = (ev) => onMove(ev);
    const up = () => {
      handle.classList.remove("dragging");
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", up);
      if (cm) cm.refresh();
      if (state.pdfDoc && state.pdfScaleMode === "fit") layoutPdfPages({ preserveScroll: true });
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up);
  });
}

setupResizer($("#resizerLeft"), (ev) => {
  const w = Math.max(165, Math.min(430, ev.clientX));
  $("#olWorkspace").style.setProperty("--side-w", `${w}px`);
  savePref("webcli.overleaf.sideW", w);
});
setupResizer($("#resizerRight"), (ev) => {
  const total = $("#olWorkspace").clientWidth;
  const pct = Math.max(24, Math.min(70, ((total - ev.clientX) / total) * 100));
  $("#olWorkspace").style.setProperty("--pdf-w", `${pct.toFixed(1)}%`);
  savePref("webcli.overleaf.pdfW", pct);
});
{
  const sw = loadPref("webcli.overleaf.sideW", null);
  const pw = loadPref("webcli.overleaf.pdfW", null);
  if (sw) $("#olWorkspace").style.setProperty("--side-w", `${sw}px`);
  if (pw) $("#olWorkspace").style.setProperty("--pdf-w", `${pw}%`);
}

// ---------- Snippet Toolbar ----------
const SNIPPETS = {
  bold: (sel) => `\\textbf{${sel || "text"}}`,
  italic: (sel) => `\\textit{${sel || "text"}}`,
  cite: (sel) => `\\cite{${sel || ""}}`,
  ref: (sel) => `\\ref{${sel || ""}}`,
  eq: (sel) => `\\begin{equation}\n  ${sel || ""}\n\\end{equation}`,
  fig: () => `\\begin{figure}[t]\n  \\centering\n  \\includegraphics[width=\\linewidth]{figs/}\n  \\caption{}\n  \\label{fig:}\n\\end{figure}`,
};
document.querySelectorAll("[data-snippet]").forEach((btn) => {
  btn.onclick = () => {
    if (!cm || !state.buffers.has(state.activePath)) return;
    const sel = cm.getSelection();
    const out = SNIPPETS[btn.dataset.snippet](sel);
    cm.replaceSelection(out, "end");
    if (btn.dataset.snippet === "cite" || btn.dataset.snippet === "ref") {
      const c = cm.getCursor();
      cm.setCursor({ line: c.line, ch: c.ch - 1 });
      cm.showHint({ hint: latexHint, completeSingle: false });
    }
    cm.focus();
  };
});

// ---------- Event Wiring ----------
$("#toggleSideBtn").onclick = () => {
  $("#olWorkspace").classList.toggle("side-hidden");
  setTimeout(() => {
    if (cm) cm.refresh();
    if (state.pdfDoc && state.pdfScaleMode === "fit") layoutPdfPages({ preserveScroll: true });
  }, 30);
};
$("#projectBtn").onclick = openProjectSwitcher;
$("#projectDlgClose").onclick = () => $("#projectDlg").close();
$("#projectDlg").addEventListener("click", (e) => { if (e.target === $("#projectDlg")) $("#projectDlg").close(); });
$("#projectPathForm").onsubmit = (e) => {
  e.preventDefault();
  const dir = $("#projectPathInput").value.trim().replace(/\/+$/, "");
  if (!dir) return;
  $("#projectDlg").close();
  openProject(dir);
};
let projCompTimer;
$("#projectPathInput").addEventListener("input", () => {
  clearTimeout(projCompTimer);
  projCompTimer = setTimeout(async () => {
    try {
      const { dirs } = await api("api/complete?q=" + encodeURIComponent($("#projectPathInput").value));
      $("#projectDirList").replaceChildren(...dirs.map((d) => Object.assign(document.createElement("option"), { value: d + "/" })));
    } catch (_) {}
  }, 150);
});

$("#mainSelect").onchange = (e) => {
  state.mainTex = e.target.value;
  const map = loadPref("webcli.overleaf.mainByDir", {});
  map[state.projectDir] = state.mainTex;
  savePref("webcli.overleaf.mainByDir", map);
  renderFileTree();
  toast(`编译主文件已切换为 ${relPath(state.mainTex)}`);
};

$("#autoCompileChk").onchange = (e) => {
  state.settings.autoCompile = e.target.checked;
  savePref("webcli.overleaf.settings", state.settings);
};
$("#compileBtn").onclick = () => saveAllAndCompile();
$("#cancelCompileBtn").onclick = () => state.compileAbort?.abort();
$("#syncForwardBtn").onclick = doForwardSync;
$("#saveBtn").onclick = () => saveActive({ autoCompile: state.settings.autoCompile });
$("#findBtn").onclick = () => { if (cm) { cm.focus(); cm.execCommand("find"); } };

$("#logsBtn").onclick = () => {
  const d = $("#logsDrawer");
  d.hidden = !d.hidden;
  if (cm) cm.refresh();
};
$("#closeLogsBtn").onclick = () => { $("#logsDrawer").hidden = true; if (cm) cm.refresh(); };
document.querySelectorAll(".ol-log-tab").forEach((b) => { b.onclick = () => switchLogsTab(b.dataset.tab); });
$("#copyLogBtn").onclick = () => copyText(state.lastLog || $("#rawLog").textContent, "已复制编译日志");

$("#settingsBtn").onclick = openSettings;
$("#settingsDlgClose").onclick = () => $("#settingsDlg").close();
$("#settingsDlg").addEventListener("click", (e) => { if (e.target === $("#settingsDlg")) $("#settingsDlg").close(); });
$("#settingsForm").onsubmit = (e) => {
  e.preventDefault();
  state.settings.engine = $("#setEngine").value;
  state.settings.outdir = $("#setOutDir").value.trim();
  state.settings.offline = $("#setOffline").checked;
  state.settings.keepLogs = $("#setKeepLogs").checked;
  state.settings.wrap = $("#setWrap").checked;
  state.settings.fontSize = Math.max(11, Math.min(22, Number($("#setFontSize").value) || 13));
  savePref("webcli.overleaf.settings", state.settings);
  applyEditorSettings();
  $("#settingsDlg").close();
  toast("设置已保存");
};

$("#newFileBtn").onclick = createNewFile;
$("#newDirBtn").onclick = createNewDir;
$("#refreshTreeBtn").onclick = () => refreshProjectTree({ keepOpen: true }).then(() => toast("文件树已刷新"));
$("#treeFilter").addEventListener("input", renderFileTree);
$("#uploadBtn").onclick = () => $("#uploadInput").click();
$("#uploadInput").onchange = (e) => { uploadAssetsToProject(e.target.files); e.target.value = ""; };
{
  const tree = $("#fileTree");
  tree.addEventListener("dragover", (e) => { if (e.dataTransfer?.types?.includes("Files")) { e.preventDefault(); tree.classList.add("drop"); } });
  tree.addEventListener("dragleave", () => tree.classList.remove("drop"));
  tree.addEventListener("drop", (e) => {
    tree.classList.remove("drop");
    if (e.dataTransfer?.files?.length) { e.preventDefault(); uploadAssetsToProject(e.dataTransfer.files); }
  });
}

// PDF controls
$("#pdfPrevBtn").onclick = () => scrollToPdfPage(Math.max(1, state.pdfCurrentPage - 1));
$("#pdfNextBtn").onclick = () => scrollToPdfPage(Math.min(state.pdfPageCount, state.pdfCurrentPage + 1));
$("#pdfPageInput").onchange = () => {
  const n = Math.max(1, Math.min(state.pdfPageCount || 1, Number($("#pdfPageInput").value) || 1));
  scrollToPdfPage(n);
};
$("#zoomInBtn").onclick = () => {
  const base = state.pdfScaleMode === "fit" ? state.pdfScale : state.pdfScaleMode;
  state.pdfScaleMode = Math.min(3.0, Math.round((base + 0.15) * 100) / 100);
  layoutPdfPages({ preserveScroll: true });
};
$("#zoomOutBtn").onclick = () => {
  const base = state.pdfScaleMode === "fit" ? state.pdfScale : state.pdfScaleMode;
  state.pdfScaleMode = Math.max(0.45, Math.round((base - 0.15) * 100) / 100);
  layoutPdfPages({ preserveScroll: true });
};
$("#zoomFitBtn").onclick = () => {
  state.pdfScaleMode = "fit";
  layoutPdfPages({ preserveScroll: true });
};
$("#downloadPdfBtn").onclick = async () => {
  if (!state.pdfPath) return;
  try {
    const res = await fetch(fileApiUrl(state.pdfPath, true), { cache: "no-store" });
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = state.pdfPath.split("/").pop() || "paper.pdf";
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  } catch (e) {
    toast("下载失败：" + e.message);
  }
};
$("#openPdfTabBtn").onclick = () => { if (state.pdfPath) window.open(fileApiUrl(state.pdfPath, true), "_blank", "noopener"); };

// Global shortcuts
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
    e.preventDefault();
    saveActive({ autoCompile: state.settings.autoCompile });
  } else if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && !$("#projectDlg").open && !$("#settingsDlg").open) {
    e.preventDefault();
    saveAllAndCompile();
  } else if (e.altKey && !e.ctrlKey && !e.metaKey && e.code === "KeyB") {
    e.preventDefault();
    $("#toggleSideBtn").click();
  }
});

window.addEventListener("focus", checkExternalChanges);
setInterval(checkExternalChanges, 6000);
let resizePdfTimer;
window.addEventListener("resize", () => {
  clearTimeout(resizePdfTimer);
  resizePdfTimer = setTimeout(() => {
    if (state.pdfDoc && state.pdfScaleMode === "fit") layoutPdfPages({ preserveScroll: true });
  }, 150);
});
window.addEventListener("beforeunload", (e) => {
  if ([...state.buffers.values()].some((b) => b.dirty)) {
    e.preventDefault();
    e.returnValue = "";
  }
});

window.webcliOverleaf = state; // handy for devtools & E2E tests

// ---------- Boot ----------
(async () => {
  try {
    state.meta = await api("api/meta");
  } catch (e) {
    toast("连不上后端：" + e.message);
  }
  applyEditorSettings();

  const params = new URLSearchParams(location.search);
  const reqDir = params.get("dir");
  const reqFile = params.get("file");
  const savedDir = localStorage.getItem("webcli.overleaf.dir");

  if (reqDir) {
    await openProject(reqDir, { initialFile: reqFile || undefined });
    return;
  }
  if (savedDir) {
    try {
      await openProject(savedDir);
      return;
    } catch (_) {
      // fall through to auto-discover
    }
  }
  try {
    const { data } = await runTool({ action: "projects" }, { label: "projects" });
    if (data.projects?.length) {
      await openProject(data.projects[0].dir);
      return;
    }
  } catch (_) {}
  openProjectSwitcher();
})();
