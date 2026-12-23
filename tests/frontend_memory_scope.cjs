"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const calls=[],renders=[],writes=[],toasts=[],asked=[];
let recheck={enabled:false,waiting:7,left:2,state:{status:"idle"},last:null};
const escape=value=>String(value??"").replace(/[&<>"']/g,ch=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
const record={id:"memory-fixture",scope_id:"qq:private:42",user_id:"42",status:"active",kind:"fact",content:"fixture <script>unsafe</script>"};
const sandbox={window:{ShioriFeatures:{memoryToolsPanel:async()=>""}},URLSearchParams,
  state:{page:"memory",scope:"web:default",filters:{},learningAll:false},fieldId:0,
  e:escape,icon:()=>"",label:value=>value,fmt:value=>value,
  scopeName:id=>id==="qq:private:42"?'<img src=x onerror="unsafe">':id==="web:default"?"本地聊天":id,
  rows:value=>Array.isArray(value)?value:value.items||[],
  query:params=>new URLSearchParams(Object.entries(params).filter(([,v])=>v!==undefined&&v!==""&&v!==null)).toString(),
  renderPage:async()=>renders.push(true),
  api:async (url,options)=>{
    calls.push(url);const params=new URL(url,"http://local").searchParams;
    const visible=!params.has("scope_id")&&!params.has("q");
    if(url.startsWith("/api/memories?")||url.startsWith("/api/memory/candidates?")){
      const offset=Number(params.get("offset")||0);
      return {items:visible?[record]:[],total:visible?120:0,offset,limit:50,next_offset:offset+50,has_more:visible&&offset<100};
    }
    if(url.startsWith("/api/learning/dashboard?"))return {counts:{active:visible?120:0},policy:{},trend:[{day:"10-24",count:visible?1:0}],progress:[]};
    if(url==="/api/memory/recheck"&&!options)return recheck;
    if(options){writes.push([url,options.method,options.body]);return {restored:3};}
    return [];
  },
  bootstrap:async()=>{},
};
vm.createContext(sandbox);
for(const name of ["ui-core.js","memory-page.js","learning-dashboard.js"])
  vm.runInContext(fs.readFileSync(path.join(__dirname,"../shiori/static",name),"utf8"),sandbox);
const paramsFor=prefix=>new URL(calls.findLast(url=>url.startsWith(prefix)),"http://local").searchParams;
async function main(){
  let html=await sandbox.renderMemory();
  assert.equal(paramsFor("/api/memories?").has("scope_id"),false,"memory opens across all chats, even when current chat is empty");
  assert.equal(paramsFor("/api/learning/dashboard?").has("scope_id"),false,"overview and records must use the same range");
  assert.match(html,/查看范围：全部会话/);assert.match(html,/共 120 条/);
  assert.match(html,/来源会话 · &lt;img/);assert.match(html,/&lt;script&gt;unsafe/);
  assert.ok(!html.includes('<img src=x')&&!html.includes('<script>'),"source names and record bodies remain escaped");
  assert.match(html,/机器人回复时仍按各会话的隔离规则召回/);
  assert.equal((html.match(/data-action="learning-all"/g)||[]).length,1,"one range control above the records");
  sandbox.state.memoryPage.offset=50;
  await sandbox.window.ShioriLearning.handleAction("learning-all",{dataset:{kind:"memory"}});
  html=await sandbox.renderMemory();
  assert.equal(paramsFor("/api/memories?").get("scope_id"),"web:default");
  assert.equal(paramsFor("/api/memories?").get("offset"),"0","range changes reset pagination");
  assert.equal(paramsFor("/api/learning/dashboard?").get("scope_id"),"web:default");
  assert.match(html,/查看范围：当前聊天 · 本地聊天/);assert.match(html,/当前聊天还没有保存记忆/);
  assert.match(html,/查看全部会话/);assert.equal(sandbox.state.learningAll,false,"memory range does not change culture range");
  // The empty-state button has no data-kind; actual app page supplies its context.
  await sandbox.window.ShioriLearning.handleAction("learning-all",{dataset:{}});
  await sandbox.renderMemory();assert.equal(paramsFor("/api/memories?").has("scope_id"),false);
  sandbox.state.filters={q:"missing"};html=await sandbox.renderMemory();
  assert.match(html,/没有符合筛选条件的记忆/);assert.ok(!html.includes("还没有保存记忆"));
  sandbox.state.filters={status:"pending"};html=await sandbox.renderMemory();
  assert.equal(paramsFor("/api/memory/candidates?").has("scope_id"),false,"candidate review keeps the chosen range");
  assert.equal(paramsFor("/api/memory/candidates?").get("limit"),"50");assert.match(html,/待你确认/);
  sandbox.state.page="culture";
  await sandbox.window.ShioriLearning.panel("language");
  assert.equal(paramsFor("/api/learning/dashboard?").get("scope_id"),"web:default");
  await sandbox.window.ShioriLearning.handleAction("learning-all",{dataset:{kind:"language"}});
  await sandbox.window.ShioriLearning.panel("language");
  assert.equal(paramsFor("/api/learning/dashboard?").has("scope_id"),false);
  assert.equal(sandbox.state.memoryAll,true,"culture range does not change memory range");
  assert.equal(renders.length,3);
  assert.equal(calls.filter(url=>url==="/api/memory/recheck").length,calls.filter(url=>url.startsWith("/api/learning/dashboard?kind=memory")).length,"only the memory overview asks for it");
  // The re-check of waiting memories: what waits, the last run, starting and taking back.
  const learning=sandbox.window.ShioriLearning;
  sandbox.confirmAction=async(title,text,perform)=>{asked.push(title+text);await perform();};
  sandbox.toast=text=>toasts.push(text);
  html=await learning.panel("memory");
  assert.match(html,/还没复核 7 条 · 复核后留给你 2 条 · 每晚自动复核没有开启/);
  assert.match(html,/name="recheck_enabled" aria-label="每晚复核待审核的记忆" >/);
  assert.match(html,/data-action="recheck-start" >现在复核/);assert.ok(!html.includes("recheck-revert"));
  await learning.handleAction("recheck-start",{dataset:{}});
  assert.equal(JSON.stringify(writes.pop()),'["/api/memory/recheck","POST",{}]');
  assert.match(asked.pop(),/发送给记忆模型，产生调用费用.*可以撤销/);
  recheck={enabled:true,waiting:0,left:3,state:{status:"done"},last:{at:"2026-12-23",run_id:'recheck-"1',approved:5,archived:4,expired:3,left:1,result:"limit"}};
  html=await learning.panel("memory");
  assert.match(html,/启用 5 条，归档 4 条（其中过期 3 条），留给你 1 条。请求次数用完，剩下的下次继续。/);
  assert.match(html,/每晚自动复核已开启/);assert.match(html,/data-action="recheck-start" disabled>/);
  assert.match(html,/data-action="recheck-revert" data-run="recheck-&quot;1"/);
  await learning.handleAction("recheck-revert",{dataset:{run:"recheck-1"}});
  assert.equal(writes.pop()[2].run_id,"recheck-1");assert.deepEqual(toasts,["已开始复核","已撤销 3 条"]);
  recheck={...recheck,last:{...recheck.last,reverted:true}};
  html=await learning.panel("memory");
  assert.match(html,/这一轮已经撤销。/);assert.ok(!html.includes("recheck-revert"),"a run is taken back once");
  recheck={...recheck,state:{status:"running",done:8,total:20}};
  html=await learning.panel("memory");
  assert.match(html,/正在复核：8\/20 条/);assert.match(html,/recheck-refresh/);assert.ok(!html.includes("recheck-revert"));
  const card=(mark,version=3)=>sandbox.memoryCard({...record,version,recheck:mark&&{version:3,...mark}});
  assert.match(card({outcome:"archived",reason:"joke"}),/<span>复核后归档：像是玩笑或扮演<\/span>/);
  assert.match(card({outcome:"left",reason:"conflict"}),/复核后留给你：和另一条记忆矛盾/);
  assert.match(card({outcome:"approved",reason:""}),/<span>复核后启用<\/span>/);
  for(const html of [card(null),card({outcome:"archived",reason:"joke"},4)])assert.ok(!html.includes("复核"),"no note without a decision, or once something else changed it");
  recheck=null;assert.ok(!(await learning.panel("memory")).includes("复核待审核的记忆</h4>"),"without an answer the overview stays usable");
  console.log("memory default range, scope source, pagination, candidates, empty states and culture independence passed");
}
main().catch(error=>{console.error(error);process.exitCode=1;});
