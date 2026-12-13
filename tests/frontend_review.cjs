const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const progress = {isConnected:true};
const root = {isConnected:true, querySelector:()=>progress};
const writes = [];
let status = {scope_id:'web:default', status:'done', chunks:1, done:1, errors:0, skipped:0, archived:5, created:1};
const sandbox = {
  window:{}, state:{scope:'web:default',page:'memory',authenticated:true},
  document:{getElementById:()=>root}, clearTimeout, setTimeout,
  e:value=>String(value).replaceAll('<','&lt;'), scopeName:id=>id,
  button:(label,action)=>label + action, confirmAction:async(title,description,perform)=>perform(),
  api:async(url,options)=>{
    if(options){writes.push([url,options.body]);return;}
    if(url.includes('progress'))return status;
    if(url.includes('consistency'))return {count:1,issues:[{user:'<name>',label:'称呼',examples:['<example>']}]};
    return {groups:1,fragments:5,sample:['<source>'],signature:'v1',
            runs:[{run_id:'consolidation-test',comparisons:[{sources:1,before:['old'],after:'new'}]}]};
  }
};
const source = fs.readFileSync(require.resolve('../shiori/static/memory-page.js'),'utf8');
vm.runInNewContext(source,sandbox);
(async()=>{
  const review=sandbox.window.ShioriReview;
  assert.match(review.panel(),/记忆整理中心/);
  await review.action('review-load',{});
  for(const expected of ['old','new','&lt;source>','&lt;example>','review-start','review-revert'])
    assert.ok(root.innerHTML.includes(expected),expected);
  assert.match(progress.innerHTML,/已完成/);
  assert.equal(writes.length,0);
  await review.action('review-start',{dataset:{signature:'v1',count:'5'}});
  assert.equal(writes[0][1].signature,'v1');
  assert.equal(writes[0][1].scope_id,'web:default');
  await review.action('review-revert',{dataset:{run:'consolidation-test'}});
  assert.equal(writes[1][1].run_id,'consolidation-test');
  sandbox.state.scope='another';
  await assert.rejects(review.action('review-start',{dataset:{}}),/刷新预览/);
})().catch(error=>{console.error(error);process.exitCode=1;});
