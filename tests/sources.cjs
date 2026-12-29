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
