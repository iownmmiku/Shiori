"use strict";
window.ShioriLearning = (() => {
  // What waits for approval, and what the nightly re-check (recheck.py) did with it. All chats together.
  const rechecks={
    memory:{path:"/api/memory/recheck",title:"复核待审核的记忆",consent:"自动记住重要信息",about:"把握不够高的记忆先不使用，等你审核。复核会对照当时的原话再看一遍：属实的启用，不实或过期的归档，看不出来的留给你。",
      done:last=>`启用 ${last.approved} 条，归档 ${last.archived} 条（其中过期 ${last.expired} 条），留给你 ${last.left} 条。`,changed:last=>last.approved+last.archived,
      start:"会把还没复核的记忆和它们依据的聊天原话发送给记忆模型，产生调用费用。属实的启用，不实或过期的归档；不删除任何内容，可以撤销。",
      revert:"上次启用和归档的记忆会回到待审核，之后不再自动复核，由你决定。后来改动过的不受影响。"},
    language:{path:"/api/jargon/recheck",title:"复核待审核的黑话",consent:"自动发现新词",about:"自动总结的词义先不使用，等你审核。复核会对照群里用到这个词的句子再看一遍：说对了的启用，只用来听懂；普通词、人名和说错的拒绝；看不出来的留给你。",
      done:last=>`启用 ${last.approved} 条，拒绝 ${last.rejected} 条，留给你 ${last.left} 条。`,changed:last=>last.approved+last.rejected,
      start:"会把还没复核的词条和群里用到它们的句子发送给记忆模型，产生调用费用。说对了的启用，普通词、人名和说错的拒绝；不删除任何内容，可以撤销。",
      revert:"上次启用和拒绝的词条会回到待审核，之后不再自动复核，由你决定。后来改动过的不受影响。"}};
  const recheckEnd={limit:"请求次数用完，剩下的下次继续",paused:"中途暂停",budget:"模型额度用完，剩下的下次继续",failed:"模型服务没有正常回答，剩下的下次再看",stopped:"中途停止"};
  function recheckCard(kind,data){
    const run=data.state||{}, last=data.last, running=run.status==="running", texts=rechecks[kind];
    return `<div class="record-card"><h4>${texts.title}</h4>
      <p>${texts.about}所有会话一起处理。</p>
      <p>还没复核 ${e(data.waiting)} 条 · 复核后留给你 ${e(data.left)} 条 · 每晚自动复核${data.enabled?"已开启":"没有开启"}</p>
      ${data.closed?`<p>另有 ${e(data.closed)} 条不会复核：所在的会话已停用，或没有打开“${texts.consent}”。</p>`:""}
      ${running?`<p>正在复核：${e(run.done)}/${e(run.total)} 条</p>`:last?`<p>上次复核 ${e(fmt(last.at,true))}：${e(texts.done(last))}${last.reverted?"这一轮已经撤销。":recheckEnd[last.result]?`${recheckEnd[last.result]}。`:""}</p>`:""}
      <div class="section-actions">${button(running?"刷新进度":"现在复核",running?"recheck-refresh":"recheck-start","small","",`data-kind="${kind}" ${!running&&!data.waiting?"disabled":""}`)}
      ${!running&&last&&!last.reverted&&texts.changed(last)>0?button("撤销上次复核","recheck-revert","small","",`data-kind="${kind}" data-run="${e(last.run_id)}"`):""}</div></div>`;
  }
  async function panel(kind) {
    const memory=kind==="memory",all=memory ? state.memoryAll !== false : Boolean(state.learningAll);
    const [data,recheck]=await Promise.all([api(`/api/learning/dashboard?${query({kind,scope_id:all?undefined:state.scope})}`),
      api(rechecks[kind].path).catch(()=>null)]);
    const policy=data.policy;
    const counts=Object.entries(data.counts).map(([name,count])=>`<div class="record-card"><small>${e(label(name))}</small><h2>${e(count)}</h2></div>`).join("");
    const max=Math.max(1,...data.trend.map(x=>x.count));
    const trend=`<div style="display:flex;gap:10px;align-items:end;min-height:110px" aria-label="最近七日新增数量">${data.trend.map(x=>`<div style="flex:1;text-align:center"><strong>${e(x.count)}</strong><div style="background:var(--accent,#734a3c);height:${Math.max(2,x.count/max*65)}px;border-radius:4px"></div><small>${e(x.day)}</small></div>`).join("")}</div>`;
    return `<section class="learning-dashboard"><div class="record-actions"><h3>${memory?"记忆整理概览":"黑话学习概览"}</h3>${memory ? "" : button(all?"正在看全部会话 · 切回当前":"查看全部会话","learning-all","small","",'data-kind="language"')}</div><div class="record-grid">${counts || '<p>尚无学习记录。</p>'}</div><div class="record-card"><h4>最近七日新增</h4>${trend}</div>${recheck?recheckCard(kind,recheck):""}<details class="record-card"><summary>学习与审核设置</summary><form data-form="learning-policy" data-kind="${kind}">${memory?`${field("extraction_messages","累计几条消息后整理",policy.extraction_messages,"number","聊天停下来后也要等够条数；最早一条没整理的消息超过一天时，不够也整理。","min=2 max=50")}${field("extraction_idle_seconds","空闲整理间隔（秒）",policy.extraction_idle_seconds,"number","","min=30 max=3600")}${field("daily_extractions","每日最多整理调用",policy.daily_extractions,"number","0 表示停止自动整理。","min=0 max=1000")}${toggle("recheck_enabled","每晚复核待审核的记忆","凌晨 4 点后，对照原话再看一遍还没审核的记忆：属实的启用，不实或过期的归档，看不出来的留给你。全部手动审核时不运行。",Boolean(policy.recheck_enabled))}`:`${toggle("learning_enabled","自动发现黑话","先按本地频率和明确释义筛选，再调用模型。",policy.learning_enabled)}${toggle("group_isolation","按群隔离词义","关闭时只共享确认后的词义；私聊与原始聊天例句不共享。",policy.group_isolation)}${toggle("recheck_enabled","每晚复核待审核的黑话","凌晨 4 点后，对照群里用到它的句子再看一遍还没审核的词：说对了的启用，只用来听懂；普通词、人名和说错的拒绝，看不出来的留给你。全部手动审核时不运行。",Boolean(policy.recheck_enabled))}${field("pending_expire_days","待审核超过几天自动作废",policy.pending_expire_days ?? 0,"number","0 表示一直保留。作废的词不会再被提出。","min=0 max=365")}${field("pending_digest_days","每隔几天提醒管理员审核",policy.pending_digest_days ?? 0,"number","0 表示不提醒。提醒发到管理员 QQ 私聊，管理员回“待审黑话”即可在 QQ 里审核。","min=0 max=90")}`}<label class="field"><span>审核方式</span><select name="review_mode"><option value="automatic" ${policy.review_mode==="automatic"?"selected":""}>明确可靠的内容自动确认，其余待审核</option><option value="manual" ${policy.review_mode==="manual"?"selected":""}>全部手动审核</option></select></label><button class="btn small" type="submit">保存学习设置</button></form></details>${memory && data.progress.some(x=>x.last_error)?'<p class="notice warning">部分对话最近整理失败，原始消息和进度已保留；请检查运行日志与记忆模型。</p>':""}</section>`;
  }
  async function deliveryPanel(){
    const records=rows(await api(`/api/delivery?${query({scope_id:state.scope})}`));
    const incomplete=records.filter(x=>x.parts.some(p=>p.status!=="confirmed"));
    return `<details class="record-card"><summary>QQ 分段发送记录 · ${incomplete.length} 条有未确认或未发送段落</summary><p class="help-caption">“未确认”可能已经送达，系统不会自动重发；补发按钮只发送从未尝试发送的后续段落。</p>${incomplete.slice(0,15).map(x=>`<article class="source-item"><small>${e(fmt(x.updated_at,true))}</small>${x.parts.map((p,i)=>`<p><strong>${i+1}. ${{confirmed:"已确认",pending:"尚未发送",sending:"送达待确认",unknown:"送达未知"}[p.status]||"未知"}</strong> ${e(p.text)}</p>`).join("")}${x.parts.some(p=>p.status==="pending")?button("补发未发送的后续","delivery-resume","small","",`data-id="${e(x.id)}"`):""}</article>`).join("") || '<p>当前会话没有未完成的发送记录。</p>'}</details>`;
  }
  async function handleAction(action,target){
    if(action==="culture-page"){state.culturePage.offset=Number(target.dataset.offset);await renderPage();return true;}
    if(action==="learning-all"){
      if(target.dataset.kind==="memory" || (!target.dataset.kind && state.page==="memory"))state.memoryAll=!(state.memoryAll !== false);
      else state.learningAll=!state.learningAll;
      await renderPage();return true;
    }
    if(action==="recheck-refresh"){await renderPage();return true;}
    if(action==="recheck-start"){
      const texts=rechecks[target.dataset.kind]||rechecks.memory;
      await confirmAction(`现在${texts.title}？`,texts.start,async()=>{await api(texts.path,{method:"POST",body:{}});toast("已开始复核");},"开始复核");return true;
    }
    if(action==="recheck-revert"){
      const texts=rechecks[target.dataset.kind]||rechecks.memory;
      await confirmAction("撤销上次复核？",texts.revert,async()=>{const done=await api(`${texts.path}/revert`,{method:"POST",body:{run_id:target.dataset.run}});toast(`已撤销 ${done.restored} 条`);},"撤销复核");return true;
    }
    if(action==="delivery-resume"){
      await confirmAction("补发尚未发送的后续段落？","已确认和送达未知的段落均不会重发。权限或来源已变化时会拒绝补发。",async()=>{await api(`/api/delivery/${encodeURIComponent(target.dataset.id)}/resume`,{method:"POST",body:{confirm:true}});},"补发后续");return true;
    }
    return false;
  }
  async function handleSubmit(kind,form){
    if(kind!=="learning-policy")return false;
    const value=getForm(form),section=form.dataset.kind==="memory"?"memory":"language";
    if(section==="memory")for(const key of ["extraction_messages","extraction_idle_seconds","daily_extractions"])value[key]=Number(value[key]);
    else for(const key of ["pending_expire_days","pending_digest_days"])if(key in value)value[key]=Number(value[key]);
    await api("/api/learning/policy",{method:"PUT",body:{[section]:value}});await bootstrap();toast("学习设置已保存");return true;
  }
  return {panel,deliveryPanel,handleAction,handleSubmit};
})();
