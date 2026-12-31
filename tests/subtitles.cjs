const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const code = fs.readFileSync(__dirname + "/../extension/subtitles.js","utf8");
const ctx = {URL, TextEncoder, TextDecoder, AbortController, setTimeout, clearTimeout};
const track = {label:"Arabic", kind:"subtitles", mode:"disabled",
  get cues() { return this.mode === "disabled" ? null : [{text:"Test",startTime:125.5,endTime:127}]; }};
const loaded = {label:"English", kind:"captions", mode:"showing", cues:[{text:"<b>Hello</b>", startTime:0, endTime:1}]};
const video = {textTracks:[track,loaded,{kind:"chapters",cues:[]}],querySelectorAll:()=>[{track,src:"https://cdn.test/ar.vtt?key=private"}]};
ctx.document = {querySelectorAll:()=>[video]};
ctx.browser = {scripting:{executeScript:async ({func,args})=>[{frameId:2,result:await func(...args)}]}};
const subs = vm.runInNewContext(code+"\nSubtitles",ctx);
(async()=>{
  assert.equal(subs.isFile("https://cdn.test/a.vtt?token=xxx",""),true);
  assert.equal(subs.isFile("https://cdn.test/a","application/x-subrip"),true);
  assert.equal(subs.isFile("https://cdn.test/a.mp4","video/mp4"),false);
  const items = await subs.scan(1);
  assert.equal(items.length,2);
  assert.equal(items[0].loaded,false);
  const catalog = await subs.collect(1,{choice:items[0],share:true,delay:-500});
  assert.equal(track.mode,"disabled");
  assert.equal(catalog.tracks.length,2);
  assert.equal(catalog.tracks[0].delay,-500);
  assert.equal(catalog.tracks[0].cues[0][0],125500);
  assert.equal(catalog.tracks[1].cues[0][2],"Hello");
  const post = subs.post("device=tv",catalog);
  assert.equal(post.headers["Content-Type"],"application/json");
  assert.ok(!post.body.includes("private"));
  assert.equal(subs.post("device=tv",null).body,"device=tv");
  assert.equal((await subs.collect(1,{share:true})).selected,-1);
  assert.equal((await subs.collect(1,{preferred:"English",share:true})).selected,0);
  assert.equal(await subs.collect(1,{}),null);
  const manifest = '#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Deutsch",URI="de/list.m3u8"';
  const [choice] = subs.manifestTracks(manifest,"https://cdn.test/master.m3u8");
  assert.equal(choice.label,"Deutsch");
  assert.equal(choice.src,"https://cdn.test/de/list.m3u8");
  const files = {
    "list.m3u8":"#EXTM3U\n#EXTINF:5,\na.vtt\n#EXTINF:5,\nb.vtt\n#EXT-X-ENDLIST",
    "a.vtt":"WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:900000\n\n00:01.000 --> 00:02.000\nA",
    "b.vtt":"WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:1350000\n\n00:01.000 --> 00:02.000\nB"
  };
  ctx.fetch = async (url,opts)=>{
    assert.equal(opts.credentials,"omit");
    return new Response(files[url.split("/").pop()]);
  };
  const additional = await subs.collect(1,{extras:[items[0],choice]});
  assert.equal(additional.selected,-1);
  assert.equal(additional.tracks.length,2);
  assert.equal(track.mode,"disabled");
  const playlist = await subs.collect(1,{choice});
  assert.match(playlist.tracks[0].text,/00:00:06.000 --> 00:00:07.000\nB/);
  await assert.rejects(subs.collect(1,{choice:{src:"file:///etc/hosts"}}),/Unsupported/);
  const url = "https://subtitles.vidy.st/download/123?key=private";
  const search = "https://subtitles.vidy.st/search?id=abc";
  assert.equal(subs.isFile(url,"text/plain"),true);
  assert.equal(subs.isFile("https://dl.opensubtitles.org/en/download/sub/123",""),true);
  assert.equal(subs.isFile(search,"application/json"),false);
  assert.equal(subs.isFile("https://subtitles.vidy.st.example.org/download/123",""),false);
  ctx.performance = {getEntriesByType:()=>[search,url,url,"https://cdn.test/en.vtt"].map(name=>({name,initiatorType:"fetch"}))};
  ctx.document.querySelectorAll = () => [];
  const downloads = new Set();
  await subs.scan(1,false,null,downloads);
  assert.deepEqual([...downloads],["https://cdn.test/en.vtt",url]);
  assert.equal(await subs.collect(1,{share:true}),null);

  // Movy's player has no native textTracks and renders no DOM between lines.
  const store = {subtitleSelected:{url,language:"English"},subtitleSettings:{}};
  const rows = [{from:2345,to:3010,text:"<i>Hello</i><br/>world"}, {from:5,to:2,text:"bad"}];
  const caption = {memoizedState:{memoizedState:store,next:{memoizedState:{deps:[rows,0]}}}};
  const root = {stateNode:{},alternate:{}};
  root.stateNode.current = root.alternate;
  const shell = {querySelector:()=>video,__reactFiber$test:{return:root,alternate:{child:caption}}};
  ctx.document.getElementById = id => id === "vp-shell" ? shell : null;
  ctx.location = {hostname:"example.org"};
  assert.equal((await subs.scan(1)).length,0);
  ctx.location.hostname = "movy.sc";
  const [movy] = await subs.scan(1);
  assert.equal(movy.label,"English");
  assert.equal(movy.cues,undefined);
  ctx.fetch = async () => assert.fail("Do not fetch a URL from page state");
  const movie = await subs.collect(1,{choice:movy});
  assert.deepEqual(JSON.parse(JSON.stringify(movie.tracks[0].cues)),[[2345,3010,"Hello\nworld"]]);
  assert.ok(!subs.post("",movie).body.includes("private"));
  store.subtitleSelected = {url:"https://cdn.test/new",language:"French"};
  await assert.rejects(subs.collect(1,{choice:movy}),/scan again/);
  assert.equal((await subs.scan(1))[0].label,"French");
  store.subtitleSelected = {url:""};
  assert.equal((await subs.scan(1)).length,0);

  // Default burn-in mode, burn-unsupported error detection, download labeling, and auto-pick priority.
  assert.equal(subs.defaultMode("dlna"), "burn");
  assert.equal(subs.defaultMode("cast"), "native");
  assert.equal(subs.isBurnUnsupportedError("Burn-in needs an on-demand DLNA HLS or DASH video. Choose TV native."), true);
  assert.equal(subs.isBurnUnsupportedError("Could not reach TV"), false);
  const dlItems = subs.downloadItems([
    "https://cdn.test/latest.vtt",
    "https://subtitles.vidy.st/download/999?key=secret",
    "https://cdn.test/existing.vtt",
  ], [{src:"https://cdn.test/existing.vtt", label:"Existing"}]);
  assert.equal(dlItems.length, 2);
  assert.equal(dlItems[0].label, "latest.vtt");
  assert.equal(dlItems[0].downloaded, true);
  assert.match(dlItems[1].label, /^OpenSubtitles /);

  const disabledTrack = {label:"Spanish", frameId:0, loaded:false, showing:false};
  const loadedTrack = {label:"German", frameId:0, loaded:true, showing:false};
  const showingTrack = {label:"English", frameId:0, loaded:true, showing:true};
  const movyItem = {label:"French", frameId:0, loaded:true, movy:true};
  const latestDl = {label:"latest.vtt", src:"https://cdn.test/latest.vtt", downloaded:true};
  assert.equal(subs.pickDefault([disabledTrack, loadedTrack, latestDl, showingTrack, movyItem]), movyItem);
  assert.equal(subs.pickDefault([disabledTrack, loadedTrack, latestDl, showingTrack]), showingTrack);
  assert.equal(subs.pickDefault([disabledTrack, loadedTrack, latestDl]), latestDl);
  assert.equal(subs.pickDefault([disabledTrack, loadedTrack], "Spanish"), disabledTrack);
  assert.equal(subs.pickDefault([disabledTrack, loadedTrack]), loadedTrack);
  assert.equal(subs.pickDefault([disabledTrack]), disabledTrack);
  assert.equal(subs.pickDefault([]), null);
  assert.equal(catalog.mode, "burn");
  assert.equal(catalog.size, "medium");

  console.log("Movy selection, timed overlay captions, auto-pick priority and burn-in defaults passed");
  console.log("Subtitle discovery, disabled track restoration, episode preference, timed WebVTT and privacy passed");
})().catch(err=>{console.error(err);process.exitCode=1;});
