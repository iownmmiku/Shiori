"use strict";
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const calls=[];
// Each settings section the tabs place is a stub `<section id="...">`; only where it lands is checked here.
const stub=id=>`<section id="${id}">${id}</section>`;
const template=()=>{let html='';return {set innerHTML(value){html=value;},get innerHTML(){return html;},
  content:{querySelector:selector=>{const match=html.match(new RegExp(`<section id="${selector.slice(1)}">.*?</section>`));return match?{outerHTML:match[0],remove(){}}:null;},querySelectorAll:()=>[]}};};
const sandbox={window:{ShioriExperience:{renderPersonas:async()=>stub('persona-library'),handleAction:async()=>false,profilePanel:async()=>stub('profile-panel'),
    renderSettings:async()=>['memory-settings-section','context-section','qq-section','admins-section','computer-section'].map(stub).join('')},
    ShioriFeatures:Object.fromEntries(['identityNamesSection','topicStarterSection','imageCaptionSection','prescreenSection','debounceSection','moodSection','injectionSection'].map(name=>[name,()=>stub(name)])),
    ShioriBotModels:{render:async()=>stub('models')},ShioriWebSearch:{render:async()=>stub('search')},ShioriStickers:{render:async()=>stub('stickers')}},
  document:{createElement:template},e:value=>String(value),heading:()=>'',button:(text,action,style,symbol,attrs)=>`<button ${attrs}>${text}</button>`,configuredModel:()=>({}),
  identitySection:()=>stub('identitySection'),timeAwarenessSection:()=>stub('timeAwarenessSection'),outputSection:()=>stub('outputSection'),
  plannerSection:()=>stub('plannerSection'),explorationSection:()=>stub('explorationSection'),alertsSection:()=>stub('alertsSection'),
  state:{botTab:'personas',scopes:[{id:'qq:group:456',enabled:true},{id:'web:default',enabled:true}],settings:{onebot:{chat_policy:'blacklist',blocked_groups:[]}}},
  api:async(...args)=>{calls.push(args);return {};},bootstrap:async()=>calls.push(['bootstrap']),toast:()=>{},
  navigate:async page=>calls.push(['navigate',page]),renderPage:async()=>calls.push(['render'])};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(__dirname,'../shiori/static/bot-config.js'),'utf8'),sandbox);
const action=sandbox.window.ShioriExperience.handleAction;
const plain=value=>JSON.parse(JSON.stringify(value));
async function main(){
  assert.equal(await action('bot-default',{}),true);
  assert.equal(sandbox.state.botTab,'basic','default config shortcut must leave a previous persona-library tab');
  assert.deepEqual(calls.pop(),['navigate','persona']);
  calls.length=0;
  await action('scope-inherit',{dataset:{id:'qq:group:456'}});
  assert.deepEqual(plain(calls[0]),['/api/scopes/qq%3Agroup%3A456/inherit',{method:'POST',body:{}}]);
  calls.length=0;
  await action('scope-admission',{dataset:{id:'qq:group:456',blocked:'false'}});
  assert.deepEqual(plain(calls[0]),['/api/settings',{method:'PUT',body:{onebot:{blocked_groups:['456']}}}]);
  assert.deepEqual(plain(calls[1][1].body),{enabled:false});
  assert.ok(!('access' in calls[0][1].body),'chat admission cannot grant administrator identity');
  sandbox.state.settings.onebot={chat_policy:'whitelist',allowed_groups:[]};
  calls.length=0;
  await action('scope-admission',{dataset:{id:'qq:group:456',blocked:'true'}});
  assert.deepEqual(plain(calls[0][1].body),{onebot:{allowed_groups:['456']}});
  assert.deepEqual(plain(calls[1][1].body),{enabled:true});
  calls.length=0;
  await action('scope-admission',{dataset:{id:'web:default',blocked:'false'}});
  assert.equal(calls[0][0],'/api/scopes/web%3Adefault');
  assert.ok(!calls.some(c=>c[0]==='/api/settings'),'local chat uses its switch, not QQ lists');
  assert.equal(await action('unrelated',{}),false);

  // Tabs by purpose: each section lands under the tab for what it controls.
  const render=sandbox.window.ShioriExperience.renderPersonas, has=(html,ids)=>ids.forEach(id=>assert.ok(html.includes(`<section id="${id}">`),`${id} missing`));
  const expected={basic:['profile-panel','identityNamesSection','timeAwarenessSection'],
    talk:['identitySection','topicStarterSection','imageCaptionSection','plannerSection','prescreenSection'],
    style:['debounceSection','outputSection','moodSection'],
    memory:['memory-settings-section','context-section','explorationSection'],
    safety:['admins-section','alertsSection','injectionSection','computer-section'],
    qq:['qq-section'],models:['models'],search:['search'],personas:['persona-library'],stickers:['stickers']};
  for(const [tab,ids] of Object.entries(expected)){
    sandbox.state.botTab=tab;const html=await render();has(html,ids);
    for(const [other,otherIds] of Object.entries(expected))if(other!==tab)otherIds.filter(id=>!ids.includes(id)).forEach(id=>assert.ok(!html.includes(`<section id="${id}">`),`${id} must not be on ${tab}`));
  }
  const originalApi=sandbox.api;
  sandbox.api=async url=>url==='/api/topic-starter'?[{scope_id:'qq:private:123456',private:true,score:75,reason:'可以开场',motive:'延续',basis:['联系人情绪'],samples:2,replies:1,turns:3,tokens:321}]:{};
  sandbox.e=String;
  sandbox.state.botTab='openings';
  const report=await render();
  assert.match(report,/123456/);assert.match(report,/50%/);assert.match(report,/321 Token/);
  sandbox.api=originalApi;
  sandbox.state.botTab='talk';assert.match(await render(),/高级 · 判断频率与开销/);
  for(const [old,now] of [['reply','talk'],['computer','safety'],['nonsense','basic']]){
    sandbox.state.botTab=old;await render();assert.equal(sandbox.state.botTab,now,`${old} opens ${now}`);
  }
  assert.equal(await action('computer-settings',{}),true);assert.equal(sandbox.state.botTab,'safety');
  console.log('bot configuration navigation, inheritance and blacklist/whitelist actions passed');
}
main().catch(error=>{console.error(error);process.exitCode=1;});
