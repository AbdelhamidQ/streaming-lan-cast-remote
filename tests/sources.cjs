const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const code = fs.readFileSync(__dirname + "/../extension/background.js", "utf8");
const ctx = {perTab:new Map(),activeTabId:-1,persistTab(){}};
vm.runInNewContext(code.slice(code.indexOf("const MASTER_NAME_RE"), code.indexOf("function pickHeaderCI")),ctx);
for (const name of ["movie.mpd","manifest","segment-99.mpd"]) {
  const url = "https://example.test/" + name;
  ctx.record(1,{url,type:"dash"});
  for(let i=0;i<500;i++) ctx.record(1,{url:"https://example.test/"+i+".webm",type:"file"});
  assert.equal(ctx.perTab.get(1).size,40);
  assert.equal(ctx.perTab.get(1).get(url).type,"dash");
}
console.log("DASH manifests retained after 1500 WebM requests");

const popup = fs.readFileSync(__dirname + "/../extension/popup.js", "utf8");
const manifestCode = popup.slice(popup.indexOf("async function recoverManifest"), popup.indexOf("async function submitCast"));
async function recover(urls, video = "blob:test", otherFrames = []) {
  const sandbox = {
    URL,
    browser: { scripting: { executeScript: ({func}) => [{result:func()}, ...otherFrames] } },
    document: { querySelectorAll: () => [{currentSrc:video, readyState:2}] },
    performance: { getEntriesByType: () => urls.map(name => ({name, initiatorType:"fetch"})) }
  };
  return vm.runInNewContext(manifestCode + "\nrecoverManifest(7)", sandbox);
}
(async () => {
  const dash = "https://example.test/movie.mpd?sig=123";
  const hls = "https://example.test/master.m3u8";
  const piece = "https://example.test/chunk.webm?name=movie.mpd";
  const found = await recover([piece, dash, dash]);
  assert.equal(found.url, dash);
  assert.equal(found.type, "dash");
  assert.equal((await recover([hls])).type, "hls");
  assert.equal(await recover([dash, hls]), null);
  assert.equal(await recover([piece]), null);
  assert.equal(await recover([dash], "https://example.test/file.mp4"), null);
  assert.equal(await recover([dash], "blob:test", [{result:hls}]), null);
  console.log("Recovered unique player manifests and rejected fragments and ambiguous sources");
})().catch(error => { console.error(error); process.exitCode = 1; });
