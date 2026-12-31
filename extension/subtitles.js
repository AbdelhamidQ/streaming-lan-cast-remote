// Shared by the popup and episode navigation. URLs stay in the browser.
// Only the chosen file and readable cue text go to the paired helper.
const Subtitles = (() => {
  const maxBytes = 2 * 1024 * 1024;
  const bytes = text => new TextEncoder().encode(text).length;

  // Movy's subtitle providers also serve plain text at extensionless URLs.
  // Their search responses contain a list of results, not a timed track.
  const filePattern = /\.(srt|vtt|ass|ssa)(?:[?#]|$)|^https:\/\/(?:subtitles\.vidy\.st|dl\.opensubtitles\.org)\/(?!search(?:[/?#]|$))[^?#/]/i;
  function isFile(url, type) {
    return filePattern.test(url) ||
      /^(text\/(vtt|srt)|application\/(srt|x-subrip|x-ssa|x-ass))(?:;|$)/i.test(type);
  }

  // This function is serialized into the isolated world of each permitted frame.
  async function frameTracks(wanted, read, pattern) {
    const found = [];
    let remaining = 1200000;
    for (const [i, video] of Array.from(document.querySelectorAll("video")).entries()) {
      for (const [j, t] of Array.from(video.textTracks).entries()) {
        if (!["subtitles", "captions"].includes(t.kind) || found.length >= 32) continue;
        const el = Array.from(video.querySelectorAll("track")).find(node => node.track === t);
        const label = (t.label || t.language || "Track " + (j + 1)).slice(0, 80);
        const src = el?.src || "";
        const selected = wanted && wanted.i === i && wanted.j === j && wanted.label === label && wanted.src === src;
        const item = {i, j, label, src, loaded: !!t.cues?.length, showing: t.mode === "showing"};
        if (!read) { found.push(item); continue; }
        if (!selected && (!item.loaded || !remaining)) continue;
        const enable = selected && t.mode === "disabled";
        try {
          if (enable) t.mode = "hidden";
          if (selected) {
            for (let n = 0; n < 30 && !t.cues?.length && el?.readyState !== 3; n++) {
              await new Promise(resolve => setTimeout(resolve, 100));
            }
          }
          if (!t.cues?.length || t.cues.length > 15000) continue;
          const cues = [];
          let length = 0;
          for (const cue of Array.from(t.cues)) {
            const start = Math.round(cue.startTime * 1000), end = Math.round(cue.endTime * 1000);
            const text = (cue.text || "").replace(/<[^<>\n]{1,256}>/g, "").trim();
            if (!(start >= 0 && end > start && end <= 360000000) || !text || text.length > 4096) continue;
            length += text.length + 32;
            if (length > (selected ? 2097152 : remaining)) break;
            cues.push([start, end, text]);
          }
          if (cues.length && length <= (selected ? 2097152 : remaining)) {
            found.push({...item, cues});
            remaining = Math.max(0, remaining - length);
          }
        } finally {
          if (enable && t.mode === "hidden") t.mode = "disabled";
        }
      }
    }
    // Recover downloads made before the extension was reloaded. These are
    // choices only, never automatic uploads or part of "share loaded".
    const files = [];
    if (!read && typeof performance !== "undefined") {
      const match = new RegExp(pattern, "i");
      for (const {name,initiatorType} of performance.getEntriesByType("resource").reverse()) {
        if (!["fetch","xmlhttprequest","track"].includes(initiatorType)) continue;
        if (name.length <= 8192 && /^https?:/i.test(name) && match.test(name) && !files.includes(name)) files.push(name);
        if (files.length === 24) break;
      }
    }
    return {found,files,movy:typeof location !== "undefined" && /^(www\.)?movy\.sc$/.test(location.hostname)};
  }

  // Movy's desktop player draws a .vp-cue overlay, even for full SRT files.
  // Its caption component keeps the selected subtitle and a timed array in
  // React hooks. Read only that component's data under the player, including
  // between lines when the overlay element is absent. No page code is called.
  function movyTrack(read) {
    if (!/^(www\.)?movy\.sc$/.test(location.hostname)) return null;
    const shell = document.getElementById("vp-shell");
    if (!shell?.querySelector("video")) return null;
    let node = shell[Object.keys(shell).find(k => k.startsWith("__reactFiber$"))];
    if (!node) return null;
    // React keeps both the previous and current trees on the same DOM node.
    let root = node;
    for (let depth = 0; root.return && depth < 300; depth++) root = root.return;
    if (root.stateNode?.current === root.alternate && node.alternate) node = node.alternate;
    const stack = [node.child];
    for (let n = 0; stack.length && n < 3000; n++) {
      const fiber = stack.pop();
      if (!fiber) continue;
      if (fiber.sibling) stack.push(fiber.sibling);
      if (fiber.child) stack.push(fiber.child);
      let selected, entries;
      let hook = fiber.memoizedState;
      for (let j = 0; hook && j < 100; j++, hook = hook.next) {
        const state = hook.memoizedState;
        if (state?.subtitleSelected?.url && state.subtitleSettings) selected = state.subtitleSelected;
        const rows = state?.deps?.[0] ?? state?.data;
        if (Array.isArray(rows) && rows.length <= 15000 && typeof rows[0]?.from === "number" &&
            typeof rows[0]?.to === "number" && typeof rows[0]?.text === "string") entries = rows;
      }
      if (!selected || !entries || typeof selected.url !== "string" || selected.url.length > 8192) continue;
      const label = String(selected.language || selected.lang || "Movy captions").slice(0,80);
      const item = {label,src:selected.url,loaded:true,movy:true};
      if (!read) return item;
      const cues = [];
      let length = 0;
      for (const row of entries) {
        const start = Math.round(row.from), end = Math.round(row.to);
        if (!(start >= 0 && end > start && end <= 360000000) || typeof row.text !== "string") continue;
        const text = row.text.replace(/<br\s*\/?>/gi,"\n").replace(/<[^<>\n]{1,256}>/g,"").trim();
        if (!text || text.length > 4096 || text.includes("\0")) continue;
        length += text.length + 32;
        if (length > 2097152) return null;
        cues.push([start,end,text]);
      }
      return cues.length ? {...item,cues} : null;
    }
    return null;
  }

  async function scan(tabId, read = false, choice = null, downloads = new Set()) {
    const target = choice ? {tabId, frameIds:[choice.frameId]} : {tabId, allFrames:true};
    const frames = await browser.scripting.executeScript({target, func:frameTracks, args:[choice,read,filePattern.source]}).catch(() => []);
    const tracks = [];
    for (const {frameId,result} of frames) {
      if (!result) continue;
      result.files.forEach(url => downloads.add(url));
      tracks.push(...result.found.map(t => ({...t,frameId})));
      if (result.movy && (!choice || choice.movy)) {
        const [page] = await browser.scripting.executeScript({
          target:{tabId,frameIds:[frameId]},world:"MAIN",func:movyTrack,args:[read]
        }).catch(() => []);
        const t = page?.result;
        if (t && typeof t.label === "string" && typeof t.src === "string" && (!read || Array.isArray(t.cues))) {
          tracks.unshift({frameId,label:t.label,src:t.src,movy:true,loaded:true,...(read ? {cues:t.cues} : {})});
        }
      }
    }
    return tracks;
  }

  async function fetchText(url, limit = maxBytes) {
    const u = new URL(url);
    if (!/^https?:$/.test(u.protocol) || u.username || u.password) throw new Error("Unsupported subtitle address.");
    const ac = new AbortController();
    const timer = setTimeout(() => ac.abort(), 8000);
    try {
      const r = await fetch(url, {credentials:"omit", referrerPolicy:"no-referrer", signal:ac.signal});
      if (!r.ok || !r.body) throw new Error("Subtitle unavailable. Enable it in the player or add a file.");
      const reader = r.body.getReader(), decoder = new TextDecoder("utf-8", {fatal:true});
      let text = "", total = 0;
      while (true) {
        const {value,done} = await reader.read();
        if (done) return text + decoder.decode();
        total += value.byteLength;
        if (total > limit) { ac.abort(); throw new Error("Subtitle file too large."); }
        text += decoder.decode(value, {stream:true});
      }
    } finally { clearTimeout(timer); }
  }

  // Only inspect manifests on an explicit scan. Ignore embedded bitmap/fMP4 tracks.
  function manifestTracks(text, base) {
    const out = [];
    if (text.trimStart().startsWith("#EXTM3U")) {
      for (const line of text.split(/\r?\n/)) {
        if (!line.startsWith("#EXT-X-MEDIA:") || !/\bTYPE=SUBTITLES\b/.test(line)) continue;
        const attr = name => line.match(new RegExp('(?:[:,])' + name + '="([^"]+)"'))?.[1];
        if (attr("URI")) out.push({label:attr("NAME") || attr("LANGUAGE") || "HLS", src:new URL(attr("URI"),base).href, hls:true});
      }
    } else if (typeof DOMParser !== "undefined" && !text.includes("<!DOCTYPE")) {
      const doc = new DOMParser().parseFromString(text, "application/xml");
      for (const group of doc.querySelectorAll("AdaptationSet")) {
        for (const rep of group.querySelectorAll("Representation")) {
          if (group.querySelector("SegmentTemplate, SegmentList, ContentProtection")) continue;
          let url = base;
          for (const el of [doc.documentElement,group.parentNode,group,rep]) {
            const part = el.querySelector(":scope > BaseURL")?.textContent.trim();
            if (part) url = new URL(part,url).href;
          }
          if (url !== base && isFile(url,rep.getAttribute("mimeType") || group.getAttribute("mimeType") || "")) {
            out.push({label:group.getAttribute("lang") || "DASH", src:url});
          }
        }
      }
    }
    return out;
  }

  async function readSource(choice) {
    const text = await fetchText(choice.src);
    if (!choice.hls || !text.trimStart().startsWith("#EXTM3U")) return text;
    const urls = text.split(/\r?\n/).map(x => x.trim()).filter(x => x && !x.startsWith("#"));
    if (!text.includes("#EXT-X-ENDLIST") || /#EXT-X-(KEY|MAP|DISCONTINUITY|BYTERANGE)/.test(text) || urls.length > 300) {
      throw new Error("This subtitle playlist needs the player. Enable it there or add a file.");
    }
    // A WebVTT cue can span segments. De-duplicate repeated cues and align
    // local timestamps with the first segment's MPEG-TS timeline.
    const cues = new Set();
    let origin = null, total = 0;
    const ms = t => Math.round(t.split(":").reduce((n,x) => n*60+Number(x),0)*1000);
    const stamp = t => new Date(Math.max(0,t)).toISOString().slice(11,23);
    for (let i=0; i<urls.length; i+=5) {
      const parts = await Promise.all(urls.slice(i,i+5).map(u => fetchText(new URL(u,choice.src).href, 262144)));
      for (const part of parts) {
        total += bytes(part);
        if (total > maxBytes || !part.startsWith("WEBVTT")) throw new Error("Unsupported subtitle segments.");
        const map = part.match(/^X-TIMESTAMP-MAP=(.*)/m)?.[1];
        const ticks = Number(map?.match(/MPEGTS:(\d+)/)?.[1]);
        const local = map?.match(/LOCAL:([\d:.]+)/)?.[1];
        if (map && (!local || !Number.isFinite(ticks))) throw new Error("Invalid WebVTT timing.");
        if (map && origin === null) origin = ticks - ms(local)*90;
        const shift = map ? Math.round((ticks-origin)/90) - ms(local) : 0;
        for (const block of part.replace(/\r/g,"").split(/\n[ \t]*\n/)) {
          const match = block.match(/^([\d:.]+)\s+-->\s+([\d:.]+)[^\n]*\n([\s\S]+)/m);
          if (match) cues.add(stamp(ms(match[1])+shift)+" --> "+stamp(ms(match[2])+shift)+"\n"+match[3].trim());
        }
      }
    }
    return [...cues].join("\n\n");
  }

  function defaultMode(kind) {
    return kind === "cast" ? "native" : "burn";
  }

  function isBurnUnsupportedError(msg) {
    return /^Burn-in needs\b/i.test(String(msg || ""));
  }

  // Auto-select priority: active Movy caption > showing native track > latest
  // detected subtitle file > preferred label > first loaded > first available.
  function pickDefault(items, preferred = "") {
    if (!Array.isArray(items) || !items.length) return null;
    const pref = String(preferred || "");
    const match = list => (pref && list.find(t => t.label === pref)) || list[0] || null;
    const movy = items.filter(t => t.movy);
    if (movy.length) return match(movy);
    const showing = items.filter(t => t.showing);
    if (showing.length) return match(showing);
    const downloaded = items.filter(t => t.downloaded);
    if (downloaded.length) return downloaded[0];
    if (pref) {
      const byPref = items.find(t => t.label === pref);
      if (byPref) return byPref;
    }
    const loaded = items.filter(t => t.frameId != null && t.loaded);
    if (loaded.length) return loaded[0];
    return items[0];
  }

  function downloadItems(downloads, existing = []) {
    const out = [];
    const seen = new Set(existing.map(t => t.src).filter(Boolean));
    let count = existing.length;
    for (const src of downloads || []) {
      if (!src || seen.has(src)) continue;
      let u;
      try { u = new URL(src); } catch { continue; }
      seen.add(src);
      count++;
      const lang = u.searchParams.get("lang") || u.searchParams.get("language");
      const filename = u.pathname.split("/").pop();
      const provider = ["subtitles.vidy.st", "dl.opensubtitles.org"].includes(u.hostname);
      const label = lang && /^[\w-]{2,16}$/.test(lang) ? lang :
        (/^[\p{L}\d._ -]{1,48}\.(srt|vtt|ssa|ass)$/iu.test(filename) ? filename :
          (provider ? "OpenSubtitles " : "Download ") + count);
      out.push({src, label, downloaded: true});
    }
    return out;
  }

  async function collect(tabId, {choice, file, delay=0, share=false, extras=[], mode="burn", size="medium", preferred=""}) {
    const tracks = [];
    let selected = -1, budget = 4500000;
    function add(track) {
      const cost = bytes(JSON.stringify(track));
      if (tracks.length >= 12 || cost > budget || cost > maxBytes + 1024) return false;
      tracks.push(track);
      budget -= cost;
      return true;
    }
    const loaded = share && tabId != null ? await scan(tabId,true) : [];
    if (preferred) choice = loaded.find(t => t.label === preferred);
    const requested = [...extras];
    if (file) {
      if (file.size > maxBytes) throw new Error("Choose a subtitle file up to 2 MiB.");
      const text = new TextDecoder("utf-8", {fatal:true}).decode(await file.arrayBuffer());
      if (!add({label:file.name,text,delay})) throw new Error("Subtitle file too large.");
      selected = 0;
    } else if (choice) {
      requested.unshift(choice);
      selected = 0;
    }
    if (requested.length + tracks.length > 12) throw new Error("Choose up to 12 subtitle tracks.");
    for (const source of requested) {
      const matches = t => t.frameId === source.frameId && t.i === source.i && t.j === source.j &&
        t.label === source.label && t.src === source.src;
      let item = loaded.find(matches);
      if (!item && source.frameId != null) item = (await scan(tabId,true,source)).find(matches);
      // Never use a URL from page state for an extension-privileged fetch.
      const content = item ? {cues:item.cues} : source.src && !source.movy ? {text:await readSource(source)} : null;
      if (!content) throw new Error("Enable " + source.label + " in the player and scan again, or add a file.");
      if (!add({label:source.label,...content,delay:source === choice ? delay : 0})) {
        throw new Error("Choose fewer or smaller subtitle tracks.");
      }
    }
    for (const t of loaded) {
      if (tracks.some(x => x.label === t.label && x.cues?.length === t.cues.length)) continue;
      if (bytes(JSON.stringify(t.cues)) < maxBytes-1024) add({label:t.label,cues:t.cues});
    }
    return tracks.length ? {tracks, selected, mode, size} : null;
  }

  function post(form, subtitles) {
    return subtitles ? {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({form,subtitles})}
                     : {method:"POST", body:form};
  }
  return {isFile, scan, fetchText, manifestTracks, collect, post, pickDefault, defaultMode, isBurnUnsupportedError, downloadItems};
})();
