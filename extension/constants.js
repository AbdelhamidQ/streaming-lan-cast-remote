// Shared constants and helper transport for Streaming LAN Cast.
// Loaded after server-config.js in popup.html, options.html, and background.js (via importScripts).
const LOCAL_CONTROL = "http://127.0.0.1:9988";                                 // default loopback control server
const TOKEN_HEADER = "X-LanCast-Token";                                        // auth header (must match the helper)
const DETECT_PERM = { permissions: ["webRequest"], origins: ["<all_urls>"] };  // optional source-detection grant
const SITE_URL = "https://fabriziosantidev.github.io/streaming-lan-cast/";     // download / install help page
const TS_HOST_RE = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net$/;

function resolveServerConfig(raw) {
  if (raw == null) {
    return { url: LOCAL_CONTROL, host: "127.0.0.1:9988", isServer: false, valid: true, error: "" };
  }
  if (typeof raw !== "string") {
    return { url: "", host: "", isServer: true, valid: false, error: "Invalid server URL in server-config.js." };
  }
  const s = raw.trim();
  if (!s) {
    return { url: LOCAL_CONTROL, host: "127.0.0.1:9988", isServer: false, valid: true, error: "" };
  }
  let u;
  try { u = new URL(s); }
  catch {
    return { url: "", host: "", isServer: true, valid: false, error: "Invalid server URL in server-config.js." };
  }
  if (u.username || u.password || u.search || u.hash || (u.pathname && u.pathname !== "/")) {
    return { url: "", host: "", isServer: true, valid: false, error: "Server URL must be an origin only (no credentials, path, query, or fragment)." };
  }
  if (u.protocol === "http:" && u.hostname === "127.0.0.1" && u.port === "9988") {
    return { url: LOCAL_CONTROL, host: "127.0.0.1:9988", isServer: false, valid: true, error: "" };
  }
  const host = u.hostname.toLowerCase();
  const portOk = !u.port || (Number(u.port) >= 1 && Number(u.port) <= 65535);
  if (u.protocol === "https:" && host.length <= 253 && TS_HOST_RE.test(host) && portOk) {
    return { url: u.origin, host: u.host, isServer: true, valid: true, error: "" };
  }
  return { url: "", host: "", isServer: true, valid: false, error: "Remote server URL must use https://*.ts.net." };
}

const SERVER_CONFIG = resolveServerConfig(globalThis.LAN_CAST_SERVER);
const CONTROL = SERVER_CONFIG.url;
const IS_SERVER_MODE = SERVER_CONFIG.isServer;

// Centralized fetch to the configured helper/server.
// Enforces the validated origin and blocks HTTP redirects so X-LanCast-Token is never forwarded.
async function helperFetch(path, opts) {
  if (!SERVER_CONFIG.valid || !CONTROL) {
    const e = new Error(SERVER_CONFIG.error || "Invalid server configuration");
    e.configInvalid = true;
    throw e;
  }
  if (typeof path !== "string" || !path.startsWith("/") || path.startsWith("//")) {
    throw new Error("Invalid helper request path");
  }
  const target = new URL(path, CONTROL);
  if (target.origin !== CONTROL) {
    throw new Error("Helper request origin mismatch");
  }
  const o = opts || {};
  const headers = Object.assign({}, o.headers || {});
  if (o.token) headers[TOKEN_HEADER] = o.token;
  if (o.body != null && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/x-www-form-urlencoded";
  }
  const init = {
    method: o.method || "GET",
    cache: "no-store",
    credentials: "omit",
    redirect: "error",
    headers,
  };
  if (o.body != null) init.body = o.body;
  let timer;
  if (o.timeoutMs) {
    const ac = new AbortController();
    init.signal = ac.signal;
    timer = setTimeout(() => ac.abort(), o.timeoutMs);
  }
  let r;
  try { r = await fetch(target.href, init); }
  catch (err) {
    if (err && (/redirect/i.test(String(err.message || "")) || /redirect/i.test(String((err.cause && err.cause.message) || err.cause || "")))) {
      err.redirectBlocked = true;
    }
    throw err;
  }
  finally { clearTimeout(timer); }
  if (r.redirected || r.type === "opaqueredirect" || (r.status >= 300 && r.status < 400)) {
    const e = new Error("Redirect blocked for helper request");
    e.redirectBlocked = true;
    throw e;
  }
  return r;
}

// ---- i18n: fill textContent from [data-i18n] and the title attribute from [data-i18n-title] ----
function localize() {
  for (const el of document.querySelectorAll("[data-i18n]")) {
    const m = browser.i18n.getMessage(el.dataset.i18n);
    if (m) el.textContent = m;
  }
  for (const el of document.querySelectorAll("[data-i18n-title]")) {
    const m = browser.i18n.getMessage(el.dataset.i18nTitle);
    if (m) el.title = m;
  }
}
