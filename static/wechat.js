import { createBrowserController } from "./browser-client.js?v=2";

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
  getMeta: () => meta,
  activeToolIds,
  toast,
  onStatusChange: (_key, text) => {
    document.title = text ? `微信 (${text}) · webcli` : "微信 · webcli";
  },
});

window.webcliWechat = ctl;
window.addEventListener("pagehide", () => ctl.destroy());

(async () => {
  try {
    const res = await fetch(new URL("api/meta", BASE), { cache: "no-store" });
    if (res.ok) meta = await res.json();
  } catch (_) {
    // keep minimal meta
  }
  await ctl.open({ autoConnect: true });
})();
