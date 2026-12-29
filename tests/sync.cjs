// Run the same frame functions with a single HTML video and an embedded player.
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const source = fs.readFileSync(__dirname + "/../extension/background.js","utf8");
const ctx = {tabId:1, url:"https://example.test/movie",kind:"dlna"};
const progress = {pid:123,pos:70,dur:3600,state:"PLAYING",ts:Date.now()/1000};
const video = {duration:3600,currentTime:1,paused:false,pause(){this.paused=true;},async play(){this.paused=false;}};
let mode="paused", count=1;
const commands=[];
const world={
  setInterval(){},epSwitchBusy:false,URLSearchParams,
  document:{querySelectorAll:()=>[video]},
  browser:{
    tabs:{get:async()=>ctx},
    alarms:{onAlarm:{addListener(){}}},
    storage:{local:{get:async()=>({syncMode:mode})},session:{get:async()=>({lastCast:ctx})}},
    scripting:{executeScript:async({func,args,target})=>Array.from({length:target.allFrames?count:1},(_,frameId)=>({frameId,result:func(...args)}))}
  },
  helperCallBg:async(path,req)=>{
    if(path==="/recovery") return {active:true,progress};
    commands.push(new URLSearchParams(req.body));
  }
};
vm.runInNewContext(source.slice(source.indexOf("let syncing = false")),world);
(async()=>{
  await world.syncPlayback();
  assert.equal(video.paused,true);
  assert.equal(video.currentTime,70);
  count=2;
  progress.pos=100;
  await world.syncPlayback();
  assert.equal(video.currentTime,70);
  count=1;
  mode="both";
  await world.syncPlayback();
  assert.equal(video.paused,false);
  assert.equal(video.currentTime,100);
  video.currentTime=350;
  await world.syncPlayback();
  assert.equal(commands.length,1);
  assert.equal(commands[0].get("t"),"350");
  await world.syncPlayback();
  assert.equal(commands.length,1);
  console.log("Standby, ambiguous frames, two-way seek and echo suppression passed");
})();
