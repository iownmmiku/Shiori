"use strict";

// All bot behavior lives behind one navigation entry. Existing form handlers
// are shared with settings, so credentials and validation have one code path.
(() => {
  const experience = window.ShioriExperience;
  const library = experience.renderPersonas, settingsPage = experience.renderSettings;
  function section(html, id) {
    const template=document.createElement("template");template.innerHTML=html;
    return template.content.querySelector(`#${id}`)?.outerHTML || "";
  }
  function enhanceQQ(html) {
    const template=document.createElement("template");template.innerHTML=html;
    const grid=template.content.querySelector('#onebot-fields>.form-grid');
    if(grid){
      const lists=['owner_ids','allowed_groups'].map(name=>grid.querySelector(`[name="${name}"]`)?.closest('.field')).filter(Boolean);
      const details=document.createElement('details');details.className='details';details.innerHTML='<summary>手动连接（远端连接器或高级设置）</summary>';grid.replaceWith(details);details.append(grid);details.after(...lists);
    }
    return template.innerHTML;
  }
  experience.renderSettings=async()=>{
    const template=document.createElement('template');template.innerHTML=await settingsPage();
    template.content.querySelector('.settings-aside')?.remove();
    for(const id of ['model-section','providers-section','routing-section','updates-section','qq-section','identity-section','identity-names-section','computer-section','admins-section','output-section','planner-budget-section','memory-settings-section','context-section','exploration-section','prescreen-section','image-captions-section','topic-starter-section','injection-section','mood-section'])template.content.querySelector('#'+id)?.remove();
    template.content.querySelectorAll('section').forEach(node=>{if(node.querySelector('[data-form="routing"],[data-form="provider"]'))node.remove();});
    template.content.querySelectorAll('.settings-foldout').forEach(node=>{if(!node.querySelector('section,form'))node.remove();});
    return template.innerHTML.replace('<h1>设置与连接</h1>','<h1>系统设置</h1>').replace('<p>模型、QQ、预算和本地数据。</p>','<p>登录与远程入口、预算和本地数据。</p>').replace('<div class="settings-main">','<div class="settings-main"><section class="panel settings-section"><h2>机器人配置已集中到一页</h2><p>名称、人格、回复、QQ 接入和电脑权限都在这里调整。</p>'+button('打开机器人配置','go-persona','primary','settings')+'</section>');
  };
  async function openingReport(){
    const rows=await api("/api/topic-starter");
    const when=value=>value?new Date(value).toLocaleString("zh-CN",{hour12:false}):"—";
    const cards=rows.sort((a,b)=>Number(b.private)-Number(a.private)||b.score-a.score).map(r=>{
      const rate=r.samples?Math.round(100*r.replies/r.samples)+"%":"暂无样本";
      const history=(r.history||[]).map(h=>[when(h.at),h.motive,h.topic].map(e).join(" · ")).join("<br>");
      const notes=[r.motive,...(r.basis||[])].filter(Boolean).map(e).join(" · ");
      const peak=r.peak==null?"尚未形成规律":r.peak*3+"–"+(r.peak+1)*3+" 时";
      return `<article class="panel settings-section">
        <div class="section-title"><div><h3>${r.private?"私聊":"群聊"} · ${e(r.scope_id.split(":").pop())}</h3>
        <p>${e(r.reason)} · 开场意愿 ${r.score}/100</p></div>
        ${r.motive?button("生成预览","opening-preview","primary","",`data-id="${e(r.scope_id)}"`):""}</div>
        <p>${notes}</p><p>上次开场 ${when(r.last)}　最早可开场 ${when(r.earliest)}</p>
        <p>常聊时段 ${peak}　额外等待 ${r.delay||0} 分钟</p>
        <p>开场 ${r.starts||0} 次　回应率 ${rate}（${r.replies||0}/${r.samples||0}）　有回应时平均收到 ${r.replies?(r.turns/r.replies).toFixed(1):"—"} 条　${r.tokens} Token</p>
        ${history?`<details><summary>最近开场</summary><p>${history}</p></details>`:""}
      </article>`;
    }).join("");
    return `<section class="panel settings-section"><div class="section-title"><h2>会话与效果</h2>${button("刷新","bot-tab","ghost","",'data-id="openings"')}</div>
      <p>按最近 30 天内的最近 200 条消息估算。开场后两小时内收到消息算回应，未满两小时且无人回应的暂不计入。群聊统计包含其他讨论。Token 含预览。</p>
      <p>意愿分用于候选排序，实际发送还需通过权限和时间检查。预览会调用模型，确认后才会发出。</p></section>${cards||'<p>暂无符合权限的 QQ 会话。</p>'}`;
  }

  experience.renderPersonas=async()=>{
    // Tabs by what the settings are for. Older names (reply, computer) open their new home.
    const tabs=[["basic","基本"],["models","模型"],["talk","开口与接话"],["openings","主动聊天"],["style","说话方式"],["memory","记忆与知识"],["qq","QQ 连接"],["safety","安全与管理"],["search","网页搜索"],["personas","人格库"],["stickers","表情包"]];
    const renamed={reply:"talk",computer:"safety"}, wanted=renamed[state.botTab] || state.botTab || "basic";
    const tab=tabs.some(([id])=>id===wanted) ? wanted : "basic", features=window.ShioriFeatures;
    state.botTab=tab;
    let body;
    if(tab==="basic")body=await experience.profilePanel()+features.identityNamesSection()+timeAwarenessSection()+`<section class="panel settings-section"><h2>默认聊天模型</h2><p>${e(configuredModel().model || "尚未配置")}</p>${button("配置模型与供应商","go-model-sources","primary","spark")}</section>`;
    else if(tab==="models")body=await window.ShioriBotModels.render();
    else if(tab==="search")body=await window.ShioriWebSearch.render();
    else if(tab==="openings")body=features.topicStarterSection()+await openingReport();
    else if(tab==="talk")body=identitySection()+features.topicStarterSection()+features.imageCaptionSection()+`<details class="panel settings-section advanced-settings"><summary>高级 · 判断频率与开销（Planner 调用保护、快速预筛）</summary>${plannerSection()+features.prescreenSection()}</details>`;
    else if(tab==="style")body=features.debounceSection()+outputSection()+features.moodSection();
    else if(tab==="memory"){
      const settings=await settingsPage();
      body=section(settings,"memory-settings-section")+section(settings,"context-section")+explorationSection();
    }else if(tab==="stickers")body=await window.ShioriStickers.render();
    else if(tab==="personas")body=await library();
    else {
      const settings=enhanceQQ(await settingsPage());
      body=tab==="qq"?section(settings,"qq-section"):section(settings,"admins-section")+alertsSection()+features.injectionSection()+section(settings,"computer-section");
    }
    return heading("","机器人配置","新聊天默认使用这份配置，个别聊天可以单独调整。",button("快速入门","setup","","spark"))+`<nav class="bot-config-tabs" aria-label="机器人配置分类">${tabs.map(([id,title])=>button(title,"bot-tab",id===tab?"primary":"ghost","",`data-id="${id}" aria-pressed="${id===tab}"`)).join("")}</nav><div class="bot-config-body">${body}</div>`;
  };
  const originalAction=experience.handleAction;
  experience.handleAction=async(action,target)=>{
    if(action==="opening-preview"){
      const scope_id=target.dataset.id;
      target.disabled=true;
      try{
        const draft=await api("/api/topic-starter/preview",{method:"POST",body:{scope_id}});
        await confirmAction("确认发送到 "+scope_id+"？",draft.text,async()=>{
          await api("/api/topic-starter/send",{method:"POST",body:{scope_id,token:draft.token}});
          toast("主动开场已送达");
          await renderPage();
        },"发送本条");
      }finally{target.disabled=false;}
      return true;
    }
    if(action==="bot-tab"){state.botTab=target.dataset.id;await renderPage();return true;}
    if(action==="bot-default"){state.botTab="basic";await navigate("persona");return true;}
    if(action==="scope-inherit"){
      await api('/api/scopes/'+encodeURIComponent(target.dataset.id)+'/inherit',{method:'POST',body:{}});
      toast("已恢复默认机器人配置；记忆与聊天记录保留");await bootstrap();return true;
    }
    if(action==="scope-admission"){
      const id=target.dataset.id, item=state.scopes.find(s=>s.id===id), blocked=target.dataset.blocked==="true";
      if(!item)throw new Error("聊天已不存在，请刷新。");
      if(!id.startsWith("web:")){
        const [platform,kind,account]=id.split(":"), key=platform==="qqofficial"?"qq_official":"onebot", cfg=state.settings[key] || {};
        const list=(cfg.chat_policy || "blacklist")==="blacklist" ? "blocked_" : "allowed_";
        const field=list+(kind==="group"?"groups":"users"), values=new Set(cfg[field] || []);
        const add=list==="blocked_"?!blocked:blocked;
        if(add)values.add(account);else values.delete(account);
        await api('/api/settings',{method:'PUT',body:{[key]:{[field]:[...values]}}});
      }
      await api('/api/scopes/'+encodeURIComponent(id),{method:'PUT',body:{enabled:blocked}});
      toast(blocked?"已允许此聊天":"已屏蔽此聊天");await bootstrap();return true;
    }
    if(action==="qq-settings"){state.botTab="qq";await navigate("persona");return true;}
    if(action==="computer-settings"){state.botTab="safety";await navigate("persona");return true;}
    return originalAction(action,target);
  };
})();
