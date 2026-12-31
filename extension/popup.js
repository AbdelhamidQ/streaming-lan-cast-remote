// Streaming LAN Cast popup: communicates with the configured helper/server (local loopback or Tailscale HTTPS).
// SERVER_CONFIG / CONTROL / IS_SERVER_MODE / TOKEN_HEADER / DETECT_PERM / helperFetch come from
// server-config.js + constants.js (loaded first in popup.html).
// Pages the helper resolves itself. Everything else goes through the sniffer, which is the general
// path, so this list routes rather than restricts. Matched on the host: a page that carries another
// address in its query string is not that host and must not be routed as if it were.
const SUPPORTED = ["kick.com", "twitch.tv", "youtube.com", "youtu.be"];
function isSupported(u) {
  let h;
  try { h = new URL(u).hostname.toLowerCase(); } catch { return false; }
  return SUPPORTED.some(s => h === s || h.endsWith("." + s));
}
const $ = (id) => document.getElementById(id);

let selectedId = null;
let pickerActive = false;
let scanTimer = null;
let statusTimer = null;
let activeUrl = "";
let themeMode = "auto";
let suppressUntil = 0;   // ignore casting:false during a quality re-cast (brief proxy gap)
let pagePos = 0;         // where the page's own player sits, offered as a starting point
let pageDur = 0;         // its runtime, as the page's own player reports it
let pageLive = false;    // the page says it is showing a broadcast that is still running
let pageLiveKnown = false; // ...and has said so, or the opposite, at least once
let pageBehind = 0;      // how far behind its edge that broadcast is being watched
let castBehind = 0;      // the distance the next cast should open at, for a replayable live source
let castSeekable = false;  // the running cast carries its own timeline, so it can be asked for a moment
let pageWindow = 0;        // how much of its broadcast the page itself offers to move through
let castReplay = false;    // ...and that timeline is one we built, so moving means anchoring it again
let castBehindNow = 0;     // how far behind its edge the page is, for a replay that follows it
let posTick = 0;         // throttles re-reading that position while the popup stays open
let castFrom = -1;       // a point inside the recording to open the cast at, -1 = the live edge
// quality menu state per trigger: current value ("best" or "itag:NNN") + the /qualities format matrix
const qCtx = { quality: { value: "best", matrix: [], qualities: [] }, castQuality: { value: "best", matrix: [], qualities: [], url: "" } };
let authToken = "";           // per-install secret shared with the helper (set in options)
const deviceMap = new Map();

const RECAST_SUPPRESS_MS = 11000;   // ignore casting:false this long after a re-cast (helper relaunch grace)
const RECAST_REENABLE_MS = 4000;    // re-enable the dropdown after this (proxy is up by then)

const ICON = {
  auto: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor" stroke="none"/></svg>',
  light: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>',
  dark: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>'
};

// ---- i18n ----
function t(key, subs) { return browser.i18n.getMessage(key, subs) || key; }
// For a string that reaches a screen: a missing catalogue entry falls back to readable text, never the key name.
function tOr(key, fallback) { return browser.i18n.getMessage(key) || fallback; }

// ---- inline notice (replaces native alert(): it renders clipped in this 300px popup) ----
let noticeTimer = 0;
function notify(msg, kind) {       // kind: "" = info, "err" = error
  const el = $("notice");
  el.textContent = msg;
  el.classList.toggle("err", kind === "err");
  el.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { el.hidden = true; }, 7000);
}
// map a /cast failure to a clear message: a known reason -> localized string,
// otherwise the generic "couldn't cast" plus the helper's detail.
const FAIL_KEY = { drm: "errDrm", unplayable: "errStreamUnavailable" };
function castFailMsg(r) {
  const k = r && FAIL_KEY[r.reason];
  if (k) { const m = t(k); if (m && m !== k) return m; }
  return t("errCantCast") + (r && r.error ? "\n" + r.error : "");
}

// ---- theme (auto by default; sun/moon control cycles auto -> light -> dark) ----
function resolveTheme() {
  return themeMode !== "auto" ? themeMode
    : (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
}
function applyTheme() {
  const eff = resolveTheme();
  document.documentElement.setAttribute("data-theme", eff);
  document.documentElement.style.colorScheme = eff;
  const b = $("themeBtn");
  const icon = new DOMParser().parseFromString(ICON[themeMode], "image/svg+xml");
  b.replaceChildren(document.importNode(icon.documentElement, true));
  b.title = t(themeMode === "auto" ? "themeAuto" : themeMode === "light" ? "themeLight" : "themeDark");
}
async function initTheme() {
  themeMode = (await browser.storage.local.get("theme")).theme || "auto";
  applyTheme();
  matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => { if (themeMode === "auto") applyTheme(); });
  $("themeBtn").addEventListener("click", () => {
    themeMode = themeMode === "auto" ? "light" : themeMode === "light" ? "dark" : "auto";
    browser.storage.local.set({ theme: themeMode });
    applyTheme();
  });
}

function noHelperMsg() { return IS_SERVER_MODE ? "Couldn't reach the cast server." : t("errNoHelper"); }
function needTokenMsg() { return IS_SERVER_MODE ? "Paste the cast server's token in the options." : t("needTokenHint"); }

function applyModeUI() {
  if (!IS_SERVER_MODE) return;
  $("lidHelp")?.remove();
  $("getHelper").hidden = true;
  $("needTokenHint").textContent = needTokenMsg();
  $("tvTabSyncBtn").title = "Jump TV to browser player time";
  if (SERVER_CONFIG.valid) {
    $("title").title = "Cast server: " + SERVER_CONFIG.host;
    $("noHelperTitle").textContent = "Cast server not reachable.";
    $("noHelperHint").textContent = "Check that Tailscale is connected and " + SERVER_CONFIG.host + " is running, then retry.";
  } else {
    $("noHelperTitle").textContent = "Invalid server configuration.";
    $("noHelperHint").textContent = SERVER_CONFIG.error;
  }
}

async function call(path, opts) {
  const r = await helperFetch(path, Object.assign({}, opts, { token: authToken }));
  if (r.status === 401 || r.status === 403) {
    const e = new Error("unauthorized"); e.unauthorized = true; throw e;
  }
  return r.json();
}
function whatOf(s) { return (s.title || "").trim() || (s.url || ""); }
// The recording of what this tab is playing, if it has one. The sniffer resolves it in the background
// while the page runs; when it has not got there yet, ask the helper directly rather than offering
// nothing. A page only fetches its recording once the viewer rewinds, so a lookup that comes up empty
// is worth repeating while the picker is open.
let recUrl = "";            // the recording once known; kept for the life of the popup
let recLive = false;        // ...and whether the broadcast it records is still running
let recTried = 0;           // when the last fruitless lookup ran, so retries stay cheap but keep coming
async function tabRecording(tabId) {
  if (recUrl) return recUrl;
  if (Date.now() - recTried < 4000) return "";
  recTried = Date.now();
  const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId }).catch(() => null);
  if (det && det.rec) return (recUrl = det.rec);
  const srcs = ((det && det.sources) || []).filter(s => s.type === "hls");
  // The helper can name a Kick page's recording on its own, so that page is asked about even
  // before anything crossed the wire.
  let page = "";
  try { page = ((await activeTab()).url || ""); } catch {}
  const kick = /(^|\.)kick\.com$/.test((() => { try { return new URL(page).hostname; } catch { return ""; } })());
  if (!srcs.length && !kick) return "";
  const hs = {};
  if (srcs.length) for (const k of ["Referer", "Origin", "User-Agent"]) { const v = pickHeader(srcs[0].headers, k); if (v) hs[k] = v; }
  const body = "urls=" + encodeURIComponent(JSON.stringify(srcs.map(s => s.url).slice(0, 6)))
             + "&h=" + encodeURIComponent(JSON.stringify(hs))
             + (kick ? "&page=" + encodeURIComponent(page) : "");
  try {
    const r = await call("/recording", { method: "POST", body });
    recLive = !!(r && r.live);
    return (recUrl = (r && r.rec) || "");
  } catch { return ""; }
}
// A point in a recording, spelled out: 45s, 12m 34s, 1h 13m 13s. Empty units are dropped from the
// front, so a short position stays short.
function hms(sec) {
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), x = sec % 60;
  return h ? h + "h " + m + "m " + x + "s" : m ? m + "m " + x + "s" : x + "s";
}
function view(name) {
  $("booting").hidden = true;            // a real view is up; the first-paint stand-in is done
  $("noHelper").hidden = name !== "noHelper";
  $("needToken").hidden = name !== "needToken";
  $("pickerView").hidden = name !== "picker";
  $("castingView").hidden = name !== "casting";
  const ready = name === "picker" || name === "casting";
  $("subtitlePanel").hidden = !ready;
  $("settingsBtn").hidden = !ready;
  if (!ready) {
    setPhonePanelOpen(false);
    setSettingsOpen(false);
  }
}
function setLive(on) { $("title").classList.toggle("live", on); }
function setSpin(on) { $("spin").classList.toggle("on", on); }
function setQSpin(on) { $("castQSpin").classList.toggle("on", on); }
function setPickQSpin(on) { const e = $("qSpin"); if (e) e.classList.toggle("on", on); }   // picker-view quality trigger
function castEnabled() { $("castBtn").disabled = submitting || !selectedId; }
async function activeTab() {
  const [tb] = await browser.tabs.query({ active: true, currentWindow: true });
  return tb || {};
}

async function init() {
  if (!SERVER_CONFIG.valid) { stopAll(); setLive(false); return view("noHelper"); }
  let ping, status = {};
  try {
    const pingP = call("/ping", { timeoutMs: IS_SERVER_MODE ? 5000 : 2500 });
    const statusP = call("/status", { timeoutMs: IS_SERVER_MODE ? 5000 : 2500 }).catch(() => ({}));
    [ping, status] = await Promise.all([pingP, statusP]);
  }
  catch (e) {
    stopAll(); setLive(false);
    if (e && e.redirectBlocked) notify("Server redirect blocked to protect token.", "err");
    return view(e && e.unauthorized ? "needToken" : "noHelper");
  }
  checkHelperVersion(ping);
  bufferedDash = status.seekable === "dash";
  reflectCast(status);
  updatePhoneAndLastCast(status);
  loadPhoneInfo().catch(() => {});
  if (status.casting) {
    showCasting(status.name || status.device || "", whatOf(status), status.url, status.quality);
    refreshPosition();                 // the point on offer, before the first status tick
  } else await showPicker();
  startStatusPoll();
}

function checkHelperVersion(ping) {
  $("helperOld").hidden = true;
  const compatible = new Set(["0.5.17.6", browser.runtime.getManifest().version]);
  if (!compatible.has(ping.version)) {
    notify(IS_SERVER_MODE
      ? "Remote and server versions differ. Update the cast server to the matching version."
      : "Remote and helper versions differ. Install the matching Remote helper.", "err");
  }
  setupRecovery().catch(() => notify("Recovery controls unavailable", "err"));
}
function stopAll() { stopScan(); stopStatusPoll(); }

function startStatusPoll() {
  stopStatusPoll();
  statusTimer = setInterval(async () => {
    let s;
    try { s = await call("/status",{timeoutMs: IS_SERVER_MODE ? 3500 : 1400}); }
    catch {
      if (!$("castingView").hidden) stage(1,
        IS_SERVER_MODE ? "Server unavailable" : "Helper unavailable",
        IS_SERVER_MODE ? "Waiting for the cast server to respond…" : "Waiting for the local helper to respond…");
      return;
    }
    reflectCast(s);
    updatePhoneAndLastCast(s);
    const inCasting = !$("castingView").hidden;
    if (submitting) return;
    // The casting stream's source failed (a signed url expired / a 4xx): stop it and tell the user to
    // reload the page. suppressUntil bounds it to one notice per cast; gated on inCasting so a lingering
    // flag never disturbs the picker.
    if (s.perror && inCasting && Date.now() >= suppressUntil) {
      suppressUntil = Date.now() + RECAST_SUPPRESS_MS;
      try { await call("/stop"); } catch { notify(IS_SERVER_MODE ? "Could not stop playback. Check the cast server." : "Could not stop playback. Check the helper.", "err"); return; }
      try { await browser.storage.session.remove("castQuals"); } catch {}
      stage(1,"Stream expired","Reload the movie page, press Play and try again.","error");
      return showPicker();
    }
    // Two ways a cast can be moved through. One has a recording of the broadcast to switch onto and
    // an edge to come back to. The other carries its own timeline and is simply asked for another
    // moment of itself, which is every finished video and every live stream being replayed: there is
    // no edge to return to there, so that control stays out of it.
    const dv = !!(s.casting && s.dvr);
    bufferedDash = s.seekable === "dash";
    const sk = !!(s.casting && s.seekable && !s.dvr);
    // A window built over a recording reports both: the recording it came from and the window it
    // is now, and the window is what the controls move through.
    const replay = !!(s.casting && s.seekable === "replay");
    $("rewindRow").hidden = !(dv || sk);
    // A cast that opened inside a recording because the broadcast is over has no edge to return to.
    $("backLive").hidden = (sk && s.seekable !== "replay") || !!s.nolive;
    // A replay offers the window the broadcast itself keeps, and the window travels with it, so all
    // three controls are points of one thing: its oldest moment, where the page is, and its edge.
    castReplay = replay;
    if (replay) $("backLive").hidden = false;
    if ((dv || sk) && posTick-- <= 0) {   // the page keeps playing, so refresh the point on offer
      posTick = 2;
      refreshPosition();
    }
    castSeekable = sk;
    if (s.casting && !inCasting) showCasting(s.name || s.device || "", whatOf(s), s.url, s.quality);
    else if (!s.casting && inCasting) { if (Date.now() < suppressUntil) return; showPicker(); }
    else if (s.casting && inCasting) {
      $("castingName").textContent = s.name || s.device || "";
      $("castingTitle").textContent = whatOf(s);
      // recover the quality dropdown if state arrived after the view was shown (e.g. helper restart)
      if (s.url && s.url !== qCtx.castQuality.url) populateCastQuality(s.url, s.quality);
    }
  }, 1500);
}
function stopStatusPoll() { if (statusTimer) { clearInterval(statusTimer); statusTimer = null; } }

