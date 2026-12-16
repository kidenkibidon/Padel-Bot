"use strict";
// Run from the repository root: node test_miniapp_admin_ui.cjs
const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const app=fs.readFileSync("miniapp/app.js","utf8");
class Node {
  constructor(tag) {
    this.tag=tag;this.children=[];this.dataset={};this.attrs={};this.handlers={};
    this.hidden=false;this.disabled=false;this.className="";this.value="";this.textContent="";
    this.classList={add:item=>{this.className+=" "+item}};
  }
  append(...items){this.children.push(...items)}
  replaceChildren(...items){this.children=items}
  setAttribute(key,val){this.attrs[key]=val}
  addEventListener(key,fn){this.handlers[key]=fn}
  fire(key){if(!this.disabled)return this.handlers[key]?.()}
  focus(){}
  get text(){return this.textContent+this.children.map(node=>node.text).join("")}
}
function all(node, test) {
  return [...(test(node)?[node]:[]),...node.children.flatMap(child=>all(child,test))];
}
function button(node,label) {
  const found=all(node,n=>n.tag==="button"&&n.textContent===label);
  assert.equal(found.length,1, "Expected exactly one " + label + " button");
  return found[0];
}
const wait=(ms=0)=>new Promise(resolve=>setTimeout(resolve,ms));
const out={ref:"r-out",code:"P-AAAAAAAA",name:"Outgoing",level:"C",replaceable:true,status:"confirmed"};
const alt={ref:"r-new",code:"P-BBBBBBBB",name:"Incoming",level:"B",replaceable:false,status:"new"};
function setup(admin, options={}) {
  const ids={};
  const byId=id=>ids[id]??=new Node("shell");
  const root=byId("event-list"), calls=[];
  const doc={documentElement:{},getElementById:byId,createElement:t=>new Node(t),addEventListener(){}};
  const data={viewer:{language:options.language??"en",admin},players:options.players??[],formats:["Mexicano"],tournaments:[
    {id:12,scoreboard:true,code:"T-00012",phase:"scheduled",status:"published",start:Math.floor(Date.now()/1000)}
  ]};
  if (options.tournaments) data.tournaments=options.tournaments;
  let phase="scheduled", revision=3, replaced=false, stale=true, optedIn=true;
  const board=()=>({
    phase,confirmed:4,finalized:phase==="completed",rounds:[],standings:[],
    ...(admin?{edit:{can_start:phase==="scheduled",can_end:phase==="live",can_add:phase==="live",
      can_finalize:phase==="pending",revision,roster:"v1"}}:{})
  });
  const ok=value=>({ok:true,status:200,json:async()=>JSON.parse(JSON.stringify(value))});
  const err=(status,value)=>({ok:false,status,json:async()=>value});
  const mockedFetch=async (url,args)=>{
    assert.equal(args.headers.Authorization,"tma signed");
    assert.equal(args.credentials,"omit");
    const body=args.body?JSON.parse(args.body):null;
    calls.push([url,body]);
    if (url.includes("bootstrap")) return ok(data);
    if (url.includes("/scores")) {
      if (!body) return ok(board());
      assert.equal(body.revision,revision);
      assert.equal(body.roster,"v1");
      phase={start:"live",end:"pending",finalize:"completed"}[body.action];
      assert.ok(phase);
      revision++;
      return ok(board());
    }
    if (url.includes("/roster")) {
      assert.ok(admin);
      assert.equal(!url.includes("signed"),true);
      const roster=(search=false)=>({event_id:12,can_substitute:true,players:[replaced?alt:out],
        candidates:search?[alt]:[]});
      if (!body) return ok(roster(url.includes("query=P-BBBB")));
      assert.deepEqual([body.event_id,body.outgoing_ref,body.incoming_ref],[12,out.ref,alt.ref]);
      if (body.action==="preview") return ok({event_id:12,expected:"preview-nonce",incoming:alt,outgoing:out});
      assert.equal(body.action,"substitute");
      assert.equal(body.expected,"preview-nonce");
      if (stale) {stale=false;return err(409,{error:"roster_rule"});}
      replaced=true;
      return ok(roster());
    }
    throw new Error("Unexpected URL "+url);
  };
  vm.runInNewContext(app,{
    document:doc,window:{confirm:()=>optedIn,Telegram:{WebApp:{initData:"signed",ready(){}}},dispatchEvent(){}},
    fetch:mockedFetch,AbortController,URLSearchParams,Intl,Date:options.date??Date,setTimeout:(fn,ms)=>setTimeout(fn,ms<=300?5:ms),
    clearTimeout,setInterval:()=>1,clearInterval(){},CustomEvent:class{}
  });
  return {root,calls,byId,decline:()=>{optedIn=false},agree:()=>{optedIn=true}};
}
(async()=>{
  for (const [language,label] of [["ru","Третье место в последнем турнире"],["en","Third place in the latest tournament"]]) {
    const view=setup(false,{language,players:[{name:"Player",code:"P-AAAAAAAA",podium:3},{name:"Other",podium:null}]});
    await wait();
    const badges=all(view.byId("player-list"),n=>n.attrs.role==="img");
    assert.equal(badges.length,1);
    assert.equal(badges[0].attrs["aria-label"],label);
    assert.match(view.byId("player-list").text,/Player 🥉P-AAAAAAAA/);
  }
  const member=setup(false);
  await wait();
  button(member.root,"Scores and rounds").fire("click");
  await wait();
  assert.match(member.root.text,/No scores/);
  assert.doesNotMatch(member.root.text,/Roster & substitutions|Start tournament|End tournament/);
  assert.equal(member.calls.filter(([u,b])=>b||u.includes("/roster")).length,0);

  const admin=setup(true);
  await wait();
  button(admin.root,"Scores and rounds").fire("click");
  await wait();
  admin.decline();
  button(admin.root,"Start tournament").fire("click");
  await wait();
  assert.equal(admin.calls.filter(([,body])=>body).length,0);
  admin.agree();
  button(admin.root,"Start tournament").fire("click");
  await wait();
  assert.match(admin.root.text,/In progress/);
  assert.match(admin.root.text,/Tournament started/);
  button(admin.root,"Roster & substitutions").fire("click");
  await wait();
  const prepare=async()=>{
    const [outgoing]=all(admin.root,n=>n.tag==="select");
    const [search]=all(admin.root,n=>n.tag==="input");
    outgoing.value=out.ref;
    outgoing.fire("change");
    search.value="P-BBBB";
    search.fire("input");
    await wait(20);
    button(admin.root,"Incoming · P-BBBBBBBB · B").fire("click");
    button(admin.root,"Review substitution").fire("click");
    await wait();
    assert.match(admin.root.text,/Outgoing: Outgoing · P-AAAAAAAA/);
    assert.match(admin.root.text,/Incoming: Incoming · P-BBBBBBBB/);
  };
  await prepare();
  assert.equal(admin.calls.filter(([,body])=>body?.action==="substitute").length,0);
  button(admin.root,"Confirm substitution").fire("click");
  await wait();
  assert.match(admin.root.text,/The roster changed/);
  assert.doesNotMatch(admin.root.text,/Confirm substitution/);
  await prepare();
  button(admin.root,"Confirm substitution").fire("click");
  await wait();
  assert.match(admin.root.text,/Roster updated/);
  button(admin.root,"Back to scores").fire("click");
  await wait();
  button(admin.root,"End tournament").fire("click");
  await wait();
  assert.match(admin.root.text,/Awaiting results/);
  button(admin.root,"Finalize and update ratings").fire("click");
  await wait();
  assert.match(admin.root.text,/Completed/);
  assert.match(admin.root.text,/Results are included/);
  class DubaiFixtureDate extends Date {
    constructor(...args){super(...(args.length ? args : ["2026-12-16T19:47:00Z"]));}
  }
  for (const [language,today,played,empty] of [
    ["ru","Сегодня","Ты играл(а)","На этот день турниров нет."],
    ["en","Today","You played","No tournaments on this day."]
  ]) {
    const c=setup(false,{language,date:DubaiFixtureDate,tournaments:[
      {id:1,start:+new Date("2026-12-17T09:00:00+04:00")/1000,phase:"completed",played:true,title:"Fixture"},
      {id:2,start:+new Date("2026-12-18T09:00:00+04:00")/1000,phase:"scheduled",played:false,title:"Upcoming"}
    ]});
    await wait();
    c.byId("show-calendar").fire("click");
    const tile=day=>all(c.byId("calendar-grid"), el=>el.dataset.day==="2026-12-"+day)[0];
    assert.equal(tile(16).attrs["aria-pressed"],"true");
    assert.equal(tile(16).attrs["aria-current"],"date");
    assert.ok(tile(16).attrs["aria-label"].includes(today));
    assert.ok(!tile(16).attrs["aria-label"].includes(played));
    assert.ok(!tile(16).className.includes(" played"));
    assert.ok(c.byId("calendar-day").text.includes(today));
    assert.equal(c.byId("calendar-empty").text,empty);
    assert.equal(c.byId("calendar-empty").hidden,false);
    assert.ok(tile(17).attrs["aria-label"].includes(played));
    assert.ok(tile(17).className.includes(" played"));
    assert.ok(!tile(18).className.includes(" played"));
    tile(17).fire("click");
    assert.ok(!c.byId("calendar-day").text.includes(today));
    assert.equal(c.byId("calendar-empty").hidden,true);
    assert.ok(c.byId("calendar-list").text.includes(played));
  }
  console.log("Mini App admin actions and RU/EN calendar markers passed");
})().catch(err=>{console.error(err);process.exitCode=1});
