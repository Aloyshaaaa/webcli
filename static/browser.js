import { createBrowserController } from "./browser-client.js?v=1";

const $ = (s) => document.querySelector(s);
const BASE = new URL(".", location.href);
const WS_BASE = BASE.href.replace(/^http/, "ws");
const activeToolIds = new Set();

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

let toastTimer;
function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("on");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("on"), 2200);
}

let meta = { root: "", recent: [] };
const ctl = createBrowserController({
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
  getMeta: () => meta,
  activeToolIds,
  toast,
  onStatusChange: (_key, text) => {
    document.title = text ? `浏览器 (${text}) · webcli` : "浏览器 · webcli";
  },
});

window.webcliBrowser = ctl;
window.addEventListener("pagehide", () => ctl.destroy());

(async () => {
  try {
    const res = await fetch(new URL("api/meta", BASE), { cache: "no-store" });
    if (res.ok) meta = await res.json();
  } catch (_) {
    // keep minimal meta
  }
  const initialUrl = new URLSearchParams(location.search).get("url");
  if (initialUrl) {
    $("#browserUrlInput").value = initialUrl;
    await ctl.refreshStatus({ autoConnect: false });
    await ctl.openUrl(initialUrl);
    return;
  }
  await ctl.open({ autoConnect: true });
})();