// The point the Position control offers while a cast that can be moved is playing: where the page's
// own player sits now. On a page showing a running broadcast the point worth naming is how far back
// it is being watched, which its own player answers; its position counts from somewhere else
// entirely. Read when the casting view opens and every few seconds after, since the page keeps playing.
// What the page's player reported, in the shape the helper's log keeps: live or not, how far
// behind the edge, the window, then the frames read, where the answer came from, window, behind,
// position, runtime, whether it sits at the edge, and any error reading it.
function pageNote(pm) {
  const live = !!pm.live, behind = live && !pm.atEdge ? (pm.behind || 0) : 0;
  return `${live ? 1 : 0}/${Math.floor(behind)}/${Math.floor(live ? (pm.dvrWindow || 0) : 0)}`
    + `/f${pm.frames || 0}/${pm.liveSrc || "-"}/w${Math.floor(pm.dvrWindow || 0)}/b${Math.floor(pm.behind || 0)}/t${Math.floor(pm.t || 0)}`
    + `/d${pm.d === Infinity ? "inf" : Math.floor(pm.d || 0)}`
    + (pm.atEdge ? `/edge` : ``) + (pm.err ? `/${pm.err}` : ``);
}
// Tell the helper what the page reported, for its log; it answers the ping as it always does.
function tellPage(pm) {
  call(`/ping?pg=${encodeURIComponent(pageNote(pm))}`).catch(() => {});
}
let posBusy = false;
async function refreshPosition() {
  if (posBusy) return;
  posBusy = true;
  try {
    const tb = await activeTab();
    const pm = tb.id != null ? await readPageMedia(tb.id) : { t: 0 };
    tellPage(pm);
    pagePos = pm.t || 0;
    const shown = pm.live ? (pm.atEdge ? 0 : (pm.behind || 0)) : pagePos;
    castBehindNow = pm.live && !pm.atEdge ? (pm.behind || 0) : 0;
    const enough = pm.live ? shown > 60 : shown > 30;
    $("rewindHere").querySelector(".lbl").textContent =
      enough ? hms(shown) : tOr("rewindHere", "Position");
    $("rewindHere").hidden = !enough;      // a page at the edge has no point of its own to offer
  } catch {} finally { posBusy = false; }
}

function showCasting(name, what, url, quality) {
  stopScan();
  setLive(true);
  $("castingName").textContent = name;
  $("castingTitle").textContent = what || "";
  populateCastQuality(url || "", quality || "best");
  view("casting");
  setSubtitleView(true);
  pollTvInfo();
}

// ---- quality menu: a custom trigger + drill-down (resolution -> codec/range). A native <select>
// can't show the codec/dynamic-range variants, and a floating cascade would clip against the 300px
// popup edge, so each resolution drills down in place. Picks a value the helper casts by itag. ----
function qmk(tag, cls, txt) { const e = document.createElement(tag); if (cls) e.className = cls; if (txt != null) e.textContent = txt; return e; }
function qLabel(id) {
  const c = qCtx[id];
  if (!c.value || c.value === "best") return t("qualityBest");
  if (c.value === "wifi") return "720p · Fast Wi-Fi";
  const m = /^itag:(\w+)$/.exec(c.value);
  if (m) for (const r of c.matrix) { const s = r.fps.length === 1; for (const fp of r.fps) for (const o of fp.opts)
    if (o.itag === m[1]) return r.res + "p" + (s ? fp.fps : "") + " · " + o.codec + (o.range === "HDR" ? " HDR" : ""); }
  return c.value;
}
function qSyncTrig(id) { const b = $(id); if (!b) return; b.dataset.q = qCtx[id].value; b.querySelector(".qtl").textContent = qLabel(id); }
// is the current pick still offered by the freshly-loaded source? (else it should fall back to best)
function qValid(id) {
  const c = qCtx[id], v = c.value;
  if (!v || v === "best" || v === "wifi") return true;
  const m = /^itag:(\w+)$/.exec(v);
  if (m) { for (const r of c.matrix) for (const fp of r.fps) for (const o of fp.opts) if (o.itag === m[1]) return true; return false; }
  return (c.qualities || []).includes(v);
}
function qMenuRoot(id, menu, onPick) {
  menu.replaceChildren();
  const c = qCtx[id];
  const auto = qmk("div", "qm-item" + (c.value === "best" ? " sel" : "")); auto.appendChild(qmk("span", "qm-l", t("qualityBest")));
  auto.addEventListener("click", () => onPick("best")); menu.appendChild(auto);
  const wifi = qmk("div", "qm-item" + (c.value === "wifi" ? " sel" : ""));
  wifi.appendChild(qmk("span", "qm-l", "720p · Fast Wi-Fi"));
  wifi.appendChild(qmk("span", "qm-hint", "~1.8 Mbps"));
  wifi.addEventListener("click", () => onPick("wifi")); menu.appendChild(wifi);
  const flat = c.qualities || [];
  if (c.matrix.length || flat.length) menu.appendChild(qmk("div", "qm-sep"));
  if (c.matrix.length) {                        // YouTube: resolution -> codec/range drill-down
    for (const r of c.matrix) {
      const s = r.fps.length === 1, it = qmk("div", "qm-item");
      it.appendChild(qmk("span", "qm-l", r.res + "p" + (s ? r.fps[0].fps : "")));
      const badge = r.res >= 2160 ? "4K" : (r.res >= 1080 ? "HD" : ""); if (badge) it.appendChild(qmk("span", "qm-badge", badge));
      it.appendChild(qmk("span", "qm-chev", "›"));
      it.addEventListener("click", () => qMenuRes(id, menu, r, onPick));
      menu.appendChild(it);
    }
  } else {                                       // other sources (streamlink): a flat list of qualities
    for (const q of flat) {
      const it = qmk("div", "qm-item" + (c.value === q ? " sel" : ""));
      it.appendChild(qmk("span", "qm-l", q));
      it.addEventListener("click", () => onPick(q));
      menu.appendChild(it);
    }
  }
}
function qMenuRes(id, menu, r, onPick) {
  menu.replaceChildren();
  const s = r.fps.length === 1;
  const back = qmk("div", "qm-back"); back.appendChild(qmk("span", "qm-chev", "‹")); back.appendChild(qmk("span", null, r.res + "p" + (s ? r.fps[0].fps : "")));
  back.addEventListener("click", () => qMenuRoot(id, menu, onPick)); menu.appendChild(back);
  for (const fp of r.fps) for (const o of fp.opts) {
    const val = "itag:" + o.itag, it = qmk("div", "qm-item" + (qCtx[id].value === val ? " sel" : ""));
    it.appendChild(qmk("span", "qm-l", (s ? "" : fp.fps + "p · ") + o.codec + (o.range === "HDR" ? " · HDR" : "")));
    if (o.tbr) it.appendChild(qmk("span", "qm-hint", o.tbr + " Mbps"));
    it.addEventListener("click", () => onPick(val)); menu.appendChild(it);
  }
}
function qToggleMenu(id, onPick) {
  const menu = $(id + "Menu"), wasOpen = !menu.hidden;
  $("qualityMenu").hidden = true; $("castQualityMenu").hidden = true;
  if (wasOpen) return;
  qCtx[id]._pick = (val) => {
    menu.hidden = true;
    if (val === qCtx[id].value) return;         // no change -> don't re-cast / cut the TV
    qCtx[id].value = val; qSyncTrig(id); onPick(val);
  };
  qMenuRoot(id, menu, qCtx[id]._pick);
  menu.hidden = false;
}
// re-render an already-open menu once the format matrix loads (opened before /qualities came back)
function qRefresh(id) {
  const menu = $(id + "Menu");
  if (menu && !menu.hidden && qCtx[id]._pick) qMenuRoot(id, menu, qCtx[id]._pick);
}

// fill the casting-view quality dropdown from the renditions of the stream being cast
async function populateCastQuality(url, current) {
  qCtx.castQuality.value = current || "best";
  qCtx.castQuality.url = url || "";
  qCtx.castQuality.matrix = [];
  qCtx.castQuality.qualities = [];      // clear stale: a previous cast's list (even from another tab) must not linger
  $("castQualityMenu").hidden = true;   // and close a menu that could still be showing that old list
  qSyncTrig("castQuality");
  if (!url) return;
  setQSpin(true);
  try {
    if (isSupported(url)) {
      const res = await call("/qualities?url=" + encodeURIComponent(url));
      if ($("castingView").hidden || qCtx.castQuality.url !== url) return;   // view changed / a newer populate won
      qCtx.castQuality.matrix = res.matrix || [];
      qCtx.castQuality.qualities = res.qualities || [];
    } else {
      // A sniffed site's renditions are fixed for the whole cast, so use the list captured at cast time.
      // It's stored extension-wide (storage.session), so ANY window's cast view shows it without a
      // re-fetch and without depending on which tab is active.
      let cq = null;
      try { cq = (await browser.storage.session.get("castQuals")).castQuals; } catch {}
      // A supplied-address cast has no rendition list to offer; deriving one from whatever tab is
      // open would list renditions of a different source, and picking one re-casts that source.
      if (cq && cq.url === url && cq.manual) return;
      if (cq && cq.url === url && (cq.qualities || []).length) {
        if ($("castingView").hidden || qCtx.castQuality.url !== url) return;
        qCtx.castQuality.qualities = cq.qualities;
      } else {
        // no stored list (e.g. the helper recovered a cast across a restart) -> read the cast page's own
        // renditions, but only when this window is actually on it (else we'd list a different tab's).
        const tb = await activeTab();
        if (!tb || tb.url !== url) return;
        const [det, lr] = await Promise.all([
          browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null),
          readPageLadder(tb.id),
        ]);
        const srcs = ((det && det.sources) || []).filter(s => s.type === "hls");
        if (!srcs.length) return;
        const hs = {};
        for (const k of ["Referer", "Origin", "User-Agent"]) { const v = pickHeader(srcs[0].headers, k); if (v) hs[k] = v; }
        const body = "url=" + encodeURIComponent(srcs[0].url)
          + "&h=" + encodeURIComponent(JSON.stringify(hs))
          + "&urls=" + encodeURIComponent(JSON.stringify(srcs.map(s => s.url)))
          + "&ladder=" + encodeURIComponent(JSON.stringify(lr.ladder || {}));
        const res = await call("/qualities", { method: "POST", body });
        if ($("castingView").hidden || qCtx.castQuality.url !== url) return;
        qCtx.castQuality.qualities = res.qualities || [];
      }
    }
  } catch { return; }
  finally { setQSpin(false); }
  qSyncTrig("castQuality");
  qRefresh("castQuality");
}

// change quality while casting. For a streamlink site the helper re-resolves the picked format in place
// (/quality). For a sniffed site the stream is a fixed per-quality url, so switching means re-casting the
// picked quality's own url. Only the tab actually on the cast page can rebuild that, so guard on it.
async function changeCastQuality(val) {
  const url = qCtx.castQuality.url || "";
  setQSpin(true);
  suppressUntil = Date.now() + RECAST_SUPPRESS_MS;             // cover the helper's ~10s relaunch grace
  try {
    if (url && !isSupported(url)) {
      const tb = await activeTab();
      if (tb && tb.url === url) { qCtx.quality.value = val; await castCurrentTab(); }   // re-cast at the new quality
    } else {
      await call("/quality?value=" + encodeURIComponent(val));
    }
  } catch { notify(noHelperMsg(), "err"); }
  setTimeout(() => setQSpin(false), RECAST_REENABLE_MS);       // proxy is up by then
}

// Offer to start a cast inside the recording, when this tab has one.
// A live stream can be cast from behind its edge only where the helper can ask its source for
// earlier segments, which today means YouTube; every other site keeps the plain cast it has always
// had. Offering the choice more widely would promise a rewind that arrives at the live edge anyway.
function replayableLive(url) {
  let h;
  try { h = new URL(url).hostname; } catch { return false; }
  return /(^|\.)youtube\.com$/.test(h) || /(^|\.)youtu\.be$/.test(h);
}

