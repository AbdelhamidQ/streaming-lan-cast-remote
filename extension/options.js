// Streaming LAN Cast options: store the per-install token and verify it against the helper/server.
// SERVER_CONFIG / CONTROL / IS_SERVER_MODE / helperFetch come from server-config.js + constants.js.
const $ = (id) => document.getElementById(id);

function applyModeUI() {
  if (!IS_SERVER_MODE) return;
  $("optionsHelp").textContent =
    "Paste the cast server's token. You'll find it on the server in ~/.streaming-lan-cast/token (or printed by the server installer).";
  $("tokenLabel").textContent = "Server token";
  const info = $("serverInfo");
  info.hidden = false;
  if (SERVER_CONFIG.valid) {
    info.textContent = "Server: " + CONTROL;
  } else {
    info.textContent = "Invalid server configuration: " + SERVER_CONFIG.error;
    info.style.color = "#dc2626";
  }
}

async function load() {
  $("token").value = (await browser.storage.local.get("token")).token || "";
}

async function save() {
  const tok = $("token").value.trim();
  const s = $("saved");
  if (!SERVER_CONFIG.valid) {
    s.textContent = SERVER_CONFIG.error || "Invalid server configuration";
    s.style.color = "#dc2626";
    s.classList.add("on");
    setTimeout(() => s.classList.remove("on"), 3500);
    return;
  }
  let ok = false, rejected = false, redirectBlocked = false;
  try {
    const r = await helperFetch("/ping", { token: tok });
    ok = r.ok;
    rejected = (r.status === 401 || r.status === 403);
  } catch (e) {
    ok = false;
    redirectBlocked = !!(e && e.redirectBlocked);
  }
  // Don't clobber a working stored token with one the server explicitly REJECTED or when a redirect
  // was blocked. A network error (offline) still saves so first-time setup works before startup.
  // SECURITY: keep this in storage.local (per-device, origin-isolated). NEVER storage.sync,
  // which would upload the per-install secret to the browser vendor's servers and off-device.
  if (!rejected && !redirectBlocked) await browser.storage.local.set({ token: tok });
  s.textContent = ok ? (browser.i18n.getMessage("saved") || "Saved ✓")
                : rejected ? (browser.i18n.getMessage("savedRejected") || "Token rejected, not saved")
                : redirectBlocked ? "Redirect blocked, not saved"
                : IS_SERVER_MODE ? "Saved (server not reachable)"
                : (browser.i18n.getMessage("savedNoConn") || "Saved (helper not reachable)");
  s.style.color = ok ? "#16a34a" : "#dc2626";
  s.classList.add("on");
  setTimeout(() => s.classList.remove("on"), 2600);
}

// fill the token field from the clipboard (the token is long and opaque, so a one-click paste helps)
async function pasteToken() {
  try {
    const t = (await navigator.clipboard.readText()).trim();
    if (t) $("token").value = t;
  } catch (e) {
    // clipboard read blocked (older browser / missing permission) -> the user can still Ctrl+V
  }
  $("token").focus();
}

// match the OS color scheme for native form controls
document.documentElement.style.colorScheme =
  matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";

localize();
applyModeUI();
load();
$("save").addEventListener("click", save);
$("paste").addEventListener("click", pasteToken);
$("token").addEventListener("keydown", (e) => { if (e.key === "Enter") save(); });