async function refreshStartRow() {
  const row = $("startRow");
  const tb = await activeTab();
  if (tb.id == null || !isSupported(tb.url || "")) { row.hidden = true; $("castRow").hidden = false; return; }
  const shown = readPageMedia(tb.id).then((pm) => {
    tellPage(pm);
    pagePos = pm.t || 0;
    pageDur = pm.d || 0;
    // A player that is starting up reports a runtime of nothing for a moment, which says nothing
    // about what it is about to show: what it showed last stands until it answers, and on a page
    // that has not answered yet, what the site is known to keep.
    const settled = pm.live || (Number.isFinite(pm.d) && pm.d > 1);
    pageLive = settled ? !!pm.live : (pageLiveKnown ? pageLive : replayableLive(tb.url || ""));
    pageLiveKnown = pageLiveKnown || settled;
    // On a running broadcast the point on offer is how far back it is being watched, which the page's
    // player answers directly. Sitting at the edge is nothing to offer at all.
    pageBehind = pageLive && !pm.atEdge ? (pm.behind || 0) : 0;
    pageWindow = pageLive ? (pm.dvrWindow || 0) : 0;
    const off = pageLive ? pageBehind : pagePos;
    const enough = pageLive ? pageBehind > 60 : pagePos > 30;
    $("startAtHere").querySelector(".lbl").textContent =
      enough ? hms(off) : tOr("rewindHere", "Position");
    $("startAtHere").hidden = !enough;     // a page at the edge has no point of its own to offer
  }).catch(() => {});
  const rec = await tabRecording(tb.id);
  await shown;
  // With a recording in hand these replace the plain cast: on a page whose broadcast has ended there
  // is no live to cast, and where there is one the casting view still offers a way back to it. A page
  // with no separate recording still gets them once its own player is known to sit inside a finite
  // video, which is what a source that casts as a seekable VOD looks like from here.
  // A page still showing a running broadcast is left out: its cast opens on the live edge, which has
  // no earlier point to start from, so the buttons would promise something they cannot deliver.
  const atPos = !rec && (pageLive
    ? replayableLive(tb.url || "") && pageBehind > 60
    : Number.isFinite(pageDur) && pageDur > 0 && pagePos > 30);
  // A running broadcast offers its beginning only where something reaches back to it: a recording,
  // or a window the source keeps behind its edge, whose oldest moment is the source's answer. The
  // edge itself is offered on any running broadcast, which a page moved back into its recording
  // still is: the helper says so for a channel it looked up, and a channel page with a recording
  // is one on a site that keeps recordings of running broadcasts only.
  $("startAtZero").hidden = !!pageLive && !rec && !replayableLive(tb.url || "");
  const kickChannel = /^https?:\/\/(www\.)?kick\.com\/[^/?#]+\/?$/i.test(tb.url || "");
  $("startLive").hidden = !(pageLive || recLive || (kickChannel && !!rec));
  // A device reached over DLNA takes a continuous stream of the live edge and nothing else, so
  // the points to start from are offered only to a device that plays through the receiver.
  const dev = deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
  const offers = !!(dev && dev.kind === "cast") && (rec || atPos);
  row.hidden = !offers;
  $("castRow").hidden = !!offers;
}

async function showPicker() {
  refreshRecovery().catch(() => {});
  setLive(false);
  view("picker");
  setSubtitleView(false);
  $("fixCast").hidden = false;
  qCtx.castQuality.url = ""; qCtx.castQuality.value = "best";   // reset casting-view menu tracking
  deviceMap.clear(); rowMap.clear(); $("devices").replaceChildren();
  selectedId = (await browser.storage.local.get("lastDevice")).lastDevice || null;
  const tb = await activeTab();
  if ((tb.url || "") !== activeUrl) { recUrl = ""; recLive = false; recTried = 0; }   // another page, another recording
  activeUrl = tb.url || "";
  try { mergeDevices((await call("/devices")).devices || []); }
  catch (e) { stopAll(); setLive(false); return view(e && e.unauthorized ? "needToken" : "noHelper"); }
  startScan();
  loadQualities();
  refreshDetectUI();
  updateSourceStatus();
  refreshStartRow();
}

function startScan() { if (pickerActive) return; pickerActive = true; setSpin(true); scanLoop(); }
function stopScan() { pickerActive = false; if (scanTimer) { clearTimeout(scanTimer); scanTimer = null; } setSpin(false); }
async function scanLoop() {
  if (!pickerActive) return;
  let res;
  try { res = await call("/devices?fresh=1"); }
  catch (e) { stopAll(); setLive(false); return view(e && e.unauthorized ? "needToken" : "noHelper"); }
  if (!pickerActive) return;
  mergeDevices(res.devices || []);
  updateSourceStatus();              // refresh the detected-source line while the picker is open
  refreshStartRow();                 // the recording may only surface once the page fetches it
  scanTimer = setTimeout(scanLoop, 1200);
}

// A device reachable more than one way (Cast and DLNA) comes as one entry per way, sharing a
// group. The list shows one row per group; a row with two ways carries a chooser, and the
// selection is always one entry, so the cast goes out the way that was chosen.
const rowMap = new Map();      // group -> row element
const wayPick = new Map();     // group -> kind last chosen for it
function groupOf(d) { return d.group || d.id; }
function entriesOf(group) {
  return [...deviceMap.values()].map(r => r.device).filter(d => groupOf(d) === group);
}
function pickedEntry(group) {
  const es = entriesOf(group);
  if (!es.length) return null;
  const want = wayPick.get(group);
  return es.find(d => want && d.kind === want) || es.find(d => d.preferred) || es[0];
}
function mergeDevices(found) {
  const ids = new Set(found.map(d => d.id));
  for (const [id, rec] of [...deviceMap]) {
    if (ids.has(id)) rec.misses = 0;
    else { rec.misses++; if (rec.misses >= 2) { deviceMap.delete(id); if (selectedId === id) selectedId = null; } }
  }
  for (const d of found) {
    if (deviceMap.has(d.id)) deviceMap.get(d.id).device = d;
    else deviceMap.set(d.id, { device: d, misses: 0 });
  }
  const groups = new Set([...deviceMap.values()].map(r => groupOf(r.device)));
  for (const [g, el] of [...rowMap]) if (!groups.has(g)) { el.remove(); rowMap.delete(g); }
  for (const g of groups) { if (!rowMap.has(g)) addDeviceEl(g); else updateDeviceEl(g); }
  if (!selectedId && deviceMap.size) {
    const first = pickedEntry(groupOf([...deviceMap.values()][0].device));
    selectedId = first ? first.id : null;
  }
  refreshSelectionUI(); updatePlaceholder(); castEnabled();
}

function addDeviceEl(group) {
  const lab = document.createElement("label");
  lab.className = "dev"; lab.dataset.group = group;
  const radio = document.createElement("input"); radio.type = "radio"; radio.name = "dev";
  const name = document.createElement("span"); name.className = "name";
  const ways = document.createElement("span"); ways.className = "ways";
  const model = document.createElement("span"); model.className = "model";
  lab.append(radio, name, ways, model);
  lab.addEventListener("click", (e) => {
    if (e.target.closest(".way")) return;
    const d = pickedEntry(group); if (d) selectDevice(d.id);
  });
  $("devices").appendChild(lab);
  rowMap.set(group, lab);
  updateDeviceEl(group);
}
function updateDeviceEl(group) {
  const el = rowMap.get(group); if (!el) return;
  const es = entriesOf(group);
  const shown = (selectedId && es.find(d => d.id === selectedId)) || pickedEntry(group);
  if (!shown) return;
  el.querySelector(".name").textContent = shown.name;
  el.querySelector(".model").textContent = shown.model || "";
  const ways = el.querySelector(".ways");
  ways.replaceChildren();
  if (es.length > 1) {
    for (const d of es.slice().sort((a, b) => (a.kind === "cast" ? 0 : 1) - (b.kind === "cast" ? 0 : 1))) {
      const b = document.createElement("button");
      b.type = "button"; b.className = "way"; b.dataset.id = d.id;
      b.textContent = d.kind === "cast" ? "Cast" : "DLNA";
      b.addEventListener("click", (e) => { e.preventDefault(); wayPick.set(group, d.kind); selectDevice(d.id); b.blur(); });
      ways.appendChild(b);
    }
  }
}
function removeDeviceEl(id) {
  const rec = deviceMap.get(id); if (!rec) return;
  deviceMap.delete(id);
  const g = groupOf(rec.device);
  if (!entriesOf(g).length) { const el = rowMap.get(g); if (el) el.remove(); rowMap.delete(g); }
  else updateDeviceEl(g);
}

function selectDevice(id) {
  selectedId = id;
  const rec = deviceMap.get(id);
  if (rec) wayPick.set(groupOf(rec.device), rec.device.kind);
  browser.storage.local.set({ lastDevice: id });
  refreshSelectionUI(); castEnabled();
}
function refreshSelectionUI() {
  const cur = selectedId && deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
  syncSubtitleControls();
  for (const [g, el] of rowMap) {
    const sel = !!cur && groupOf(cur) === g;
    el.classList.toggle("sel", sel);
    const r = el.querySelector("input"); if (r) r.checked = sel;
    for (const b of el.querySelectorAll(".way")) b.classList.toggle("on", sel && b.dataset.id === selectedId);
    if (sel) { el.querySelector(".name").textContent = cur.name; el.querySelector(".model").textContent = cur.model || ""; }
  }
}
function updatePlaceholder() {
  let ph = $("devices").querySelector(".ph");
  if (rowMap.size === 0 && !ph) {
    ph = document.createElement("div"); ph.className = "ph muted center";
    ph.textContent = t("searching"); $("devices").appendChild(ph);
  } else if (rowMap.size > 0 && ph) ph.remove();
}

function pickHeader(headers, name) {   // sniffed headers keep original casing; match case-insensitively
  if (!headers) return "";
  const ln = name.toLowerCase();
  for (const k in headers) if (k.toLowerCase() === ln) return headers[k];
  return "";
}
// Read a quality ladder the page lists in its own player config (a set of {quality, url} HLS renditions
// exposed before any one is fetched, so the sniffer only ever sees the playing quality). Runs in the
// loaded page's MAIN world via activeTab (the isolated world can't see inline <script> globals), reads
// the rendition list directly, and falls back to scanning the HTML. No re-fetch (which hosts bot-block);
// the page's own auth already applies. Returns {ladder:{height:url}, diag:{...}}.
async function readPageLadder(tabId) {
  const diag = { scripting: !!(browser.scripting && browser.scripting.executeScript) };
  if (!diag.scripting) return { ladder: {}, diag };
  try {
    const res = await browser.scripting.executeScript({
      target: { tabId },
      world: "MAIN",
      func: async () => {
        // Read-only scan of the page HTML for the player's rendition list ({quality, url} objects). No
        // touching of window globals (some sites boobytrap them and break their own player when read).
        // Targeted: find each HLS url, then read the quality from its immediate enclosing object. This
        // avoids scanning the whole (multi-MB) document for every JSON object.
        const out = {}, d = { htmlLen: 0, hits: 0 };
        const push = (q, u) => {
          const h = parseInt(q, 10);
          if (h >= 100 && h <= 4320 && /\.m3u8/.test(u) && out[h] === undefined) out[h] = String(u);
        };
        try {
          const html = document.documentElement.outerHTML; d.htmlLen = html.length;
          const urlRe = /"(?:videoUrl|url|src|file|manifest)"\s*:\s*"([^"]*\.m3u8[^"]*)"/g;
          let m;
          while ((m = urlRe.exec(html))) {
            d.hits++;
            let a = m.index; const lo = Math.max(0, m.index - 2000);
            while (a > lo && html[a] !== "{") a--;
            let b = m.index; const hi = Math.min(html.length, m.index + 2000);
            while (b < hi && html[b] !== "}") b++;
            const o = html.slice(a, b + 1);
            const q = o.match(/"(?:quality|label|res|height)"\s*:\s*"?(\d{3,4})p?"?/);
            if (q) { try { push(q[1], JSON.parse('"' + m[1] + '"')); } catch { push(q[1], m[1].replace(/\\\//g, "/")); } }
          }
          // Some players don't inline the m3u8 URLs; mediaDefinitions[].videoUrl points at a remote list
          // endpoint (.../media/hls/?s=...) that returns the per-quality URLs only when fetched. Fetch it
          // right here in the page: it's same-origin, so the browser attaches the session cookie itself and
          // the helper never handles it. Only when nothing was inlined.
          if (!Object.keys(out).length) {
            const rm = html.match(/"videoUrl"\s*:\s*"([^"]*?\\?\/media\\?\/hls\\?\/[^"]*?)"/);
            if (rm) {
              let ru; try { ru = JSON.parse('"' + rm[1] + '"'); } catch { ru = rm[1].replace(/\\\//g, "/"); }
              try {
                const resp = await fetch(ru, { credentials: "include" });
                const arr = await resp.json();
                for (const it of (Array.isArray(arr) ? arr : [])) {
                  const h = parseInt(it && it.quality, 10);
                  if (h >= 100 && h <= 4320 && it && typeof it.videoUrl === "string" && out[h] === undefined) out[h] = it.videoUrl;
                }
                d.resolved = Object.keys(out).length;
              } catch (e) { d.rerr = String(e).slice(0, 50); }
            }
          }
        } catch (e) { d.err = String(e).slice(0, 60); }
        return { out, d };
      },
    });
    const r = (res && res[0] && res[0].result) || {};
    return { ladder: r.out || {}, diag: Object.assign(diag, r.d || {}) };
  } catch (e) { diag.execErr = String(e).slice(0, 80); return { ladder: {}, diag }; }
}

async function loadQualities() {
  qCtx.quality.matrix = []; qCtx.quality.qualities = [];   // keep the picked value across stop/re-cast
  setPickQSpin(true);                                      // show it's loading so the menu isn't opened empty
  try {
    let body = "url=" + encodeURIComponent(activeUrl || "");
    if (!activeUrl || !isSupported(activeUrl)) {
      // not a streamlink-resolvable page: read the sniffed HLS sources; the helper finds the master among
      // them and lists its variants, plus reads any full ladder the watch page inlines in its HTML.
      const tb = await activeTab();
      // The sniffed sources and the page-ladder read are independent; run them together so the page scan
      // overlaps the background wakeup instead of stacking in series.
      const [det, lr] = await Promise.all([
        browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null),
        readPageLadder(tb.id),                    // the full ladder read straight from the loaded page
      ]);
      // instant: the background precomputes this tab's qualities as the page plays, so show that cached
      // list right away (like the already-warm device list). The refresh below still runs so a rendition
      // that appeared after the precompute lands too.
      const pc = det && det.qualities;
      if (pc && (pc.qualities || []).length) {
        qCtx.quality.qualities = pc.qualities;
        qCtx.quality.matrix = pc.matrix || [];
        if (!qValid("quality")) qCtx.quality.value = "best";
        qSyncTrig("quality"); qRefresh("quality"); setPickQSpin(false);
      }
      const srcs = ((det && det.sources) || []).filter(s => s.type === "hls" || s.type === "dash");
      if (!srcs.length) {
        if (!(qCtx.quality.qualities || []).length) { qCtx.quality.value = "best"; qSyncTrig("quality"); }
        return;
      }
      const hs = {};   // Referer/Origin/UA that the host needs to serve the master (never the Cookie, in a URL)
      for (const k of ["Referer", "Origin", "User-Agent"]) { const v = pickHeader(srcs[0].headers, k); if (v) hs[k] = v; }
      body = "url=" + encodeURIComponent(srcs[0].url)
           + "&h=" + encodeURIComponent(JSON.stringify(hs))
           + "&urls=" + encodeURIComponent(JSON.stringify(srcs.map(s => s.url)))
           + "&ladder=" + encodeURIComponent(JSON.stringify(lr.ladder || {}))
           + "&ldiag=" + encodeURIComponent(JSON.stringify(lr.diag || {}));
    }
    let res;
    try { res = await call("/qualities", { method: "POST", body }); }
    catch { return; }
    qCtx.quality.matrix = res.matrix || [];
    qCtx.quality.qualities = res.qualities || [];
    if (!qValid("quality")) qCtx.quality.value = "best";     // the pick isn't offered by this source
    qSyncTrig("quality");
    qRefresh("quality");
  } finally {
    setPickQSpin(false);
  }
}

// ---- generic-site discovery (optional webRequest + <all_urls>, granted from the popup) ----
// DETECT_PERM is defined in constants.js (loaded first in popup.html).
async function hasDetectPermission() {
  try { return await browser.permissions.contains(DETECT_PERM); } catch { return false; }
}
async function refreshDetectUI() {
  $("enableDetect").hidden = await hasDetectPermission();
}
async function enableDetection() {
  let granted = false;
  try { granted = await browser.permissions.request(DETECT_PERM); } catch {}
  await refreshDetectUI();
  if (granted) notify(t("detectEnabledReload"));
}
async function detectedSource(tabId) {
  try {
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId });
    return (det && det.sources && det.sources[0]) || null;
  } catch { return null; }
}
// Every HLS source the sniffer captured for the tab (newest-first). The player fetches the master once
// then rides a variant, so the master is usually in here alongside the variant; the helper picks it out
// to list qualities and to cast adaptive / paired audio+video.
async function detectedHlsSources(tabId) {
  try {
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId });
    return ((det && det.sources) || []).filter(s => s.type === "hls");
  } catch { return []; }
}
// live "source detected" indicator for unknown sites, so the user sees the sniffer working
async function updateSourceStatus() {
  const st = $("status");
  const tb = await activeTab();
  const url = tb.url || "";
  if (!url || isSupported(url)) { st.textContent = ""; return; }
  if (!(await hasDetectPermission())) { st.textContent = ""; return; }   // enableDetect button covers this
  const src = await detectedSource(tb.id);
  st.textContent = src ? `${t("sourceDetected")} (${src.type.toUpperCase()})` : t("sourceNone");
}

// A stream address supplied in the picker, for a page whose media the sniffer cannot reach. Only
// counts while the field is showing, so a leftover value can't silently override a normal cast.
function manualMedia() {
  const row = $("manualRow"), inp = $("manualUrl");
  const v = row && !row.hidden && inp ? inp.value.trim() : "";
  return /^https?:\/\//i.test(v) ? v : "";
}

// What the page's own <video> elements point at, for a source that never crossed the wire. Only an
// ordinary address is usable: a MediaSource-fed element carries a blob: url, a buffer inside that
// page, which can be neither re-fetched nor opened by a target. The largest element across every
// reachable frame wins (players commonly live in an embed); blobOnly = a video exists, unreachable.
async function readPageMedia(tabId) {
  if (!(browser.scripting && browser.scripting.executeScript)) return { url: "", blobOnly: false };
  const probe = () => {
    // A live edge and a recording look alike from the media element: on a stream that has run for
    // hours with its whole window seekable, the runtime and the seekable end both sit still while
    // playback advances. The page's player answers for what it is showing now. The page's own
    // markup (isLiveBroadcast without an endDate) describes what the page first loaded, which on a
    // site that moves between videos without reloading can be another video altogether, so it is
    // read only when the player answers nothing. The player's live styling is the last word.
    const mp = document.querySelector('#movie_player');
    let live = false, liveSrc = "";
    try {
      const pr = mp && mp.getPlayerResponse ? mp.getPlayerResponse() : null;
      const vd = pr && pr.videoDetails;
      if (vd) { live = !!vd.isLive; liveSrc = "p"; }
    } catch (e) {}
    if (!liveSrc) {
      const lb = document.querySelector('meta[itemprop="isLiveBroadcast"]');
      if (lb) {
        live = String(lb.content || "").toLowerCase() !== "false"
               && !document.querySelector('meta[itemprop="endDate"]');
        liveSrc = "m";
      }
    }
    if (!live && mp && mp.classList && mp.classList.contains("ytp-live")) { live = true; liveSrc += "c"; }
    // A running broadcast's media element reports a runtime that is a placeholder, so how far behind
    // the edge it is being watched cannot be taken from it: on one stream it read as 188 days, on
    // another as fourteen hours, and neither moved with playback. The page's own player keeps the
    // seekable bounds that do mean something, and says whether it is sitting at the edge at all.
    let behind = 0, atEdge = false, dvrWindow = 0;
    try {
      const ps = mp && mp.getProgressState ? mp.getProgressState() : null;
      if (ps && isFinite(ps.seekableEnd) && isFinite(ps.current)) {
        behind = Math.max(0, ps.seekableEnd - ps.current);
        dvrWindow = Math.max(0, ps.seekableEnd - (ps.seekableStart || 0));
        atEdge = !!ps.isAtLiveHead;
      }
    } catch (e) {}
    // The address comes from the largest element with an ordinary one. The position comes from
    // the element that is playing, else the largest: a page that moves between a broadcast and a
    // recording of it can keep both elements around, the same size, the idle one at zero.
    let best = "", bestArea = -1, blobOnly = false, bestT = 0, bestD = 0, el = null, elScore = -1;
    for (const v of document.querySelectorAll("video")) {
      const s = v.currentSrc || v.src || "";
      if (!s) continue;
      const a = (v.videoWidth || v.clientWidth || 0) * (v.videoHeight || v.clientHeight || 0);
      if (/^https?:\/\//i.test(s)) {
        if (a > bestArea) { bestArea = a; best = s; }
      } else {
        blobOnly = true;                       // a MediaSource src still reports a usable position
      }
      const score = (!v.paused && v.readyState >= 2 ? 1e12 : 0) + a;
      if (score > elScore) { elScore = score; el = v; bestT = v.currentTime || 0; bestD = v.duration || 0; }
    }
    // Away from the player above, the element itself says what it is showing. A running broadcast
    // reports no runtime, or a placeholder of months, and its seekable range is the window it can
    // move through, the range's end being its live edge; its position counts from wherever
    // playback began. A recording reports its runtime, and its position is a point of it.
    if (!mp && el) {
      if (bestD === Infinity || bestD > 1e7) {
        live = true; liveSrc = "e"; atEdge = true;
        try {
          const sk = el.seekable;
          if (sk && sk.length) {
            const end = sk.end(sk.length - 1);
            behind = Math.max(0, end - (el.currentTime || 0));
            dvrWindow = Math.max(0, end - sk.start(0));
            // Bounds as long as the runtime placeholder say nothing about where the edge is.
            if (!isFinite(behind) || behind > 259200) { behind = 0; dvrWindow = 0; }
            atEdge = behind < 12;
          }
        } catch (e) {}
      } else if (bestD > 0) {
        live = false; liveSrc = "e";
      }
    }
    return { url: best, area: bestArea, blobOnly, t: bestT, d: bestD, live, liveSrc, behind, atEdge, dvrWindow };
  };
  // In the page's own world, where a player that answers for its live bounds is reachable: those are
  // methods the page script hangs on its element, and an isolated world sees the element without
  // them. The media element itself reads the same either way, so a world that cannot be had costs
  // only the live bounds.
  // The page's own frame first, which is where the player of every site handled here lives; the
  // frames inside it only when that one shows no video, since a page can carry dozens of them and
  // reaching into each is what makes the reading slow.
  let res, err = "";
  const why = (e) => String((e && e.message) || e).slice(0, 60);
  const hasVideo = (rs) => (rs || []).some((f) => f && f.result && (f.result.url || f.result.blobOnly));
  try {
    res = await browser.scripting.executeScript({ target: { tabId }, world: "MAIN", func: probe });
    if (!hasVideo(res)) {
      res = await browser.scripting.executeScript({ target: { tabId, allFrames: true }, world: "MAIN", func: probe });
    }
  } catch (e1) {
    err = why(e1);
    try {
      res = await browser.scripting.executeScript({ target: { tabId }, func: probe });
      if (!hasVideo(res)) {
        res = await browser.scripting.executeScript({ target: { tabId, allFrames: true }, func: probe });
      }
    } catch (e4) { return { url: "", blobOnly: false, err: err + "|" + why(e4) }; }
  }
  let url = "", area = -1, blobOnly = false, t = 0, d = 0, live = false, liveSrc = "";
  let behind = 0, atEdge = false, dvrWindow = 0;
  for (const f of res || []) {
    const r = f && f.result;
    if (!r) continue;
    if (r.url && r.area > area) { area = r.area; url = r.url; }
    if (r.t > t) { t = r.t; d = r.d || 0; }   // the runtime of the frame the position came from
    blobOnly = blobOnly || !!r.blobOnly;
    if (r.live && !live) { live = true; liveSrc = r.liveSrc || ""; }   // the frame carrying the page's own player is the one that knows
    if (r.behind > behind) { behind = r.behind; atEdge = !!r.atEdge; }
    else if (r.atEdge) atEdge = true;
    // The page reports the window wherever its player sits, the edge included, where how far behind
    // it is reads as zero.
    if ((r.dvrWindow || 0) > dvrWindow) dvrWindow = r.dvrWindow;
  }
  return { url, blobOnly, t, d, live, liveSrc, behind, atEdge, dvrWindow, err, frames: (res || []).length };
}

// Read off the path, so a signed query string does not hide the extension.
function isHlsPlaylist(u) {
  let p;
  try { p = new URL(u).pathname.toLowerCase(); } catch { return false; }
  return p.endsWith(".m3u8") || p.endsWith(".m3u");
}

// The button casts whichever source is in play, so its label follows the field.
function syncCastLabel() {
  $("castBtn").textContent = manualMedia() ? tOr("castUrlButton", "Cast this URL")
                                           : tOr("castButton", "Cast this tab");
}

let submitting = false, began = 0, lastSession = null, dismissed = null;
let phaseMode = "", expanded = null;
function expandJourney(open) {
  $("journeyBody").hidden = !open;
  $("journeyHead").setAttribute("aria-expanded", String(open));
}
$("journeyHead").onclick = () => {
  expanded = $("journeyBody").hidden;
  expandJourney(expanded);
};
$("dismissCast").onclick = () => {
  dismissed = lastSession;
  $("journey").hidden = true;
};
$("fixCast").onclick = () => {
  $("journey").hidden = true;
  dismissed = lastSession;
  castCurrentTab();
};
function stage(step, title, detail, mode="busy", metric="") {
  const box = $("journey");
  box.hidden = false;
  box.dataset.state = mode;
  $("phase").textContent = title;
  $("explain").textContent = detail;
  $("elapsed").textContent = metric || (mode === "busy" && began ? Math.max(0,Math.floor((Date.now()-began)/1000))+"s" : "");
  [...$("steps").children].forEach((el,i) => el.className = i<step ? "done" : i===step ? "now" : "");
  $("fixRow").hidden = mode !== "error";
  $("fixCast").hidden = $("pickerView").hidden;
  if (mode !== phaseMode) {
    expanded = null;
    expandJourney(mode !== "ready");
  } else if (expanded === null) expandJourney(mode !== "ready");
  const summary = $("playbackSummary");
  if (summary) {
    if (mode === "ready") {
      summary.textContent = [title, detail, metric].filter(Boolean).join(" · ");
      summary.hidden = false;
    } else {
      summary.hidden = true;
    }
  }
  phaseMode = mode;
}
function reflectCast(s) {
  if (submitting || !s.session || dismissed === s.session) return;
  if (lastSession !== s.session) {
    lastSession = s.session;
    began = s.started*1000;
    phaseMode = "";
  }
  const events = s.events || [];
  const has = name => events.some(e => e.event === name);
  const last = events.at(-1) || {};
  const frame = events.findLast(e => ["PLAYING","PAUSED_PLAYBACK"].includes(e.event));
  const size = frame?.queued == null ? "" : (frame.queued/1048576).toFixed(1)+" MB buffered";
  if (!s.casting) {
    if ((Date.now()-began > 600000 && $("castingView").hidden) || has("completed")) {
      $("journey").hidden = true;
      return;
    }
    if (has("device-unavailable") || has("unreachable-timeout"))
      return stage(2,"TV unreachable", IS_SERVER_MODE
        ? "Check that the TV is on and reachable from the cast server, then select it again."
        : "Check that the TV is on and connected to the same network, then select it again.","error");
    if ((!frame && has("source-empty")) || has("dash-start-failed") || s.perror)
      return stage(1,"No video data","Refresh the video page and press Play to get a fresh stream, then retry.","error");
    if (!frame) return stage(has("stream-open") ? 3 : 2,"Playback didn’t start",
      has("stream-open") ? "The TV connected but never confirmed playback. Try a different quality or source." : "The TV never opened the stream. Check the TV connection and try again.","error");
    return stage(3,"Playback stopped",frame.pos ? "Last TV position · "+fmtClock(frame.pos)+". Use Reconnect & resume on the original tab." : "The TV stopped. Check the player before retrying.","error");
  }
  if (["tv-unreachable","tv-position-timeout","tv-state-timeout","reconnecting","reconnect-failed","tv-stopped"].includes(last.event))
    return stage(2,last.event==="reconnecting"?"Reconnecting · attempt "+last.attempt:"Waiting for TV",
      frame?.pos ? "Last confirmed position · "+fmtClock(frame.pos) : "Checking the connection to your TV.");
  if (s.casting && !s.events?.length && Date.now()-began > 12000) return stage(2,"Waiting for playback","Check the TV for a connection prompt.");
  if (has("source-empty") && !frame) return stage(1,"No data yet","The source returned no video. Retrying…");
  if (has("dash-start-failed") && !frame) return stage(1,"Video unavailable","Couldn’t prepare the video. Refresh the movie page and press Play.","error");
  if (last.event==="seek-not-ready") return stage(3,"Jump failed","The new position didn’t load. Try again in a moment.","error");
  if (last.event==="seek-sent") return stage(3,"Seeking to "+fmtClock(last.pos),"Waiting for the TV to confirm the new position.");
  if (frame && !["TRANSITIONING","stream-open","receiver-closed"].includes(last.event)) {
    const encoder = events.findLast(e=>e.event==="dash-encoder");
    const detail = encoder?.hardware ? "Hardware video conversion · H.264" : "The TV confirmed playback.";
    return stage(4,frame.event==="PLAYING"?"Playing on TV":"Paused on TV", detail,"ready",size);
  }
  if (has("stream-open")) return stage(3,"Starting playback","The TV opened the stream. Waiting for playback confirmation.");
  if (has("tv-connect")) return stage(2,"Connecting to TV","Waiting for the TV to request video.");
  if (has("dash-encoder")) return stage(1,"Buffering video","Preparing the first frames for the TV.");
  if (has("source-check")) return stage(1,"Preparing video","Checking the format and choosing audio and video tracks.");
  return stage(2,"Locating TV", IS_SERVER_MODE
    ? "Checking the selected device on the server's network."
    : "Checking the selected device on your network.");
}

async function castCurrentTab() {
  if (submitting) return;
  if (!selectedId) return notify("Select a TV first.", "err");
  submitting = true;
  began = Date.now();
  dismissed = lastSession;
  phaseMode = "";
  stage(0,"Finding video","Reading the player and detected sources in this tab.");
  try {
    await submitCast();
  } catch {
    stage(0,"Couldn’t read this tab","Open the movie page and press Play before casting.","error");
  } finally {
    submitting = false;
    castEnabled();
    $("fixCast").hidden = $("pickerView").hidden;
    if (phaseMode === "busy" && !$("pickerView").hidden) {
      stage(0,"Check the source",$("notice").textContent || "Select a TV and play the video before casting.","error");
      $("notice").hidden = true;
    }
  }
}

// Reloading the extension clears its request history while an open player
// may still have the manifest in its frame's Resource Timing buffer.
async function recoverManifest(tabId) {
  try {
    const frames = await browser.scripting.executeScript({
      target: { tabId, allFrames: true },
      func: () => {
        if (![...document.querySelectorAll("video")].some(v =>
          (v.currentSrc || v.src || "").startsWith("blob:") && v.readyState >= 1)) return null;
        const urls = new Set();
        for (const entry of performance.getEntriesByType("resource")) {
          if (!["fetch", "xmlhttprequest", "video"].includes(entry.initiatorType)) continue;
          if (entry.responseStatus >= 400) continue;
          const u = new URL(entry.name);
          if (/^https?:$/.test(u.protocol) && !u.username && !u.password && /\.(mpd|m3u8)$/i.test(u.pathname))
            urls.add(u.href);
        }
        return urls.size === 1 ? [...urls][0] : "";
      }
    });
    // Never guess between players or borrow cookies from a fragment.
    const players = frames.filter(f => typeof f.result === "string");
    if (players.length !== 1 || !players[0].result) return null;
    const url = players[0].result;
    return { url, type: /\.mpd$/i.test(new URL(url).pathname) ? "dash" : "hls" };
  } catch { return null; }
}

async function submitCast() {
  if (!selectedId) return;
  const dev = deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
  if (!dev) return;
  $("castBtn").disabled = true;
  const tb = await activeTab();
  const url = tb.url || "";
  const quality = qCtx.quality.value || "best";
  let media = "", headers = "", medias = "", ladder = "", dvrRec = "", pgNote = "";
  const supplied = manualMedia();
  // A supplied address is unrelated to the open page, so the tab's title names the wrong thing; sent
  // empty, the helper reads a title off the page url, which is the tab again. So send a fixed label.
  const what = supplied ? tOr("manualTitle", "Stream") : ((tb.title || "").trim() || url);
  if (supplied) {
    media = supplied;
    // The source list is what has the helper read the stream from its content, so an on-demand one
    // keeps its seek bar (a bare media url is treated as live). The list is read as HLS playlists:
    // a direct file or a DASH manifest in it would be served through the wrong proxy.
    if (isHlsPlaylist(supplied)) medias = JSON.stringify([supplied]);
    // Carry over the headers the sniffer captured on this tab. A host that checks Referer or Origin
    // refuses a request arriving without them, so the address alone is not enough to fetch it.
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null);
    const seen = (det && det.sources || []).find(s => s.headers && Object.keys(s.headers).length);
    headers = JSON.stringify((seen && seen.headers) || {});
  } else if (!isSupported(url)) {
    // unknown site -> use the media the background sniffer captured. Prefer the HLS sources (the helper
    // casts the master among them); fall back to any single sniffed source (e.g. a direct file).
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null);
    const hls = ((det && det.sources) || []).filter(s => s.type === "hls");
    let src = hls[0] || det?.sources?.[0];
    if (!src || (src.type === "file" && /[.]webm(?:[?#]|$)/i.test(src.url))) {
      const el = await readPageMedia(tb.id);
      if (el.blobOnly && !el.url) {
        src = await recoverManifest(tb.id);
        if (!src) {
          notify("Chrome missed the video playlist. Refresh the movie page, press Play, then cast again. Your saved position is unchanged.", "err");
          return;
        }
        if (src.type === "hls") hls.push(src);
      } else if (!src && !el.url) {
        notify((await hasDetectPermission()) ? t("noSourceFound") : t("enableDetectHint"));
        return;
      } else if (!src) media = el.url;
    }
    if (src) {
      media = src.url;
      headers = JSON.stringify(src.headers || {});
      if (hls.length) medias = JSON.stringify(hls.map(s => s.url));
      // per-quality URLs read from the page (inline, or resolved in-page from a remote list endpoint) so a
      // picked quality can be cast by its own url. For a remote list this re-fetches -> fresh, unexpired urls.
      ladder = JSON.stringify((await readPageLadder(tb.id)).ladder || {});
    }
  } else {
    // A helper-resolved page may also expose a recording of the ongoing broadcast, which its player
    // fetches over the wire once the viewer rewinds. Every sniffed playlist goes along as a candidate;
    // the helper tells the recording apart from the live window by content, and only then offers a
    // rewind. Watching live stays on the low-latency edge either way.
    dvrRec = await tabRecording(tb.id);
    // Read the page again now: what it shows may have moved since the picker was drawn, and a
    // popup opened onto a running cast never drew it at all.
    const pm = await readPageMedia(tb.id);
    pageLive = !!pm.live;
    pageBehind = pageLive && !pm.atEdge ? (pm.behind || 0) : 0;
    pageWindow = pageLive ? (pm.dvrWindow || 0) : 0;
    pgNote = pageNote(pm);
  }
  // A YouTube broadcast that keeps a window behind its edge is cast as that window wherever the page
  // sits, so the television can move back through it even when the cast opens at the edge.
  const castWindow = !dvrRec && !supplied && pageWindow > 0
    && (castBehind > 0 || (pageLive && replayableLive(url)));
  try {
    const subtitles = await selectedSubtitles(tb.id, supplied, dev.kind);
    const customStartInput = $("customStartTime");
    const customStartSec = customStartInput ? parseTimestampInput(customStartInput.value) : -1;
    if (customStartInput.value.trim() && customStartSec < 0) throw new Error("Enter a time like 12:45.");
    if (customStartSec >= 0) { castFrom = customStartSec; }
    else if (!supplied && media && dev.kind !== "cast" && castFrom < 0) {
      const current = await readPageMedia(tb.id);
      if (!current.live && current.t >= 3 && current.t < current.d - 5) castFrom = current.t;
    }
    // POST: the captured request headers (incl. Cookie) go in the body, never the URL/query.
    const body =
      `url=${encodeURIComponent(url)}&device=${encodeURIComponent(dev.host)}` +
      `&name=${encodeURIComponent(dev.name)}&title=${encodeURIComponent(what)}` +
      `&quality=${encodeURIComponent(quality)}&kind=${encodeURIComponent(dev.kind || "dlna")}` +
      (media ? `&media=${encodeURIComponent(media)}&headers=${encodeURIComponent(headers)}` : ``) +
      (medias ? `&medias=${encodeURIComponent(medias)}` : ``) +
      (ladder ? `&ladder=${encodeURIComponent(ladder)}` : ``) +
      (dvrRec ? `&dvrrec=${encodeURIComponent(dvrRec)}` : ``) +
      (dvrRec && castFrom >= 0 ? `&dvrstart=${Math.floor(castFrom)}` : ``) +
      (!dvrRec && castFrom > 0 ? `&start=${Math.floor(castFrom)}` : ``) +
      (customStartSec === 0 ? `&noautoseek=1` : ``) +
      (!dvrRec && castBehind > 0 ? `&behind=${Math.floor(castBehind)}` : ``) +
      (castWindow ? `&window=${Math.floor(pageWindow)}` : ``) +
      // what the page reported, for the helper's log
      (pgNote ? `&pg=${encodeURIComponent(pgNote)}` : ``);
    if (body.length > 262144) throw new Error("Video request too large.");
    castFrom = -1; castBehind = 0;      // consumed: a later plain cast opens on the live edge
    stage(1,"Checking stream", IS_SERVER_MODE
      ? "The cast server is validating the video source and the selected quality."
      : "The laptop is validating the video source and the selected quality.");
    let r = await call("/cast", Subtitles.post(body, subtitles));
    if (!r.ok && subtitles && subtitles.mode === "burn" && Subtitles.isBurnUnsupportedError(r.error)) {
      const nativeSubs = { ...subtitles, mode: "native" };
      r = await call("/cast", Subtitles.post(body, nativeSubs));
      if (r.ok && !r.already) notify("Using TV native subtitles for this video.");
    }
    if (r.ok && !r.already) {
      stage(1, IS_SERVER_MODE ? "Starting cast server" : "Starting the helper", "Waiting for the first video data.");
      if (customStartInput) customStartInput.value = "";
      browser.runtime.sendMessage({
        cmd: "setCastCtx",
        ctx: { tabId: tb.id, manual: !!supplied, url: r.url || url, device: dev.host, name: dev.name, kind: dev.kind || "dlna", quality: r.quality || quality }
      }).catch(() => {});
      // remember this cast's quality list extension-wide so the cast view shows it in any window/tab
      // without re-deriving it (the renditions don't change for the life of the cast).
      try { await browser.storage.session.set({ castQuals: { url: r.url || url, manual: !!supplied,
        qualities: supplied ? [] : (qCtx.quality.qualities || []) } }); } catch {}
      showCasting(r.name || dev.name, whatOf(r) || what, r.url || url, r.quality || quality);
    }
    else if (r.already) { dismissed = null; showCasting(r.name,whatOf(r),r.url,r.quality); }
    else { stage(1,"Stream unavailable",castFailMsg(r),"error"); }
  } catch (e) {
    stage(1,"Couldn’t start cast",e.unauthorized ? needTokenMsg() : e.message || noHelperMsg(),"error");
  }
}

async function stopCast() {
  dismissed = lastSession; $("journey").hidden = true;
  clearTimeout(jumpTimer); jumpTarget = null;
  try { await call("/stop"); } catch { notify(IS_SERVER_MODE ? "Could not stop playback. Check the cast server." : "Could not stop playback. Check the helper.", "err"); return; }
  try { await browser.storage.session.remove("castQuals"); } catch {}   // the cached quality list is stale now
  await showPicker();
}

$("castBtn").addEventListener("click", castCurrentTab);
$("quality").addEventListener("click", () => qToggleMenu("quality", () => {}));
$("castQuality").addEventListener("click", () => qToggleMenu("castQuality", changeCastQuality));
document.addEventListener("click", (e) => {   // click outside a trigger/menu closes any open menu
  if (e.target.closest(".qtrig") || e.target.closest(".qmenu")) return;
  $("qualityMenu").hidden = true; $("castQualityMenu").hidden = true;
}, true);
$("enableDetect").addEventListener("click", enableDetection);
$("stopBtn").addEventListener("click", stopCast);
$("retryHelper").addEventListener("click", init);
$("getHelper").addEventListener("click", () => browser.tabs.create({ url: SITE_URL }));
$("openOptions").addEventListener("click", () => browser.runtime.openOptionsPage());
$("manualToggle").addEventListener("click", () => {
  const row = $("manualRow");
  row.hidden = !row.hidden;
  if (!row.hidden) $("manualUrl").focus();
  syncCastLabel();
});
$("manualUrl").addEventListener("input", syncCastLabel);
$("manualPaste").addEventListener("click", async () => {
  try { $("manualUrl").value = (await navigator.clipboard.readText()).trim(); }
  catch { $("manualUrl").focus(); }   // clipboard read blocked -> the keyboard paste still works
  syncCastLabel();
});
$("startAtZero").addEventListener("click", () => {
  // The beginning of a window kept behind a live edge is however far back the source reaches, asked
  // for as more distance than any broadcast has; a recording's beginning is its moment zero.
  if (pageLive && !recUrl) { castBehind = FROM_THE_TOP; castFrom = -1; } else { castFrom = 0; castBehind = 0; }
  castCurrentTab();
});
$("startLive").addEventListener("click", () => { castFrom = -1; castBehind = 0; castCurrentTab(); });
$("startAtHere").addEventListener("click", () => {
  if (pageLive) { castBehind = pageBehind; castFrom = -1; } else { castFrom = pagePos; }
  castCurrentTab();
});
// A cast with a recording behind it is switched onto that recording at a moment; one carrying its
// own timeline is asked for a moment of what it is already playing. Same two points, different verb.
function rewindTo(sec) {
  const at = Math.max(0, Math.floor(sec));
  return castSeekable ? `/rewind?seek=1&t=${at}` : `/rewind?t=${at}`;
}
// Following the page on a replay is not a move within what is playing: the replay is anchored again,
// this time where the page is, and starts over from there. Its beginning is the same request with
// more distance asked for than any broadcast has, which the helper answers with the oldest moment
// the source still keeps.
function rewindFollow(sec) {
  return `/rewind?behind=${Math.max(0, Math.floor(sec))}`;
}
const FROM_THE_TOP = 864000;   // further back than any window reaches, so it lands on its oldest
$("rewindStart").addEventListener("click", async () => {
  try { await call(castReplay ? rewindFollow(FROM_THE_TOP) : rewindTo(0)); }
  catch { notify(noHelperMsg(), "err"); }
});
$("rewindHere").addEventListener("click", async () => {
  // A page that answers how far behind the edge it sits names the point by that distance; one that
  // answers only its own time names it by that time, which a window over a recording counts the same way.
  try { await call(castReplay && castBehindNow > 0 ? rewindFollow(castBehindNow) : rewindTo(pagePos)); }
  catch { notify(noHelperMsg(), "err"); }
});
$("backLive").addEventListener("click", async () => {
  // On a replay the edge is a point of the window like any other, reached by asking for no distance
  // behind it; on a cast with a recording it is the other source, and switching back to it.
  try { await call(castReplay ? rewindFollow(0) : "/rewind?live=1"); }
  catch { notify(noHelperMsg(), "err"); }
});
$("notice").addEventListener("click", () => { $("notice").hidden = true; clearTimeout(noticeTimer); });
$("helperOld").addEventListener("click", (e) => { e.preventDefault(); browser.tabs.create({ url: SITE_URL + "#update" }); });

// ---- Custom Full TV Remote & Episode Controls ----
let tvScrubDragging = false;
let tvVolDragging = false;
let tvDurSec = 0;
let tvPosSec = 0;
let tvPollTimer = null;
let tvVolDebounce = null;

function fmtClock(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

function parseTimestampInput(raw) {
  const s = (raw || "").trim();
  if (!s) return -1;
  if (/^\d+$/.test(s)) return parseInt(s, 10);
  const parts = s.split(":").map((x) => x.trim());
  if (parts.length === 2 && parts.every((x) => /^\d+$/.test(x))) {
    return parseInt(parts[0], 10) * 60 + parseInt(parts[1], 10);
  }
  if (parts.length === 3 && parts.every((x) => /^\d+$/.test(x))) {
    return parseInt(parts[0], 10) * 3600 + parseInt(parts[1], 10) * 60 + parseInt(parts[2], 10);
  }
  return -1;
}

let bufferedDash = false;
async function tvCtrl(params) {
  if (params.action === "seek" && bufferedDash) {
    const r = await call("/rewind?seek=1&t="+encodeURIComponent(params.t));
    if (!r.ok) throw new Error("Seek unavailable");
    jumpTarget = Number(params.t);
    jumpUntil = Date.now()+12000;
    $("tvStateLbl").textContent = "Buffering…";
    return {ok:true, pos:jumpTarget};
  }
  const qs = new URLSearchParams(params).toString();
  const result = await call("/tv/control", {method:"POST",body:qs,timeoutMs:8000});
  if (!result.ok) throw new Error(result.error || "TV rejected command");
  return result;
}

let pollingTv = false;
let tvStateKnown = false, tvMuteKnown = false, lastCmdAt = 0;
let jumpTimer = null, jumpTarget = null, jumpUntil = 0;
async function pollTvInfo() {
  if ($("castingView").hidden || pollingTv) return;
  pollingTv = true;
  try { await readTvInfo(); } finally { pollingTv = false; }
}
async function readTvInfo() {
  const pollStarted = Date.now();
  try {
    const [info, rstate] = await Promise.all([
      call("/tv/info",{timeoutMs:6000}).catch(() => null),
      browser.runtime.sendMessage({ cmd: "getRemoteState" }).catch(() => null),
    ]);
    if (rstate) {
      $("autoNextToggle").checked = !!rstate.autoPlayNext;
      const es = $("epStatus");
      if (rstate.switching && rstate.switchMsg) {
        es.textContent = rstate.switchMsg;
        es.hidden = false;
      } else {
        es.hidden = true;
      }
      $("epPrevBtn").disabled = !!rstate.switching;
      $("epNextBtn").disabled = !!rstate.switching;
    }
    if (!info || !info.ok) {
      $("tvStateLbl").textContent = "Waiting for TV…";
      return;
    }
    tvDurSec = Number(info.dur) || 0;
    tvPosSec = Number(info.pos) || 0;
    const scrub = $("tvScrub");
    const unavailable = tvDurSec <= 0;
    for (const el of document.querySelectorAll("[data-skip],#tvJumpBtn,#tvTabSyncBtn,#tvJumpInput"))
      el.disabled = unavailable;
    $("transportHint").hidden = !unavailable;
    $("transportHint").textContent = info.state === "PLAYING"
      ? "No timeline available for this stream. Seeking is off." : "Waiting for the TV to report a timeline…";
    if (jumpTarget !== null && (Date.now() >= jumpUntil || Math.abs(tvPosSec-jumpTarget)<3)) jumpTarget = null;
    if (tvDurSec > 0) {
      scrub.disabled = false;
      scrub.max = String(Math.floor(tvDurSec));
      $("tvDurLbl").textContent = fmtClock(tvDurSec);
      if (!tvScrubDragging && jumpTarget === null) {
        scrub.value = String(Math.min(Math.floor(tvPosSec), Math.floor(tvDurSec)));
        $("tvPosLbl").textContent = fmtClock(tvPosSec);
      }
    } else {
      scrub.disabled = true;
      $("tvDurLbl").textContent = "--:--";
      if (!tvScrubDragging) $("tvPosLbl").textContent = fmtClock(tvPosSec);
    }

    // Discard stale poll results that started before a more recent interactive command.
    if (pollStarted < lastCmdAt) return;

    const st = String(info.state || "").toUpperCase();
    const isPaused = st === "PAUSED_PLAYBACK";
    const isTrans = st === "TRANSITIONING";
    tvStateKnown = st === "PLAYING" || st === "PAUSED_PLAYBACK";
    $("tvStateLbl").textContent = isPaused ? "Paused" : (isTrans ? "Loading..." : (st === "PLAYING" ? "Playing" : st || "TV"));
    if (jumpTarget !== null) $("tvStateLbl").textContent = "Seeking…";
    $("tvPlayPause").dataset.paused = String(isPaused);
    $("tvPlayPause").textContent = isPaused ? "Play" : "Pause";

    if (typeof info.volume === "number" && info.volume >= 0) {
      tvMuteKnown = true;
      if (!tvVolDragging) {
        $("tvVolSlider").value = String(info.volume);
        $("tvVolVal").textContent = String(info.volume);
      }
      renderMute(info.muted);
    }

    // Update Tab Sync button with latest Chrome video position
    const tabBtn = $("tvTabSyncBtn");
    if (pagePos > 5) {
      tabBtn.textContent = `Tab ${fmtClock(pagePos)}`;
    } else {
      tabBtn.textContent = "Tab time";
    }
  } catch {}
}

function startTvPoll() {
  if (tvPollTimer) return;
  pollTvInfo();
  tvPollTimer = setInterval(pollTvInfo, 1200);
}

$("tvPlayPause").addEventListener("click", async () => {
  const wasPaused = $("tvPlayPause").dataset.paused === "true";
  const wantPaused = !wasPaused;
  const action = tvStateKnown ? (wasPaused ? "play" : "pause") : "toggle";
  lastCmdAt = Date.now();
  // Optimistic update so the button responds immediately; reconcile on response or error.
  if (tvStateKnown) {
    $("tvPlayPause").dataset.paused = String(wantPaused);
    $("tvPlayPause").textContent = wantPaused ? "Play" : "Pause";
    $("tvStateLbl").textContent = wantPaused ? "Paused" : "Playing";
  }
  try {
    const r = await tvCtrl({ action });
    if (r && r.ok) {
      const paused = r.state === "PAUSED_PLAYBACK";
      tvStateKnown = true;
      $("tvPlayPause").dataset.paused = String(paused);
      $("tvPlayPause").textContent = paused ? "Play" : "Pause";
      $("tvStateLbl").textContent = paused ? "Paused" : "Playing";
    }
  } catch {
    if (tvStateKnown) {
      $("tvPlayPause").dataset.paused = String(wasPaused);
      $("tvPlayPause").textContent = wasPaused ? "Play" : "Pause";
      $("tvStateLbl").textContent = wasPaused ? "Paused" : "Playing";
    }
    notify("Could not reach TV", "err");
  }
});

// Combine a burst of taps into one TV request and keep its destination visible.
function queueJump(delta) {
  if (tvDurSec <= 0) return;
  clearTimeout(jumpTimer);
  jumpTarget = Math.round(Math.max(0, Math.min(tvDurSec-2, (jumpTarget ?? tvPosSec)+delta)));
  jumpUntil = Date.now()+3200;
  $("tvPosLbl").textContent = fmtClock(jumpTarget);
  $("tvScrub").value = String(jumpTarget);
  $("tvStateLbl").textContent = "Seeking…";
  jumpTimer = setTimeout(async () => {
    try { await tvCtrl({action:"seek",t:jumpTarget}); }
    catch { jumpTarget = null; notify("The TV could not seek in this stream.", "err"); }
  }, 180);
}
document.querySelectorAll("[data-skip]").forEach(btn =>
  btn.addEventListener("click", () => queueJump(Number(btn.dataset.skip))));

$("tvScrub").addEventListener("input", () => {
  tvScrubDragging = true;
  $("tvPosLbl").textContent = fmtClock($("tvScrub").value);
});
$("tvScrub").addEventListener("change", async () => {
  const target = Number($("tvScrub").value) || 0;
  tvScrubDragging = false;
  try {
    await tvCtrl({ action: "seek", t: String(target) });
  } catch { notify("Seek failed", "err"); }
});

async function jumpToTypedTime() {
  const sec = parseTimestampInput($("tvJumpInput").value);
  if (sec < 0) {
    notify("Enter a time like 12:45 or 1:05:20", "err");
    return;
  }
  try {
    const r = await tvCtrl({ action: "seek", t: String(sec) });
    if (r && r.ok) {
      $("tvJumpInput").value = "";
      $("tvPosLbl").textContent = fmtClock(sec);
      if (tvDurSec > 0) $("tvScrub").value = String(Math.min(sec, Math.floor(tvDurSec)));
    }
  } catch { notify("Seek failed", "err"); }
}
$("tvJumpBtn").addEventListener("click", jumpToTypedTime);
$("tvJumpInput").addEventListener("keydown", (e) => { if (e.key === "Enter") jumpToTypedTime(); });

$("tvTabSyncBtn").addEventListener("click", async () => {
  try {
    const tb = await activeTab();
    const pm = tb && tb.id != null ? await readPageMedia(tb.id) : { t: pagePos };
    const sec = Math.floor(pm.t || pagePos || 0);
    await tvCtrl({ action: "seek", t: String(sec) });
    $("tvPosLbl").textContent = fmtClock(sec);
    if (tvDurSec > 0) $("tvScrub").value = String(Math.min(sec, Math.floor(tvDurSec)));
  } catch { notify("Could not read tab position", "err"); }
});

$("tvVolSlider").addEventListener("input", () => {
  tvVolDragging = true;
  const lvl = Number($("tvVolSlider").value) || 0;
  $("tvVolVal").textContent = String(lvl);
  clearTimeout(tvVolDebounce);
  tvVolDebounce = setTimeout(() => {
    tvCtrl({ action: "volume", level: String(lvl) }).catch(() => {});
  }, 120);
});
$("tvVolSlider").addEventListener("change", () => {
  tvVolDragging = false;
  const lvl = Number($("tvVolSlider").value) || 0;
  clearTimeout(tvVolDebounce);
  tvCtrl({ action: "volume", level: String(lvl) }).catch(() => {});
});
function renderMute(muted) {
  $("tvMuteBtn").setAttribute("aria-pressed", String(muted));
  $("tvMuteBtn").title = muted ? "Unmute TV" : "Mute TV";
  $("tvMuteBtn").setAttribute("aria-label", $("tvMuteBtn").title);
}
$("tvMuteBtn").addEventListener("click", async () => {
  const wasMuted = $("tvMuteBtn").getAttribute("aria-pressed") === "true";
  const wantMuted = !wasMuted;
  lastCmdAt = Date.now();
  if (tvMuteKnown) renderMute(wantMuted);
  try {
    const r = await tvCtrl({ action: "mute", muted: tvMuteKnown ? (wantMuted ? "1" : "0") : "toggle" });
    if (r && r.ok) { tvMuteKnown = true; renderMute(r.muted); }
  } catch {
    if (tvMuteKnown) renderMute(wasMuted);
    notify("Mute failed", "err");
  }
});

async function handleEpisodeSwitch(delta) {
  const es = $("epStatus");
  es.textContent = delta > 0 ? "Switching to next episode..." : "Switching to previous episode...";
  es.hidden = false;
  $("epPrevBtn").disabled = true;
  $("epNextBtn").disabled = true;
  suppressUntil = Date.now() + 22000;
  try {
    const r = await browser.runtime.sendMessage({ cmd: "switchEpisode", delta });
    if (r && r.ok) {
      notify(delta > 0 ? `Playing next: ${r.title || ""}` : `Playing previous: ${r.title || ""}`);
      if (r.title) $("castingTitle").textContent = r.title;
    } else {
      notify((r && r.error) || "Episode switch failed", "err");
    }
  } catch (e) {
    notify("Episode switch failed", "err");
  } finally {
    es.hidden = true;
    $("epPrevBtn").disabled = false;
    $("epNextBtn").disabled = false;
  }
}
$("epPrevBtn").addEventListener("click", () => handleEpisodeSwitch(-1));
$("epNextBtn").addEventListener("click", () => handleEpisodeSwitch(1));

$("autoNextToggle").addEventListener("change", () => {
  browser.runtime.sendMessage({ cmd: "setAutoPlayNext", enabled: $("autoNextToggle").checked }).catch(() => {});
});

// Keyboard shortcuts when popup is open and not typing in an input
document.addEventListener("keydown", (e) => {
  if ($("castingView").hidden) return;
  const tag = (e.target && e.target.tagName || "").toUpperCase();
  if (["INPUT","TEXTAREA","SELECT","BUTTON","SUMMARY"].includes(tag)) return;
  if (e.code === "Space") { e.preventDefault(); $("tvPlayPause").click(); }
  else if (e.key === "ArrowRight") { e.preventDefault(); queueJump(10); }
  else if (e.key === "ArrowLeft") { e.preventDefault(); queueJump(-10); }
  else if (e.key === "m" || e.key === "M") { e.preventDefault(); $("tvMuteBtn").click(); }
});

// boot
localize();
applyModeUI();
initTheme();
startTvPoll();
browser.storage.local.get("autoPlayNext").then((s) => { $("autoNextToggle").checked = !!s.autoPlayNext; }).catch(() => {});
(async () => {
  const st = await browser.storage.local.get(["token"]);
  authToken = st.token || "";
  init();
})();

async function recovery(fields = {}) {
  const tab = await activeTab();
  return call("/recovery", {method:"POST", body:new URLSearchParams({url:tab.url || "", ...fields}).toString()});
}

async function refreshRecovery() {
  const { progress:p, auto, active, events=[] } = await recovery({recent:1});
  if (!p) return;
  $("autoRecover").checked = auto;
  $("resumeSaved").hidden = !p.pos || p.pos >= p.dur - 8 || active;
  $("resumeSaved").textContent = "Reconnect & resume · " + fmtClock(p.pos);
  $("recoveryStatus").textContent = p.pos
    ? (active ? "TV · " : "Saved · ") + fmtClock(p.pos) + " / " + fmtClock(p.dur) + " · retries " + p.retries
    : "No checkpoint for this page.";
  const last = events.at(-1);
  if (last) {
    const buffer = last.queued == null ? "" : " · " + (last.queued/1048576).toFixed(1) + " MB queued";
    $("recoveryStatus").textContent += " Latest event · " + last.event.toLowerCase().replace(/[-_]/g," ") + buffer;
  }
}

let recoveryReady = false;
function setSettingsOpen(open) {
  const panel = $("recoveryPanel");
  const btn = $("settingsBtn");
  if (!panel || !btn) return;
  if (open) setPhonePanelOpen(false);
  panel.hidden = !open;
  btn.classList.toggle("on", open);
  btn.setAttribute("aria-expanded", String(open));
  if (open) refreshRecovery().catch(() => {});
}
$("settingsBtn").addEventListener("click", () => setSettingsOpen($("recoveryPanel").hidden));
$("closeSettings").addEventListener("click", () => setSettingsOpen(false));

async function setupRecovery() {
  await refreshRecovery();
  if (recoveryReady) return;
  recoveryReady = true;
  const lidHelp = $("lidHelp");
  if (lidHelp) {
    const plat = await browser.runtime.getPlatformInfo().catch(() => ({ os: "" }));
    lidHelp.hidden = IS_SERVER_MODE || !["win", "linux", "mac"].includes(plat.os);
    const lt = $("lidHelpText");
    if (lt) {
      if (plat.os === "linux") {
        lt.textContent = "On Linux, the helper automatically inhibits lid-close sleep while casting and for 20 minutes after an unexpected disconnect so you can reconnect from your phone.";
      } else if (plat.os === "mac") {
        lt.textContent = "On macOS, the helper keeps the Mac awake while idle. Keeping the lid closed requires power + clamshell mode or disabling sleep in macOS power settings.";
      } else {
        lt.textContent = "In Windows, search for \"Change what closing the lid does\". Set \"When I close the lid\" to \"Do nothing\" under Plugged in, then save. Keep the laptop plugged in and ventilated.";
      }
    }
  }
  $("syncMode").value = (await browser.storage.local.get("syncMode")).syncMode || "off";
  $("syncMode").onchange = () => browser.storage.local.set({syncMode:$("syncMode").value});
  $("autoRecover").onchange = () => recovery({auto:Number($("autoRecover").checked)}).catch(() => notify("Could not save setting", "err"));
  $("resumeSaved").onclick = async () => {
    const {progress:p} = await recovery();
    if (!p.pos || !selectedId) return notify("Select your TV first.");
    $("customStartTime").value = fmtClock(Math.max(0, p.pos - 3));
    await castCurrentTab();
  };
  $("clearSaved").onclick = async () => {
    await recovery({clear:1});
    await refreshRecovery();
  };
  $("exportLog").onclick = async () => {
    const {events} = await recovery({events:1});
    if (!events) return notify("Event history unavailable", "err");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([JSON.stringify(events,null,2)], {type:"application/json"}));
    a.download = "cast-events.json";
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  };
  setInterval(() => {
    if (!$("recoveryPanel").hidden) refreshRecovery().catch(() => {});
  }, 3000);
}

// ---- Phone Remote QR Handoff & One-Click Reconnect ----
let phoneInfo = null;

function phoneBaseUrl(info) {
  if (!info) return "";
  if (IS_SERVER_MODE && SERVER_CONFIG.valid && CONTROL) return CONTROL + "/remote";
  if (info.lan_url) return info.lan_url;
  return CONTROL + "/remote";
}

function phonePairUrl(info) {
  const base = phoneBaseUrl(info);
  if (!base) return "";
  return info.token ? `${base}#pair=${encodeURIComponent(info.token)}` : base;
}

function formatPin(pin) {
  const s = String(pin || "").trim();
  return s.length === 6 ? `${s.slice(0, 3)} ${s.slice(3)}` : (s || "------");
}

function awakeSummary(awake) {
  if (!awake) return { text: "", ok: false };
  if (awake.active && awake.lid_protected) {
    return { text: "Lid-close stay-awake active", ok: true };
  }
  if (awake.active) {
    return {
      text: awake.platform === "windows"
        ? "Awake while open (set Windows lid to Do nothing)"
        : "Laptop staying awake while casting",
      ok: true,
    };
  }
  if (awake.platform === "linux") {
    return { text: "Lid-close stay-awake arms automatically when casting", ok: false };
  }
  return { text: "Keep laptop awake when closing the lid", ok: false };
}

function renderPhonePanel() {
  if (!phoneInfo || !phoneInfo.enabled) {
    $("phoneBtn").hidden = true;
    $("phonePanel").hidden = true;
    return;
  }
  $("phoneBtn").hidden = false;
  const base = phoneBaseUrl(phoneInfo);
  const pairUrl = phonePairUrl(phoneInfo);
  const shortUrl = base.replace(/^https?:\/\//, "");
  $("phoneUrlText").textContent = shortUrl;
  $("phonePin").textContent = formatPin(phoneInfo.pin);
  const aw = awakeSummary(phoneInfo.awake);
  const awEl = $("phoneAwakeNote");
  awEl.textContent = aw.text;
  awEl.classList.toggle("ok", aw.ok);
  if (typeof LanCastQR !== "undefined" && pairUrl) {
    try {
      const svgStr = LanCastQR.renderSvg(pairUrl, 3);
      const doc = new DOMParser().parseFromString(svgStr, "image/svg+xml");
      $("phoneQr").replaceChildren(document.importNode(doc.documentElement, true));
    } catch {}
  }
}

async function loadPhoneInfo() {
  try {
    const res = await call("/remote/info", { timeoutMs: 3000 });
    if (res && res.ok) {
      phoneInfo = res;
      renderPhonePanel();
    }
  } catch {}
}

function updatePhoneAndLastCast(s) {
  if (phoneInfo && s && s.awake) {
    phoneInfo.awake = s.awake;
    const aw = awakeSummary(s.awake);
    const awEl = $("phoneAwakeNote");
    if (awEl) {
      awEl.textContent = aw.text;
      awEl.classList.toggle("ok", aw.ok);
    }
  }
  const btn = $("resumeLastCast");
  if (!btn) return;
  const lc = s && s.last_cast;
  const showLast = !!(lc && lc.available && !s.casting && $("resumeSaved").hidden);
  btn.hidden = !showLast;
  if (showLast) {
    const t = lc.pos > 5 ? ` · ${fmtClock(Math.max(0, lc.pos - 3))}` : "";
    const shortTitle = (lc.title || "last video").slice(0, 26);
    btn.textContent = `Reconnect ${shortTitle}${t}`;
  }
}

function setPhonePanelOpen(open) {
  if (open) setSettingsOpen(false);
  $("phonePanel").hidden = !open;
  $("phoneBtn").classList.toggle("on", open);
  $("phoneBtn").setAttribute("aria-expanded", String(open));
  if (open) loadPhoneInfo().catch(() => {});
}

$("phoneBtn").addEventListener("click", () => setPhonePanelOpen($("phonePanel").hidden));
$("phoneCloseBtn").addEventListener("click", () => setPhonePanelOpen(false));

$("phoneCopyBtn").addEventListener("click", async () => {
  const url = phonePairUrl(phoneInfo);
  if (!url) return;
  try {
    await navigator.clipboard.writeText(url);
    notify("Phone remote link copied");
  } catch {
    notify("Could not copy to clipboard", "err");
  }
});

$("phoneOpenBtn").addEventListener("click", () => {
  const url = phonePairUrl(phoneInfo);
  if (url) browser.tabs.create({ url });
});

$("phoneResetBtn").addEventListener("click", async () => {
  $("phoneResetBtn").disabled = true;
  try {
    const res = await call("/remote/reset-token", { method: "POST", body: "" });
    if (res && res.ok) {
      phoneInfo = res;
      renderPhonePanel();
      notify("Phone pairing link reset. Scan the new QR code.");
    }
  } catch {
    notify("Could not reset phone pairing", "err");
  } finally {
    $("phoneResetBtn").disabled = false;
  }
});

async function triggerRemoteReconnect(btn) {
  if (btn) btn.disabled = true;
  suppressUntil = Date.now() + 14000;
  try {
    const r = await call("/remote/reconnect", { method: "POST", body: "", timeoutMs: 15000 });
    if (r && r.ok) {
      notify(r.pos > 3 ? `Reconnecting at ${fmtClock(r.pos)}…` : "Reconnecting to TV…");
      showCasting(r.name || r.device || "", r.title || "", "", "best");
    } else {
      notify((r && r.error) || "Could not reconnect", "err");
    }
  } catch {
    notify("Could not reach helper to reconnect", "err");
  } finally {
    if (btn) btn.disabled = false;
  }
}

$("tvReconnectBtn").addEventListener("click", () => triggerRemoteReconnect($("tvReconnectBtn")));
$("resumeLastCast").addEventListener("click", () => triggerRemoteReconnect($("resumeLastCast")));

// ---- Subtitles (inline at bottom, auto-selected on new casts, autosaved on active TV) ----
let subtitleChoices = [];
let subtitleTab = null;
let subtitleScan = 0;
let subtitleScanReady = null;
let savedSubtitles = null;
let savedSubKind = "dlna";
let userPickedTrack = false;
let subSaveTimer = null;
let subSaveInFlight = false;
let subSavePending = null;
let lastAppliedSig = "";
let subProgressTimer = null;

function setSubProgress(text = "", clearAfterMs = 0) {
  clearTimeout(subProgressTimer);
  const el = $("subProgress");
  if (!el) return;
  el.textContent = text;
  if (text && clearAfterMs > 0) {
    subProgressTimer = setTimeout(() => { if (el.textContent === text) el.textContent = ""; }, clearAfterMs);
  }
}

function selectedSavedTrack() {
  const value = $("tracks").value;
  return value.startsWith("saved:") ? Number(value.slice(6)) : -1;
}

function isCastSubtitleTarget() {
  if (!$("castingView").hidden) return savedSubKind === "cast";
  const cur = selectedId && deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
  return cur?.kind === "cast";
}

function currentSubtitleSig() {
  const val = $("tracks").value;
  const mode = isCastSubtitleTarget() ? "native" : $("subtitleMode").value;
  const size = $("subtitleSize").value;
  const delay = Math.round((Number($("offset").value) || 0) * 1000);
  return JSON.stringify({ val, mode, size, delay });
}

function setSubtitleView(casting) {
  clearTimeout(subSaveTimer);
  subSaveTimer = null;
  subSavePending = null;
  userPickedTrack = false;
  lastAppliedSig = "";
  $("phoneTracks").hidden = casting;
  $("subtitleFile").value = "";
  $("subStatus").textContent = "";
  setSubProgress("");
  $("tracks").replaceChildren(new Option("Off", "-1"));
  if (!casting) {
    $("offset").value = "0";
    $("subtitleMode").value = "burn";
    $("subtitleSize").value = "medium";
    savedSubtitles = null;
  }
  subtitleChoices = [];
  syncSubtitleControls();
  subtitleScanReady = refreshSubtitles().catch(() => {
    $("subStatus").textContent = "Could not load subtitles. Scan again.";
  });
}

function syncSubtitleControls() {
  const val = $("tracks").value;
  const active = val !== "-1";
  const isCast = isCastSubtitleTarget();
  $("subControls").hidden = !active;
  $("subModeWrap").hidden = isCast;
  $("subSizeWrap").hidden = isCast || $("subtitleMode").value !== "burn";
  const file = $("subtitleFile").files[0];
  for (const box of $("extraTracks").querySelectorAll("input")) {
    box.parentElement.hidden = !file && box.value === val;
  }
}

function setLocalFileOption(file) {
  const menu = $("tracks");
  let opt = menu.querySelector('option[value="file"]');
  if (file) {
    if (!opt) {
      opt = new Option(file.name + " · file", "file");
      menu.add(opt, 1);
    } else {
      opt.text = file.name + " · file";
    }
    menu.value = "file";
  } else if (opt) {
    opt.remove();
  }
}

async function postSubtitleApply(payload, allowNativeFallback) {
  try {
    const res = await browser.runtime.sendMessage({ cmd: "applySubtitles", payload, allowNativeFallback });
    if (res && typeof res === "object" && "ok" in res) return res;
  } catch {}
  const first = await call("/remote/subtitles", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    timeoutMs: 45000,
  });
  if (!first.ok && allowNativeFallback && payload?.subtitles?.mode === "burn" &&
      Subtitles.isBurnUnsupportedError(first.error)) {
    const retryPayload = { ...payload, subtitles: { ...payload.subtitles, mode: "native" } };
    const retry = await call("/remote/subtitles", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(retryPayload),
      timeoutMs: 45000,
    });
    return { ...retry, fallbackNative: !!retry.ok, fallbackReason: first.error };
  }
  return first;
}

function scheduleSubtitleSave(delayMs = 0, opts = {}) {
  if ($("castingView").hidden || !savedSubtitles) return;
  clearTimeout(subSaveTimer);
  subSaveTimer = null;
  if (delayMs > 0) {
    subSaveTimer = setTimeout(() => {
      subSaveTimer = null;
      saveActiveSubtitles(opts);
    }, delayMs);
  } else {
    saveActiveSubtitles(opts);
  }
}

async function saveActiveSubtitles({ file = null, explicitMode = false } = {}) {
  if ($("castingView").hidden || !savedSubtitles) return;
  if (subSaveInFlight) {
    subSavePending = { file: file || subSavePending?.file || null, explicitMode: explicitMode || !!subSavePending?.explicitMode };
    return;
  }
  if (!$("offset").checkValidity()) {
    $("subStatus").textContent = "Enter a delay within one hour.";
    return;
  }
  const val = $("tracks").value;
  const choice = !file && !val.startsWith("saved:") && val !== "-1" && val !== "file" ? subtitleChoices[Number(val)] : null;
  const sig = currentSubtitleSig();
  if (!file && !choice && sig === lastAppliedSig) return;

  subSaveInFlight = true;
  $("subStatus").textContent = "";
  setSubProgress("Saving…");
  try {
    const delay = Math.round((Number($("offset").value) || 0) * 1000);
    const mode = isCastSubtitleTarget() ? "native" : $("subtitleMode").value;
    const size = $("subtitleSize").value;
    const catalog = {
      ...savedSubtitles,
      tracks: savedSubtitles.tracks.map(t => ({ ...t })),
      selected: selectedSavedTrack(),
      mode,
      size,
    };
    if (choice || file) {
      const added = await Subtitles.collect(subtitleTab, { choice, file, delay, mode, size });
      if (!added || !added.tracks.length) throw new Error("Could not read subtitle track.");
      catalog.selected = catalog.tracks.push(added.tracks[0]) - 1;
    } else if (catalog.selected >= 0 && catalog.tracks[catalog.selected]) {
      catalog.tracks[catalog.selected] = { ...catalog.tracks[catalog.selected], delay };
    }
    const allowNativeFallback = !explicitMode && mode === "burn";
    const result = await postSubtitleApply({ action: "apply", subtitles: catalog }, allowNativeFallback);
    if (!result || !result.ok) {
      const errMsg = (result && result.error) || "Could not apply subtitles.";
      if (explicitMode && mode === "burn" && Subtitles.isBurnUnsupportedError(errMsg)) {
        $("subtitleMode").value = savedSubtitles.mode || "native";
        syncSubtitleControls();
      }
      if (result && result.status === 409) {
        $("subStatus").textContent = errMsg;
        setSubProgress("");
        await refreshSubtitles().catch(() => {});
        return;
      }
      throw new Error(errMsg);
    }
    const finalMode = result.fallbackNative ? "native" : mode;
    const newRevision = result.revision || savedSubtitles.revision;
    savedSubtitles = { ...catalog, mode: finalMode, revision: newRevision };
    if (file) $("subtitleFile").value = "";
    if (result.fallbackNative) {
      $("subtitleMode").value = "native";
      $("subStatus").textContent = "Using TV native subtitles (burn-in unavailable for this video).";
    }
    // Update the track selector so a newly uploaded/detected track now points at saved:N
    if (choice || file) {
      const menu = $("tracks");
      const savedIdx = catalog.selected;
      const opt = new Option(catalog.tracks[savedIdx].label, "saved:" + savedIdx);
      const firstDetected = Array.from(menu.options).findIndex(o => !o.value.startsWith("saved:") && o.value !== "-1");
      if (firstDetected >= 0) menu.add(opt, firstDetected);
      else menu.add(opt);
      setLocalFileOption(null);
      menu.value = "saved:" + savedIdx;
    }
    syncSubtitleControls();
    lastAppliedSig = currentSubtitleSig();
    setSubProgress("Saved", 2500);
  } catch (e) {
    setSubProgress("");
    $("subStatus").textContent = (e && e.message) || "Could not apply subtitles.";
  } finally {
    subSaveInFlight = false;
    if (subSavePending) {
      const next = subSavePending;
      subSavePending = null;
      saveActiveSubtitles(next);
    }
  }
}

async function refreshSubtitles(manifests = false) {
  const gen = ++subtitleScan;
  const casting = !$("castingView").hidden;
  if (manifests) setSubProgress("Scanning…");
  const saved = casting ? await call("/remote/subtitles") : null;
  if (casting && !saved?.subtitles) throw new Error("Subtitle controls unavailable.");
  const tab = await activeTab();
  const prefs = await browser.storage.local.get(["captionLang", "shareSubtitles", "subtitleSize"]);
  const menu = $("tracks");
  const prevValue = menu.value;
  const prevChoice = !prevValue.startsWith("saved:") && prevValue !== "-1" && prevValue !== "file"
    ? subtitleChoices[Number(prevValue)] : null;
  const checked = casting ? [] : extraTracks();
  const detected = await browser.runtime.sendMessage({ cmd: "getDetected", tabId: tab.id }).catch(() => null);
  const downloads = new Set(detected?.subtitles || []);
  const items = await Subtitles.scan(tab.id, false, null, downloads);
  function add(item) {
    if (!items.some(t => t.src && t.src === item.src)) items.push(item);
  }
  if (manifests) {
    const sources = (detected?.sources || []).filter(t => t.type === "hls" || t.type === "dash");
    sources.sort((a, b) => Number(/master|manifest|index/i.test(b.url)) - Number(/master|manifest|index/i.test(a.url)));
    const tracks = await Promise.all(sources.slice(0, 5).map(async s => {
      try { return Subtitles.manifestTracks(await Subtitles.fetchText(s.url), s.url); }
      catch { return []; }
    }));
    tracks.flat().forEach(add);
  }
  Subtitles.downloadItems(downloads, items).forEach(add);
  if (gen !== subtitleScan) return;
  if (manifests) setSubProgress("");
  if (subtitleTab == null) $("shareSubs").checked = !!prefs.shareSubtitles;
  subtitleTab = tab.id;
  subtitleChoices = items;
  menu.replaceChildren(new Option("Off", "-1"));
  $("extraTracks").replaceChildren();

  if (casting) {
    savedSubtitles = saved.subtitles;
    savedSubKind = saved.kind || "dlna";
    savedSubtitles.tracks.forEach((track, index) => {
      menu.add(new Option(track.label, "saved:" + index));
    });
    const index = savedSubtitles.selected;
    menu.value = index < 0 ? "-1" : "saved:" + index;
    $("offset").value = String((savedSubtitles.tracks[index]?.delay || 0) / 1000);
    $("subtitleMode").value = savedSubtitles.mode || Subtitles.defaultMode(savedSubKind);
    $("subtitleSize").value = savedSubtitles.size || "medium";
  }

  items.forEach((t, i) => {
    const source = t.movy ? "Movy" : t.frameId != null ? (t.loaded ? "loaded" : "player") : t.hls ? "playlist" : "file";
    const option = new Option(t.label + " · " + source, String(i));
    menu.add(option);
    if (casting) return;
    const row = document.createElement("label");
    row.className = "toggle-row";
    const lbl = document.createElement("span");
    lbl.textContent = option.text;
    const box = document.createElement("input");
    box.type = "checkbox";
    box.setAttribute("role", "switch");
    box.value = String(i);
    box.checked = checked.some(c => c.label === t.label && c.src === t.src);
    row.append(lbl, box);
    $("extraTracks").append(row);
  });

  if (!casting) {
    const localFile = $("subtitleFile").files[0];
    if (localFile) {
      setLocalFileOption(localFile);
    } else if (userPickedTrack) {
      if (prevChoice) {
        const idx = items.findIndex(t => t.src === prevChoice.src && t.label === prevChoice.label);
        menu.value = idx >= 0 ? String(idx) : "-1";
      } else {
        menu.value = "-1";
      }
    } else {
      const auto = Subtitles.pickDefault(items, prefs.captionLang || "");
      menu.value = auto ? String(items.indexOf(auto)) : "-1";
    }
    $("subtitleMode").value = Subtitles.defaultMode(isCastSubtitleTarget() ? "cast" : "dlna");
    $("subtitleSize").value = ["small", "medium", "large"].includes(prefs.subtitleSize) ? prefs.subtitleSize : "medium";
  } else {
    lastAppliedSig = currentSubtitleSig();
  }

  if (manifests && !items.length && (!casting || !savedSubtitles?.tracks?.length)) {
    $("subStatus").textContent = /^https:\/\/(www\.)?movy\.sc\//i.test(tab.url)
      ? "No Movy captions found. Toggle captions in Movy and scan again."
      : "No captions found. Enable them in the player or add a file.";
  } else if (!subSaveInFlight) {
    $("subStatus").textContent = "";
  }
  syncSubtitleControls();
}

function extraTracks() {
  return Array.from($("extraTracks").querySelectorAll("input:checked"), box => subtitleChoices[Number(box.value)]).filter(Boolean);
}

function stepOffset(delta) {
  const cur = Number($("offset").value);
  const next = Math.max(-3600, Math.min(3600, Math.round(((Number.isFinite(cur) ? cur : 0) + delta) * 1000) / 1000));
  $("offset").value = String(next);
  if (!$("castingView").hidden) scheduleSubtitleSave(850, { explicitMode: false });
}

$("scanSubs").onclick = async () => {
  $("scanSubs").disabled = true;
  try { await refreshSubtitles(true); }
  catch {
    setSubProgress("");
    $("subStatus").textContent = "Could not read the player. Try adding a file.";
  }
  finally { $("scanSubs").disabled = false; }
};

$("addSubFile").onclick = () => $("subtitleFile").click();

$("subtitleFile").onchange = () => {
  const file = $("subtitleFile").files[0];
  if (!file) return;
  userPickedTrack = true;
  if (!$("castingView").hidden) {
    if (savedSubtitles && savedSubtitles.selected < 0 && !isCastSubtitleTarget()) {
      $("subtitleMode").value = "burn";
      $("subtitleSize").value = "medium";
    }
    syncSubtitleControls();
    scheduleSubtitleSave(0, { file, explicitMode: false });
  } else {
    setLocalFileOption(file);
    syncSubtitleControls();
  }
};

$("tracks").onchange = () => {
  userPickedTrack = true;
  if ($("tracks").value !== "file") {
    $("subtitleFile").value = "";
    setLocalFileOption(null);
  }
  const choice = !($("tracks").value.startsWith("saved:")) && $("tracks").value !== "-1"
    ? subtitleChoices[Number($("tracks").value)] : null;
  if (!$("castingView").hidden && savedSubtitles) {
    const savedIdx = selectedSavedTrack();
    $("offset").value = String(savedIdx >= 0 ? (savedSubtitles.tracks[savedIdx]?.delay || 0) / 1000 : 0);
    if (savedSubtitles.selected < 0 && $("tracks").value !== "-1" && !isCastSubtitleTarget()) {
      $("subtitleMode").value = "burn";
      $("subtitleSize").value = "medium";
    }
    syncSubtitleControls();
    scheduleSubtitleSave(0, { explicitMode: false });
  } else {
    browser.storage.local.set({ captionLang: choice?.frameId != null ? choice.label : "" });
    syncSubtitleControls();
  }
};

$("subtitleMode").onchange = () => {
  syncSubtitleControls();
  if (!$("castingView").hidden) scheduleSubtitleSave(0, { explicitMode: true });
};

$("subtitleSize").onchange = () => {
  browser.storage.local.set({ subtitleSize: $("subtitleSize").value }).catch(() => {});
  syncSubtitleControls();
  if (!$("castingView").hidden) scheduleSubtitleSave(0, { explicitMode: false });
};

$("earlier").onclick = () => stepOffset(-0.5);
$("later").onclick = () => stepOffset(0.5);
$("offset").oninput = () => {
  if (!$("castingView").hidden) scheduleSubtitleSave(900, { explicitMode: false });
};
$("offset").onchange = () => {
  if (!$("castingView").hidden && subSaveTimer) scheduleSubtitleSave(100, { explicitMode: false });
};
$("shareSubs").onchange = () => browser.storage.local.set({ shareSubtitles: $("shareSubs").checked });

window.addEventListener("pagehide", () => {
  if (subSaveTimer && !$("castingView").hidden && savedSubtitles && $("offset").checkValidity()) {
    clearTimeout(subSaveTimer);
    subSaveTimer = null;
    const savedIdx = selectedSavedTrack();
    if (savedIdx >= 0 && currentSubtitleSig() !== lastAppliedSig) {
      const delay = Math.round((Number($("offset").value) || 0) * 1000);
      const mode = isCastSubtitleTarget() ? "native" : $("subtitleMode").value;
      const size = $("subtitleSize").value;
      const tracks = savedSubtitles.tracks.map((t, i) => i === savedIdx ? { ...t, delay } : { ...t });
      browser.runtime.sendMessage({
        cmd: "applySubtitles",
        payload: { action: "apply", subtitles: { ...savedSubtitles, tracks, selected: savedIdx, mode, size } },
        allowNativeFallback: mode === "burn",
      }).catch(() => {});
    }
  }
});

async function selectedSubtitles(tabId, supplied, kind) {
  if (!supplied && subtitleScanReady) {
    await Promise.race([subtitleScanReady, new Promise(resolve => setTimeout(resolve, 2500))]).catch(() => {});
  }
  const file = $("subtitleFile").files[0];
  const fromTab = !supplied && subtitleTab === tabId;
  const val = $("tracks").value;
  const choice = fromTab && !file && val !== "-1" && val !== "file" ? subtitleChoices[Number(val)] : null;
  const share = fromTab && $("shareSubs").checked;
  const extras = fromTab ? extraTracks().filter(t => file || t !== choice) : [];
  if (!choice && !file && !share && !extras.length) return null;
  if (!$("offset").checkValidity()) throw new Error("Enter a delay within one hour.");
  return Subtitles.collect(tabId, {
    choice,
    file,
    share,
    extras,
    delay: Math.round((Number($("offset").value) || 0) * 1000),
    mode: kind === "cast" ? "native" : $("subtitleMode").value,
    size: $("subtitleSize").value,
  });
}
