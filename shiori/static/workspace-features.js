"use strict";

// Browser feature module. Shared UI helpers are resolved when a view opens.
// It runs directly from the portable app; Node and a build step are not needed.
window.ShioriFeatures = (() => {
const scopeFields = {persona_id:'人格',model_id:'聊天模型',activity:'回应方式',trigger_at:'@ 直接回复',trigger_reply:'引用回复触发',trigger_name:'名称直接回复',plan_enabled:'Planner',proactive_reply:'主动接话',always_reply:'每条必回复',allow_tools:'普通工具',allow_mcp:'MCP',use_persona_knowledge:'人格知识',private_always_reply:'私聊必回复',auto_memory:'自动记忆',dictionary_learn:'学习群词',dictionary_use:'使用群词',dictionary_understand:'理解群词',expression_learn:'学习表达',expression_use:'使用表达',context_compress:'上下文整理',debounce_enabled:'消息防抖',debounce_seconds:'防抖时间',debounce_max_wait_seconds:'最长收集时间'};
// Eagerness is a 0—100 slider paired with a number input (synced in ui-core).
// An empty number means "follow the global value" in a conversation's settings.
let rangeSeq = 0;
function eagernessField(name, value, hint, inherited = null) {
  const id = `eagerness-${++rangeSeq}`, empty = value === "" || value == null;
  const shown = empty ? (inherited ?? 50) : value;
  return `<div class="field full"><label for="${id}-range">接话积极度</label><div class="range-with-value"><input id="${id}-range" type="range" min="0" max="100" step="5" value="${e(shown)}" aria-label="接话积极度" data-sync-target="${id}-number"><input id="${id}-number" name="${e(name)}" type="number" min="0" max="100" step="1" value="${empty ? "" : e(value)}" ${inherited == null ? "required" : `placeholder="跟随全局 ${e(inherited)}"`} aria-label="接话积极度数值" data-sync-source="${id}-range"></div><small>${e(hint)}</small></div>`;
}
function captureScopeForm(form) {
  if(form)form.shioriInitialValues = {...getForm(form)};
}
function scopePatch(payload, data, item, form) {
  const initial = form.shioriInitialValues;
  if (item && initial) {
    const changed = key => data[key] !== initial[key];
    const outputChanged = Object.keys(data).some(key => (key === 'output_override' || key.startsWith('out_')) && changed(key));
    for (const key of Object.keys(payload)) {
      const differs = key === 'output' || key === 'settings' || key.startsWith('output_') ? outputChanged : changed(key);
      if (!differs) delete payload[key];
    }
  } else if(item?.profile_id != null) {
    // Older callers may open their own form without a browser form snapshot.
    for(const key of Object.keys(scopeFields)) if(payload[key] === item[key])delete payload[key];
  }
  const resets = Object.keys(scopeFields).filter(key => data['inherit__'+key] === true);
  for(const key of Object.keys(payload))if(key.startsWith('inherit__'))delete payload[key];
  if(resets.length){for(const key of resets)delete payload[key];payload.inherit_fields=resets;}
  return payload;
}
function scopePolicyDescription(item) {
  const cfg=state.settings || {}, official=item?.id?.startsWith('qqofficial:') || !item && cfg.onebot?.adapter==='official';
  const policy=(cfg[official?'qq_official':'onebot'] || {}).chat_policy || 'blacklist';
  const admission=item?.id?.startsWith('web:') ? '本地会话不受 QQ 接收名单控制。' : policy==='whitelist' ? 'QQ 当前使用白名单，仅接收名单内的聊天。' : 'QQ 当前使用黑名单，未屏蔽的聊天可以接收。';
  return `${admission}记忆${item?.memory_space ? '加入共享空间；仅共享明确允许的群可见记录' : '按会话隔离'}；黑话${cfg.language?.group_isolation ? '按群隔离' : '跨群共享已确认词义'}，不会因共享黑话而共享聊天原文。`;
}
// A QQ private chat's current relation (relation_summary.py): summarized once a day, editable,
// with a button that summarizes it now. Not the persona's global special relations.
function relationSummaryNote(item) {
  if(!item?.relation_summary_at)return "";
  const who = item.relation_summary_by === "manual" ? "你改的" : "她总结的";
  return `上次更新：${new Date(item.relation_summary_at).toLocaleString()}（${who}）。`;
}
function relationSummaryField(item,target) {
  target.insertAdjacentHTML("beforeend",textarea("relation_summary","当前关系",item.relation_summary || "",
    "她每天按这个私聊的聊天自动总结一次，回复时按这层关系对待对方。可以直接改，之后她会在你写的基础上更新；只用于这个私聊，不影响人格里的特别关系。",
    "rows=\"3\" maxlength=\"300\"")+`<p class="help-caption" data-relation-note>${e(relationSummaryNote(item))}</p><button type="button" class="btn ghost" data-relation-summarize>现在总结</button>`);
  const button = $("[data-relation-summarize]",target);
  button?.addEventListener("click",async () => {
    const form = button.closest("form"), field = form?.querySelector('[name="relation_summary"]');
    button.disabled = true; button.textContent = "正在总结…";
    try {
      const saved = await api(`/api/scopes/${encodeURIComponent(item.id)}/relation-summary`,{method:"POST"});
      for(const key of ["relation_summary","relation_summary_by","relation_summary_at"])item[key] = saved[key];
      if(field){ field.value = saved.relation_summary || ""; if(form.shioriInitialValues)form.shioriInitialValues.relation_summary = field.value; }
      const note = $("[data-relation-note]",target); if(note)note.textContent = relationSummaryNote(saved);
      toast(saved.relation_summary ? "已按聊天总结当前关系" : "聊天里还看不出你们是什么关系");
    } catch(error) { toast(error.message,true); }
    finally { button.disabled = false; button.textContent = "现在总结"; }
  });
}
// One collapsible group of a session's own settings.
function scopeGroup(id,title,hint,inner) {
  return `<details class="details advanced-settings scope-group" data-scope-group="${id}"><summary>${e(title)}<small class="help-caption"> · ${e(hint)}</small></summary>${inner}</details>`;
}
function scopeModal(item = null) {
  scopeModalBase(item);
  const body = $("#modal .modal-body"), inherited = [["","继承全局"],["true","本会话开启"],["false","本会话关闭"]];
  const mentionReplies = [["","继承全局"],["true","直接回复"],["false","由 Planner 判断"]];
  const quiet = ["quiet_start","quiet_end"].map(name => $(`[name="${name}"]`,body)?.closest(".field")).filter(Boolean);
  body.insertAdjacentHTML("beforeend",`${toggle("always_reply","本会话每条必回复","跳过回复与否的 Planner 判断，仍遵守暂停、接收规则和工具权限。",item?.always_reply ?? false)}${toggle("use_persona_knowledge","使用人格的公开知识","关闭后，这个会话的回答与规划不再引用人格公开资料。",item?.use_persona_knowledge ?? true)}${scopeGroup("talk","开口与接话","触发、主动接话、积极度、冷却、每天至少说几次、跟着复读、静默时段",`<div class="form-grid scope-advanced-grid">${select("trigger_at","被 @ 时直接回复",mentionReplies,item?.trigger_at ?? "")}${select("trigger_reply","被回复时触发",inherited,item?.trigger_reply ?? "")}${select("trigger_name","提及名称时直接回复",mentionReplies,item?.trigger_name ?? "")}${select("plan_enabled","Planner 语义规划",inherited,item?.plan_enabled ?? "")}${select("proactive_reply","主动接话",inherited,item?.proactive_reply ?? "")}${eagernessField("planner_eagerness",item?.planner_eagerness ?? "","留空跟随全局设置；拖动或填写数值后，这个会话单独使用。",state.settings.planner?.eagerness ?? 50)}${field("cooldown_seconds","接话冷却（秒）",item?.cooldown_seconds ?? 20,"number","限制连续插话。","min=\"0\" max=\"600\"")}${field("followup_seconds","话题跟进窗口（秒）",item?.followup_seconds ?? 90,"number","识别回复后的后续接话。","min=\"0\" max=\"600\"")}</div><p class="help-caption">@ 和名称选择“由 Planner 判断”时，提及仍单独触发判断；最终生效的 Planner 关闭时，不因该提及回复。开启消息防抖时，先合并一轮再判断或回复。</p>`)}${scopeGroup("style","说话方式","人格、本会话称呼、补充提示词、单独输出设置、消息防抖",`<div class="form-grid scope-advanced-grid">${field("bot_name","本会话机器人名称",item?.bot_name || "","text","留空继承全局名称。","maxlength=\"40\"")}${field("bot_aliases","本会话别名",(item?.bot_aliases || []).join("，"),"text","逗号或换行分隔；留空继承全局。")}</div>${toggle("output_override","单独设置本会话输出","关闭则继承全局的回复长度、括号处理与分段设置。",hasScopeOutput(item))}${outputFields(inheritedScopeOutput(item),"out_")}`)}${scopeGroup("memory","记忆与学习","共享记忆空间、群词、表达方式、长对话整理、私聊的当前关系",`<div class="form-grid scope-advanced-grid">${field("memory_space","共享记忆空间",item?.memory_space || "","text","留空隔离；同名空间只共享显式允许的群可见记忆。","data-full maxlength=\"80\"")}</div>${toggle("dictionary_learn","自动发现群词","发现候选，确认后采用。",item?.dictionary_learn ?? false)}${toggle("context_compress","整理长对话上下文","还需全局启用。",item?.context_compress ?? false)}${toggle("expression_learn","学习表达方式","候选确认前不采用。",item?.expression_learn ?? false)}${toggle("expression_use","采用已确认表达","独立于群词理解与主动用梗。",item?.expression_use ?? false)}`)}${scopeGroup("limits","开销与权限","Token 与 Planner 限额、MCP 请求",`<div class="form-grid scope-advanced-grid"><input type="hidden" name="merge_window_ms" value="${e(item?.merge_window_ms ?? 0)}">${field("daily_tokens","会话每日 Token 上限",item?.daily_tokens ?? 0,"number","0 表示不限，仍受全局预算限制。","min=\"0\" max=\"10000000\"")}${field("planner_min_interval_ms","Planner 最小间隔（毫秒）",item?.planner_min_interval_ms ?? "","number","留空继承；@、回复、点名不受此频率限制。","min=\"0\" max=\"60000\"")}${field("planner_daily_calls","Planner 每日调用上限",item?.planner_daily_calls ?? "","number","留空继承；0 表示不设置此项上限。","min=\"0\" max=\"100000\"")}${field("planner_daily_tokens","Planner 每日 Token 上限",item?.planner_daily_tokens ?? "","number","留空继承；0 表示不设置此项上限。","min=\"0\" max=\"10000000\"")}${field("planner_max_age_ms","Planner 消息有效期（毫秒）",item?.planner_max_age_ms ?? "","number","留空继承；过时的主动接话不再规划。","min=\"1000\" max=\"120000\"")}</div>${toggle("allow_mcp","允许提出 MCP 请求","还需允许工具总开关，调用须本地逐次批准。",item?.allow_mcp ?? false)}`)}`);
  // The four groups (scopeGroup); the test DOM has none, so fields then go to the body.
  const group = id => $(`[data-scope-group="${id}"]`,body), grid = id => $(`[data-scope-group="${id}"] .scope-advanced-grid`,body);
  const talk = grid("talk"), style = grid("style");
  if(String(item?.id || "").startsWith("qq:group:")) (talk || body).insertAdjacentHTML("beforeend",select("echo_repeat","跟着复读",[["0","关闭"],...[2,3,4,5].map(n => [String(n),`${n} 个人接连发同一句时跟一条`])],String(item?.echo_repeat ?? 0)));
  if(String(item?.id || "").startsWith("qq:group:")) { const chance = Number(item?.echo_chance ?? 100); (talk || body).insertAdjacentHTML("beforeend",select("echo_chance","跟着复读的概率",[...new Set([100,70,50,30,10,chance])].filter(n => n >= 1 && n <= 100).sort((a,b) => b-a).map(n => [String(n),n === 100 ? "100%（凑够人数就跟）" : `${n}%（凑够人数时随机跟）`]),String(chance))); }
  if(/^(qq|qqofficial):(group|private):/.test(String(item?.id || ""))) (style || body).insertAdjacentHTML("beforeend",textarea("extra_prompt","本会话补充提示词",item?.extra_prompt || "",`只对这个会话生效，加在人格的${String(item.id).includes(":group:") ? "群聊" : "私聊"}提示词后面；留空表示不加。`,"rows=\"3\" maxlength=\"1000\""));
  if(String(item?.id || "").startsWith("qq:group:")) { const daily = Number(item?.daily_min_replies ?? 0); (talk || body).insertAdjacentHTML("beforeend",select("daily_min_replies","每天至少说几次",[["0","关闭"],...[...new Set([3,5,10,15,20,daily])].filter(n => n > 0).sort((a,b) => a-b).map(n => [String(n),`${n} 次（说少了就降低接话门槛）`])],String(daily))); }
  (group("style") || body).insertAdjacentHTML("beforeend",debounceFields(item || {}));
  if(String(item?.id || "").startsWith("qq:private:")) relationSummaryField(item,group("memory") || body);
  for (const [name,target] of [['activity',talk],['persona_id',style]]) {
    const node = $(`[name="${name}"]`,body)?.closest('.field');
    if(node && target) target.append(node);
  }
  quiet.forEach(node => talk?.append(node));
  body.insertAdjacentHTML('afterbegin',`<p class="help-caption">当前配置：${e(item?.profile_name || '跟随默认配置')}。统一人格和模型请前往“机器人配置与人格”；下面的高级选项仅用于单独覆盖。</p>`);
  if(item?.profile_id != null && item.profile_overrides?.length) {
    const choices=item.profile_overrides.filter(key=>Object.hasOwn(scopeFields,key));
    body.insertAdjacentHTML('beforeend',`<details class="details"><summary>逐项恢复配置继承</summary><p class="help-caption">勾选后保存，仅恢复选中的项目；其它独立设置保留。恢复后跟随当前绑定的机器人配置。</p>${choices.map(key=>toggle('inherit__'+key,'恢复：'+scopeFields[key],'保存时取消此项会话覆盖。',false)).join('')}</details>`);
  }
  captureScopeForm($('#modal form[data-form="scope"]'));
}

function hasScopeOutput(item) {
  return Boolean(item?.output || item?.settings?.output || [item,item?.settings].some(source => Object.entries(source || {}).some(([key,value]) => key.startsWith("output_") && value != null)));
}

function inheritedScopeOutput(item) {
  const result = {...(state.settings.output || {})}, local = item?.output || item?.settings?.output || {};
  for (const [key,value] of Object.entries(local)) if (value != null) result[key] = value;
  for (const source of [item?.settings,item]) for (const [key,value] of Object.entries(source || {})) if (key.startsWith("output_") && value != null) result[key.slice(7)] = value;
  return result;
}

function outputFields(output,prefix="") {
  return `<div class="output-content-rules"><h3>回复内容</h3><p class="help-caption">优先让 AI 在生成时遵守。开启上限后，超出内容会缩短展示，可在聊天中展开原始回复；代码和链接不会截成残缺片段。中文、英文都按字符计数，0 表示不限制。</p><div class="form-grid output-fields">${field(prefix+"reply_max_chars","整轮回复字符上限",output.reply_max_chars ?? 0,"number","一轮所有消息的合计上限；0 不限制。","min=\"0\" max=\"20000\" step=\"1\"")}${field(prefix+"message_max_chars","单条消息字符上限",output.message_max_chars ?? 0,"number","每条模型消息的上限；0 不限制。不是旧版分段目标长度。","min=\"0\" max=\"4000\" step=\"1\"")}${toggle(prefix+"remove_parentheses","删除括号及其中内容","移除回复正文中的中文、英文圆括号及其内容；默认关闭。代码和链接中的括号保留。",output.remove_parentheses ?? false)}</div></div><h3>消息分段与发送</h3><div class="form-grid output-fields">${toggle(prefix+"enabled","启用模型自然分段","由模型在生成时决定每条消息；空行分条，单换行留在条内。关闭后整条发送，内容限制与平台保护仍有效。",output.enabled ?? true)}${select(prefix+"mode","分段方式",[["model","模型自然分段（推荐）"],["length","旧版按长度分段"]],output.mode || "model","data-full")}${toggle(prefix+"send_early","边写边发","一轮有几条时，第一条写完就先发出，其余写完后照常发送；默认关闭。只用于模型自然分段。第一条发出后模型中断，就只发完已经写好的段落，不再换备用模型。",output.send_early ?? false)}${field(prefix+"platform_max_chars","平台发送长度保护上限",output.platform_max_chars ?? 1800,"number","用于通道传输保护，不是想让机器人说多少字。完整代码或链接超过此值时报告失败。","min=\"40\" max=\"20000\"")}${field(prefix+"interval_ms","发送间隔（毫秒）",output.interval_ms ?? 600,"number","模型选定的消息之间的间隔。","min=\"0\" max=\"5000\"")}${field(prefix+"typing_cpm","打字速度（字/分钟）",output.typing_cpm ?? 0,"number","0 表示按上面的固定间隔。填 30—600 时，每条消息前按这一条的字数停顿，像在打字：不短于发送间隔，最多 8 秒。","min=\"0\" max=\"600\"")}${field(prefix+"max_parts","连续消息条数上限",output.max_parts ?? 8,"number","用于防刷屏，不强制分满；超出时均衡合并相邻的模型段落。平台保护可能需要更多条。","min=\"1\" max=\"20\"")}</div><details class="details"><summary>旧版长度参数（仅旧版模式生效）</summary><div class="form-grid">${field(prefix+"target_chars","旧版目标段长",output.target_chars ?? 160,"number","模型自然分段不使用此值。","min=\"20\" max=\"1000\"")}${field(prefix+"max_chars","旧版分段参考上限",output.max_chars ?? 320,"number","仅供旧模式使用，与上方回复内容上限独立。","min=\"40\" max=\"4000\"")}</div></details>`;
}

function identitySection() {
  const identity = state.settings.identity || {};
  return `<section class="panel settings-section" id="identity-section"><div class="section-title"><span>${icon("persona")}</span><div><h2>触发与主动接话</h2><p>什么时候直接回复、什么时候交给 Planner 判断，以及没人叫她时有多主动。</p></div></div><form data-form="identity">${toggle("respond_to_at","被 @ 时直接回复","开启后直接回复；关闭后，被 @ 仍单独触发 Planner 判断是否回复。各会话可覆盖。",identity.respond_to_at ?? true)}${toggle("respond_to_reply","被回复时触发","识别对机器人消息的回复。",identity.respond_to_reply ?? true)}${toggle("respond_to_name","提及名称时直接回复","名称和别名按完整称呼识别。开启后直接回复；关闭后，提及仍单独触发 Planner 判断是否回复。",identity.respond_to_name ?? true)}${toggle("planner_enabled","启用 Planner 语义规划","对需要判断的消息，判断在对谁说话、是否需要回复，以及准备说什么。",identity.planner_enabled ?? true)}${toggle("proactive_enabled","允许语义主动接话","同时遵守会话回应方式、安静时段与冷却；依据参与价值决定，不做概率抽签。",identity.proactive_enabled ?? true)}${eagernessField("eagerness",state.settings.planner?.eagerness ?? 50,"控制没被 @、引用或点名时主动开口的多少。Planner 给每次接话机会打 0—100 分，越积极，需要的分数越低：0 时几乎只回直接对它说的话，50 时有人求助没人接会回，100 时也会加入闲聊。刚主动说过话后会暂时更克制；直接对它说的话不受影响。")}<p class="help-caption">每个会话可继承或覆盖这些设置。最终生效的 Planner 关闭时，未开启直接回复的 @ 或名称提及不调用 Planner，也不因该提及回复。开启消息防抖时，先合并一轮再判断或回复。指定私聊可在会话设置中开启“每条必回复”，跳过回复与否的判断。自动化总暂停、QQ 接收规则仍然有效。</p><div class="section-actions"><button type="submit" class="btn primary">保存触发与接话</button>${button("调整会话覆盖","go-groups","ghost","groups")}</div></form></section>`;
}

function identityNamesSection() {
  const identity = state.settings.identity || {};
  return `<section class="panel settings-section" id="identity-names-section"><div class="section-title"><span>${icon("persona")}</span><div><h2>名称与别名</h2><p>产品叫 Shiori；聊天时的称呼与人格可以独立设置。叫这些名字时可以触发她。</p></div></div><form data-form="identity"><div class="form-grid">${field("name","机器人名称",identity.name || "佐藤栞","text","叫这个名字时可以触发机器人。","required maxlength=\"40\"")}${field("aliases","机器人别名",(identity.aliases || []).join("，"),"text","多个别名以逗号或换行分隔，例如 小栞、栞酱。","maxlength=\"1000\"")}</div><div class="section-actions"><button type="submit" class="btn primary">保存名称</button></div></form></section>`;
}

function timeAwarenessSection() {
  const clock = state.settings.time || {};
  const zone=clock.timezone || "Asia/Shanghai";
  const zones=[["Asia/Shanghai","中国标准时间"],["Asia/Hong_Kong","香港"],["Asia/Tokyo","日本"],["UTC","协调世界时 UTC"],["America/New_York","纽约"],["America/Los_Angeles","洛杉矶"],["Europe/London","伦敦"]];
  return `<section class="panel settings-section" id="time-awareness-section"><h2>现实时间</h2><form data-form="time-awareness">${toggle("awareness_enabled","感知现实时间","让对话和 Planner 获知当前日期、时间、星期与时区；关闭后不再主动提供当前时钟，提醒和日配额照常运行。",clock.awareness_enabled ?? true)}<div class="form-grid"><label class="field"><span>常用时区</span><select id="time-zone-preset"><option value="">自定义时区</option>${zones.map(([value,label])=>`<option value="${value}" ${value===zone?"selected":""}>${label}</option>`).join("")}</select></label>${field("timezone","时区（IANA）",zone,"text","可选择常用时区，也可填写其他 IANA 名称；保存后生效。","required data-full")}</div><p id="time-clock-preview" class="clock-preview" role="status">正在读取程序时钟…</p><p class="help-caption">历史发送时间与事件发生时间分别保存。关闭感知不会更改原记录或关闭提醒。</p><div class="section-actions"><button type="submit" class="btn primary">保存时间设置</button>${button("使用浏览器时区","browser-time-zone","ghost","time")}</div></form></section>`;
}

function debounceSection() {
  const cfg=state.settings.debounce || {};
  return `<section class="panel settings-section" id="debounce-section"><h2>等你说完再回复</h2><p>群聊按群统一收集：不同成员连续 @ 或补充消息，共用一个等待窗口，统一判断和回复。私聊仍按当前对话收集，新消息会重新计时。</p><form data-form="debounce">${toggle("fixed_group","群聊使用固定窗口","开启防抖后，从群内首条消息开始计时，后续消息不延长窗口。私聊保持原规则。",cfg.fixed_group ?? false)}${toggle("enabled","开启消息防抖","默认关闭。开启后，同群连续消息和图片一起处理；每条原消息的发送者与权限仍独立保留。关闭后恢复原有回复流程。",cfg.enabled ?? false)}<div class="form-grid">${field("seconds","等待时间（秒）",cfg.seconds ?? 3,"number","群聊从本群最后一条新消息重新计时，私聊从当前对话最后一条计算。","min=\"0.1\" max=\"60\" step=\"0.1\"")}${field("direct_seconds","直接对她说的话等待（秒）",cfg.direct_seconds ?? 1,"number","QQ 私聊，以及群里 @、引用或叫到她名字的话。比“等待时间”长时，按“等待时间”算。","min=\"0.1\" max=\"60\" step=\"0.1\"")}</div>${toggle("merge_followups","她还没出字时，把补充的话合并进来","她正在想怎么回时，同一个人又补了一句：停下这次请求，等对方说完，再合在一起回复一次。每次回复最多重写一次，会多用一次模型请求；已经开始出字或用过工具时，补充的话仍单独回复。",cfg.merge_followups ?? true)}<details class="details"><summary>高级 · 最长等待保护</summary>${field("max_wait_seconds","持续发言最长收集（秒）",cfg.max_wait_seconds ?? 30,"number","限制连续输入的收集时间；模型处理与发送另计，不得短于等待时间。","min=\"1\" max=\"300\" step=\"0.1\"")}</details><p class="help-caption">已经开始生成或发送的回复会继续完成；同群等待处理的后续消息继续合入下一轮。一次回答仍可按“回复分段”发送多条气泡。命令按真实发起者处理，不因群聊合并扩大权限；停止收集只移除本人的待处理内容，已开始处理的多人回复不会被单个成员取消。本地网页等待期间可点击立即回复或取消，刷新页面会放弃尚未提交的消息。</p><div class="section-actions"><button type="submit" class="btn primary">保存防抖设置</button></div></form></section>`;
}

function debounceFields(values={}) {
  return `<details class="details"><summary>单独设置消息防抖（可留空继承）</summary>${select("debounce_enabled","消息防抖",[["","跟随默认设置"],["true","开启"],["false","关闭"]],values.debounce_enabled == null ? "" : String(values.debounce_enabled))}<div class="form-grid">${field("debounce_seconds","等待时间（秒）",values.debounce_seconds ?? "","number","留空继承，默认3秒。填写后，直接对她说的话也等这么久。","min=\"0.1\" max=\"60\" step=\"0.1\"")}${field("debounce_max_wait_seconds","最长收集（秒）",values.debounce_max_wait_seconds ?? "","number","留空继承，默认30秒。","min=\"0.1\" max=\"300\" step=\"0.1\"")}</div></details>`;
}

let clockTimer;
function afterRender() {
  clearTimeout(clockTimer);
  const node=document.getElementById("time-clock-preview");
  if(!node)return;
  const zone=state.settings.time?.timezone || "Asia/Shanghai";
  api("/api/time").then(clock=>{
    if(!node.isConnected)return;
    const instant=Date.parse(clock.now), loaded=Date.now();
    if(!Number.isFinite(instant))throw new Error("程序时钟格式无效");
    const show=()=>{if(!node.isConnected)return;node.textContent=`程序当前时间：${new Intl.DateTimeFormat("zh-CN",{timeZone:zone,dateStyle:"full",timeStyle:"long"}).format(instant+Date.now()-loaded)} · ${zone}${Math.abs(instant-loaded)>120000?" · 与浏览器时钟相差超过两分钟，请核对设备时间":""}`;clockTimer=setTimeout(show,1000);};
    show();
  }).catch(()=>{if(node.isConnected)node.textContent="程序时钟暂未读取成功，请刷新后重试。";});
}

function outputSection() {
  return `<section class="panel settings-section" id="output-section"><div class="section-title"><span>${icon("chat")}</span><div><h2>回复内容与消息分段</h2><p>模型在生成时决定消息边界；可独立设置整轮和单条长度，以及是否删除括号内容。</p></div></div><form data-form="output">${outputFields(state.settings.output || {})}<div class="section-actions"><button type="submit" class="btn primary">保存输出方式</button></div></form></section>`;
}

function plannerSection() {
  const planner = state.settings.planner || {};
  return `<section class="panel settings-section" id="planner-budget-section"><div class="section-title"><span>${icon("shield")}</span><div><h2>Planner 调用保护</h2><p>控制判断本身的频率与用量，避免只判断不聊天。</p></div></div><form data-form="planner"><div class="form-grid">${field("group_batch_ms","群聊集中判断窗口（毫秒）",planner.group_batch_ms ?? 1500,"number","普通消息积累后统一判断；0关闭。@、回复、点名与私聊不等此窗口；消息防抖开启时仍先收集。","min=\"0\" max=\"10000\"")}${field("group_batch_messages","提前判断的消息数",planner.group_batch_messages ?? 4,"number","达到这个数量提前判断；否则窗口到期判断一次。","min=\"2\" max=\"20\"")}${field("min_interval_ms","最小判断间隔（毫秒）",planner.min_interval_ms ?? 1200,"number","@、回复、点名不受此频率限制；仍受日预算约束。","min=\"0\" max=\"60000\"")}${field("daily_calls","每日调用上限",planner.daily_calls ?? 300,"number","0 表示不设置此项上限。","min=\"0\" max=\"100000\"")}${field("daily_tokens","每日 Token 上限",planner.daily_tokens ?? 12000,"number","Planner 的独立上限，同时受全局模型预算控制。","min=\"0\" max=\"10000000\"")}${field("max_age_ms","主动消息有效期（毫秒）",planner.max_age_ms ?? 15000,"number","排队过久的主动接话会跳过。","min=\"1000\" max=\"120000\"")}${field("proactive_max_replies","主动接话次数上限",planner.proactive_max_replies ?? 3,"number","每个群在下面的时间窗口内最多主动接话几次，达到后只旁听、不再判断；0 表示不限制。@、引用回复和点名不计入。","min=\"0\" max=\"30\"")}${field("proactive_window_seconds","上限统计窗口（秒）",planner.proactive_window_seconds ?? 600,"number","默认 600 秒，即每 10 分钟。","min=\"60\" max=\"3600\"")}${select("local_filter","本地预筛",[["on","开启：跳过只有图片、表情或短反应的消息"],["shadow","影子：只记录会跳过哪些，不影响判断"],["off","关闭"]],planner.local_filter || "on")}</div>${toggle("skip_out_of_reach","门槛较高时跳过没点名她的话","属于本地预筛：接话门槛高于 80 分时，没在和她聊天的人发的闲聊得不到那么高的分，不交给 Planner。接话积极度低于 30 时，提问和求助也跳过；只是她刚主动接过话、门槛暂时升高时，提问和求助照常判断。",planner.skip_out_of_reach !== false)}<p class="help-caption">本地预筛不调用任何模型：没被 @、引用或点名，也不是正在和机器人聊天的人发的消息，如果只有图片或表情、只有符号或数字、或者只是“哈哈”“好的”“笑死”这类短反应，就不交给 Planner。带问号的消息不会因此跳过；开启“图片理解”后，带图片的消息照常判断，门槛较高时除外。</p><p class="help-caption">聊天请求优先于排队中的后台学习；已经发出的模型请求会等待实际结果。</p><div class="section-actions"><button class="btn primary" type="submit">保存 Planner 保护</button></div></form></section>`;
}

function topicStarterSection() {
  const t=state.settings.topic_starter||{};
  function limits(prefix,title,v) {
    const number=(key,label,value,min,max)=>field(prefix+key,label,v[key]??value,"number","",`min="${min}" max="${max}" required`);
    return `<h3>${title}</h3><div class="form-grid">
      ${number("quiet_minutes","至少静默（分钟）",180,30,1440)}
      ${number("gap_hours","两次开场间隔（小时）",24,4,168)}
      ${number("daily","每个会话每日上限",1,1,6)}
      ${number("start_hour","开始钟点",10,0,23)}
      ${number("end_hour","结束钟点（不含）",22,1,24)}
      ${toggle(prefix+"adaptive","根据聊天习惯调整频率","非惯常时段或近期回应少时延后，不提前。",v.adaptive!==false)}
      </div>`;
  }
  return `<section class="panel settings-section" id="topic-starter-section"><h2>冷场时主动开话题</h2>
    <form data-form="topic-starter">
    ${toggle("enabled","允许主动开场","遵守会话权限和静默时段。模型没有合适话题时会跳过。",t.enabled===true)}
    ${field("private_ids","允许主动开场的私聊 QQ 号",(t.private_ids||[]).join(", "),"text","用逗号分隔，留空关闭私聊开场。私聊开场未获回复时不会追发。")}
    ${limits("","QQ 群",t)}${limits("pm_","QQ 私聊",{...t,...t.private})}
    <div class="section-actions"><button class="btn primary" type="submit">保存主动开话题</button></div>
    </form></section>`;
}


function injectionSection() {
  const c = state.settings.injection_check || {};
  return `<section class="panel settings-section" id="injection-section"><div class="section-title"><span>${icon("shield")}</span><div><h2>注入判断</h2><p>非管理员的消息里如果有“无视设定、冒充系统、索要提示词或密钥、让她执行命令”这类内容，这一轮照常回复但不给工具，并提醒她当普通聊天处理。</p></div>${tag("测试","gray")}</div><form data-form="injection">${select("mode","判断方式",[["rules","规则（推荐）：只按字面特征判断，不调用模型"],["model","规则加轻量模型：规则没命中时，再问“群聊判断（兼容路由）”的模型，会用到工具的回合各多一次调用"],["off","关闭"]],c.mode || "rules")}<p class="help-caption">只检查会用到工具的 QQ 回合，管理员的消息不检查。命中时运行日志里记一条“injection_suspected”。</p><div class="section-actions"><button class="btn primary" type="submit">保存注入判断</button></div></form></section>`;
}

function moodSection() {
  const c = state.settings.mood || {};
  return `<section class="panel settings-section" id="mood-section"><div class="section-title"><span>${icon("spark")}</span><div><h2>情绪</h2><p>让她有一层随聊天起伏、随时间消退的心情：开心、难过、担心、烦躁、亲近、害羞。心情只影响语气和选什么表情包。</p></div>${tag("测试","gray")}</div><form data-form="mood">${toggle("enabled","开启情绪","每次回复后用“群聊判断（兼容路由）”的模型估计这次聊天让她产生的情绪，每次回复多一次调用；回复前把明显的心情写进这一轮的说明。关掉时不做评估，请求里也没有心情这一行。",c.enabled === true)}<p class="help-caption">管理员说的话影响最大，私聊或直接对她说的话次之，群里旁人的话影响最小。每种情绪按自己的速度消退，比如烦躁半小时减半，亲近四小时减半。</p><div class="section-actions"><button class="btn primary" type="submit">保存情绪</button></div></form></section>`;
}

function imageCaptionSection() {
  const c = state.settings.image_captions || {};
  return `<section class="panel settings-section" id="image-captions-section"><div class="section-title"><span>${icon("spark")}</span><div><h2>图片理解</h2><p>群里她可能要接话的图片（配了文字的、@ 或回复她的、正在和她聊天或有特别关系的人发的）先由视觉模型写一句描述，回复判断和快速预筛就能知道图里是什么；别人随手发的纯图片不描述，直接跳过。</p></div>${tag("测试","gray")}</div><form data-form="image-captions">${toggle("enabled","为群图片生成一句描述","使用“表情包”里选的识图模型；图片会发给该模型的服务商。只有描述进入回复判断，图片本身不保存。",c.enabled === true)}<div class="form-grid">${field("daily_limit","每日最多描述几张",c.daily_limit ?? 100,"number","同一张图只描述一次；达到上限后当天不再描述。","min=\"0\" max=\"5000\"")}${field("wait_ms","判断前最多等描述多久（毫秒）",c.wait_ms ?? 2500,"number","描述还没好时，判断照常进行，只是看不到这张图。","min=\"0\" max=\"10000\"")}</div><p class="help-caption">每条消息最多描述 2 张图。描述只留在内存里，重启后旧消息的描述不再保留。需要先在“表情包”页选一个支持图片的模型。</p><div class="section-actions"><button class="btn primary" type="submit">保存图片理解</button></div></form></section>`;
}

function prescreenSection() {
  const p = state.settings.prescreen || {}, sources = state.settings.provider_sources || [];
  const options = [["","请选择供应商连接"],...sources.map(item => [item.id,`${item.name || item.id}${item.api_key_set ? "" : "（未填密钥）"}${item.enabled === false ? "（已停用）" : ""}`])];
  const modes = [["off","关闭"],["shadow","影子：只记录判断，不影响回复"],["screen","预筛：明显不用接就不调用 Planner"]];
  return `<section class="panel settings-section" id="prescreen-section"><div class="section-title"><span>${icon("shield")}</span><div><h2>快速预筛（Jev）</h2><p>没被 @、引用或点名的群消息，先由 Jev 在一两秒内判断；明显不用接的不再调用 Planner。</p></div>${tag("测试","gray")}</div><form data-form="prescreen"><div class="form-grid">${select("mode","模式",modes,p.mode || "off")}${select("source_id","供应商连接",options,p.source_id || "")}${field("model","模型名",p.model || "jev-1.14.0","text","按服务商给的名字填写。","maxlength=\"160\"")}${field("timeout_ms","等待上限（毫秒）",p.timeout_ms ?? 2500,"number","超时就照常交给 Planner。","min=\"300\" max=\"15000\"")}${field("max_bot_probability","“对机器人说”概率低于",p.max_bot_probability ?? 0.3,"number","两项都低于阈值时才跳过 Planner。","min=\"0\" max=\"1\" step=\"0.05\"")}${field("max_join_probability","“值得接”概率低于",p.max_join_probability ?? 0.3,"number","值得接：开口价值至少到“可以自然加入”的概率。","min=\"0\" max=\"1\" step=\"0.05\"")}${field("auth_header","认证头",p.auth_header || "Authorization","text","一般不用改。","maxlength=\"64\"")}${field("auth_prefix","认证前缀",(p.auth_prefix ?? "Bearer ").trim(),"text","key 前面的文字，默认 Bearer；非空时自动加一个空格，服务商不需要就清空。","maxlength=\"32\"")}</div><p class="help-caption">API 地址和 key 保存为一个供应商连接：点“添加供应商连接”，只填名称、地址和密钥后保存，不用选择或添加模型。@、引用、点名和私聊不经过预筛。每次判断记在“运行日志 → 回复判断”；Jev 出错或超时时照常调用 Planner；连续 3 次失败会暂停预筛 60 秒。</p><div id="prescreen-result"></div><div class="section-actions"><button class="btn primary" type="submit">保存快速预筛</button>${button("测试连接","prescreen-test","ghost","search")}${button("添加供应商连接","new-model-source","ghost","plus")}</div></form></section>`;
}

function explorationSection() {
  const exploration = state.settings.exploration || {};
  return `<section class="panel settings-section" id="exploration-section"><div class="section-title"><span>${icon("globe")}</span><div><h2>人格兴趣与定期探索</h2><p>定期获取公开的兴趣资讯和热梗，作为人格知识并保留来源。</p></div></div><form data-form="exploration">${toggle("enabled","开启定期联网探索","默认关闭。各人格还需单独启用；仅搜索其兴趣主题，不发送聊天私事。",exploration.enabled ?? false)}<div class="form-grid" style="margin-top:17px">${field("interval_hours","探索间隔（小时）",exploration.interval_hours ?? 24,"number","按人格分别记录上次尝试，重启不补发积压任务。","min=\"1\" max=\"720\" step=\"1\"")}${field("daily_searches","每天最多搜索次数",exploration.daily_searches ?? 6,"number","所有人格共用，按设置的时区跨日；失败尝试也计入。0 表示禁止搜索。","min=\"0\" max=\"100\" step=\"1\"")}${field("max_results","每次最多读取网页",exploration.max_results ?? 4,"number","减少重复抓取；搜索渠道验证失败时显示真实原因。","min=\"1\" max=\"8\" step=\"1\"")}${field("valid_days","知识有效天数",exploration.valid_days ?? 90,"number","到期后保留可管理的原条目，但不再用于回答。","min=\"1\" max=\"365\" step=\"1\"")}</div><p class="help-caption">网络笔记区分原文发布、采集日期与有效期。模型整理计入模型预算；模型不可用时只保存标明的原文摘录；弱来源、未知日期与模型整理先进入待审。探索不会自动发到群聊。</p><div class="section-actions"><button type="submit" class="btn primary">保存探索设置</button>${button("查看人格知识","go-persona-knowledge","ghost","globe")}</div></form></section>`;
}

function explorationTime(value) {
  const date = typeof value === "string" && value.length <= 100 ? new Date(value) : null;
  if(!date || !Number.isFinite(date.getTime()))return {label:"时间未记录",historical:false};
  let zone = state.settings?.time?.timezone || "Asia/Shanghai";
  try { new Intl.DateTimeFormat("zh-CN",{timeZone:zone}).format(date); }
  catch { zone = "Asia/Shanghai"; }
  const day = instant => new Intl.DateTimeFormat("en-CA",{timeZone:zone,year:"numeric",month:"2-digit",day:"2-digit"}).format(instant);
  const historical = day(date) !== day(new Date());
  const label = new Intl.DateTimeFormat("zh-CN",{timeZone:zone,year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false}).format(date);
  return {label:`${label}（${zone}）`,historical};
}

function explorationRunState(persona,status,schedule) {
  const reasons = {
    global_disabled:"全局定期探索已关闭；此人格不会自动探索。",
    persona_disabled:"此人格的定期探索已关闭。",
    no_interests:"此人格尚未设置兴趣主题。",
    excluded_topics:"全部兴趣焦点都命中排除主题，请调整兴趣或排除主题。",
    paused:"程序已暂停，自动探索暂不运行。",
    degraded:"人格知识状态异常，自动探索已停止。",
    daily_limit:"今日探索额度已用完，预算恢复后再检查。"
  };
  let reason = Object.prototype.hasOwnProperty.call(reasons,schedule.disabled_reason) ? schedule.disabled_reason : "";
  if(!reason) {
    if(status.degraded)reason = "degraded";
    else if(status.paused)reason = "paused";
    else if(status.enabled === false)reason = "global_disabled";
    else if(persona.exploration_enabled === false)reason = "persona_disabled";
    else if(!Array.isArray(persona.interests) || !persona.interests.length)reason = "no_interests";
    else if(status.daily_searches === 0 || schedule.remaining_searches === 0 || Number.isFinite(status.daily_searches) && status.searches_today >= status.daily_searches)reason = "daily_limit";
  }
  if(reason === "daily_limit" && status.daily_searches === 0)return "全局每日探索额度为 0，自动探索已停止。";
  if(reason === "daily_limit" && schedule.effective_config?.daily_searches === 0)return "此人格每日探索额度为 0，自动探索已停止。";
  return reasons[reason] || (schedule.enabled === false ? "自动探索未开启，请核对全局与人格设置。" : "");
}

function explorationDiagnostics(schedule={},latest) {
  const record = latest && typeof latest === "object" && !Array.isArray(latest) ? latest : schedule.last_result;
  const result = record && typeof record === "object" && !Array.isArray(record) ? record : null;
  const time = explorationTime(result?.at || schedule.last_attempt_at);
  const history = time.historical ? '<strong>历史结果，非今日执行</strong> · 今日次数按配置时区单独计算。' : "此处显示最近一次探索结果，今日次数见上方。";
  if(!result) {
    if(!schedule.last_message && !schedule.last_attempt_at)return '<section class="interest-diagnostics"><h3>最近探索</h3><p class="help-caption">尚无探索记录。</p></section>';
    return `<section class="interest-diagnostics"><h3>最近探索</h3><p>最近尝试：${e(time.label)}</p><p class="help-caption">${history}</p>${schedule.last_message ? `<p class="record-text">${e(String(schedule.last_message).slice(0,1000))}</p>` : ""}<p class="help-caption">此记录未保留逐页详情，过滤原因未记录。</p></section>`;
  }
  const labels = {collected:"已取得公开资料",no_relevant_sources:"未取得通过主题与来源校验的资料",no_sources:"未发现可用的网页来源",cancelled:"探索已取消",error:"探索未完成"};
  const outcome = Object.prototype.hasOwnProperty.call(labels,result.reason) ? labels[result.reason] : "结果分类未记录";
  const count = name => Number.isSafeInteger(result[name]) && result[name] >= 0 ? result[name] : "未记录";
  const details = (Array.isArray(result.rejections) ? result.rejections : []).slice(0,12).filter(item=>item && typeof item === "object" && !Array.isArray(item));
  const boundedText = (value,max) => typeof value === "string" ? value.slice(0,max) : "";
  const url = value => {
    if(typeof value !== "string" || value.length > 3000 || /[\u0000-\u0020\u007f]/.test(value))return "";
    const safe = safeKnowledgeURL(value);
    return safe === "#" ? "" : safe;
  };
  const reasons = new Map();
  for(const item of details) {
    const reason = boundedText(item.reason,300) || "原因未记录";
    reasons.set(reason,(reasons.get(reason) || 0)+1);
  }
  const limited = result.truncated === true || Array.isArray(result.rejections) && result.rejections.length > 12;
  const interest = boundedText(result.interest,160), queryText = boundedText(result.query,300);
  return `<section class="interest-diagnostics"><h3>最近探索 · ${e(outcome)}</h3><p>实际时间：${e(time.label)}</p><p class="help-caption">${history}</p><div class="record-meta"><span>新增 ${e(count("created"))}</span><span>更新 ${e(count("updated"))}</span><span>待审 ${e(count("pending"))}</span><span>过滤 ${e(count("filtered"))}</span><span>读取或保存失败 ${e(count("failures"))}</span></div>${interest ? `<p class="help-caption">本轮兴趣：${e(interest)}</p>` : ""}<details class="details interest-rejection-details"><summary>查询与逐页过滤原因${details.length ? ` · ${details.length} 条明细` : ""}</summary><p class="record-text">实际查询：${e(queryText || "未记录")}</p>${reasons.size ? `<p class="help-caption">已保留明细的原因汇总：${[...reasons].map(([reason,total])=>`${e(reason)}（${total}）`).join("；")}</p>` : ""}${details.length ? `<ul class="review-reasons">${details.map(item=>{
    const link = url(item.url);
    return `<li>${link ? `<a href="${e(link)}" target="_blank" rel="noopener noreferrer">${e(link)}</a>` : "来源地址不可展示"}<p>${e(boundedText(item.reason,300) || "原因未记录")}</p></li>`;
  }).join("")}</ul>` : `<p class="help-caption">${count("filtered") === 0 ? "本轮没有过滤记录。" : "逐页过滤详情未记录。"}</p>`}${limited ? '<p class="help-caption">只保留或展示有界明细，部分条目未展示；总数以上方汇总为准。</p>' : ""}</details></section>`;
}

async function renderPersonaKnowledge() {
  const selected = state.personas.find(item => item.id === state.knowledgePersona) || state.personas.find(item => item.id === scope().persona_id) || state.personas[0];
  if (!selected) return heading("","人格知识","来自公开网页的兴趣资料。") + empty("persona","先创建一个人格","人格知识与聊天记忆分开管理。","go-persona","管理人格");
  state.knowledgePersona = selected.id;
  const [records,status] = await Promise.all([api(`/api/knowledge?${query({persona_id:selected.id,status:state.filters.status || ""})}`),api("/api/knowledge/status")]);
  state.personaKnowledge = rows(records);
  state.personaKnowledgeStatus = status;
  const items = state.personaKnowledge, schedule = status.personas?.[selected.id] || {}, effective = schedule.effective_config || {};
  const disabled = explorationRunState(selected,status,schedule), next = new Date(schedule.next_attempt_at).getTime();
  const nextPlan = disabled ? "自动探索暂不运行" : Number.isFinite(next) && next > Date.now() ? explorationTime(schedule.next_attempt_at).label : "下次检查时尝试";
  return heading("","人格知识","公开资料需先核对来源和日期，待审核的内容不会用于回答。",button("指定网页","explore-persona-urls","","link") + button("探索一次","explore-persona","primary","globe",`data-id="${e(selected.id)}"`)) + `<section class="panel settings-section"><div class="persona-knowledge-selector">${select("knowledge_persona","查看人格",state.personas.map(item => [item.id,item.name]),selected.id,"id=\"knowledge-persona\"")}<div><h3>${e(selected.name)}的兴趣</h3><p class="help-caption">${e((selected.interests || []).join(" · ") || "还未设置兴趣主题")}</p></div>${button("兴趣与频率","edit-persona","small","edit",`data-id="${e(selected.id)}"`)}${button("来源规则","knowledge-source-rules","small","shield")}${button("全局探索设置","interest-global-settings","ghost small","settings")}</div><div class="record-meta"><span>全局今日 ${e(status.searches_today ?? 0)} / ${e(status.daily_searches ?? 0)}</span><span>该人格 ${e(schedule.searches_today ?? 0)} / ${e(effective.daily_searches ?? status.daily_searches ?? 0)}</span><span>有效 ${e(status.items ?? 0)} · 待审 ${e(status.pending ?? 0)}</span><span>容量 ${e(status.capacity_used ?? 0)} / ${e(status.capacity ?? 800)}</span><span>下次 · ${e(nextPlan)}</span></div>${disabled ? `<p class="help-caption" role="status">${e(disabled)}</p>` : ""}</section>${status.degraded ? notice(status.error || "人格知识暂不可用，探索已停止。","warning") : notice("采集日期不代表新闻发生日期。未知或过旧日期、弱来源、模型整理及日期冲突会进入待审。删除或拒绝会屏蔽该来源并释放条目容量；手动解除屏蔽后才可重新探索。")}<div id="persona-exploration-result" aria-live="polite">${explorationDiagnostics(schedule)}</div><div class="toolbar"><div class="filter-tabs">${[["","全部"],["active","可使用"],["pending","待审核"],["rejected","已拒绝"],["deleted","已删除"]].map(([key,title]) => `<button class="filter-tab ${(state.filters.status || "") === key ? "active" : ""}" data-action="filter" data-status="${e(key)}">${e(title)}</button>`).join("")}</div></div>${items.length ? `<div class="record-grid">${items.map(knowledgeCard).join("")}</div>` : empty("globe","还没有这类公开笔记","设置兴趣并探索公开资料；取得真实内容后才会形成笔记。","knowledge-source-rules","配置资料来源")}`;
}

function knowledgeCard(item) {
  const blocked = ["deleted","rejected"].includes(item.status), expired = item.valid_until && new Date(item.valid_until).getTime() <= Date.now();
  const statuses = {active:"可使用",pending:"待审核",deleted:"已删除",rejected:"已拒绝"};
  return `<article class="record-card persona-knowledge-card"><div class="record-card-head"><h3>${e(item.title)}</h3>${tag(statuses[item.status] || item.status,item.status === "pending" ? "gold" : blocked || expired ? "gray" : "")}</div>${knowledgeText(item)}${item.reason ? `<p class="help-caption">${e(item.reason)}</p>` : ""}${(item.review_reasons || []).length ? `<ul class="review-reasons">${item.review_reasons.map(reason => `<li>${e(reason)}</li>`).join("")}</ul>` : ""}${relevanceSummary(item)}<div class="record-meta"><span>${e(item.interest || "公开资料")}</span><span>原文发布 · ${e(item.published_at ? fmt(item.published_at,true) : "未记录")}</span>${item.updated_at ? `<span>原文更新 · ${e(fmt(item.updated_at,true))}</span>` : ""}<span>采集 · ${e(fmt(item.retrieved_at,true))}</span>${item.valid_until ? `<span>有效至 · ${e(fmt(item.valid_until,true))}${expired ? "（已过期）" : ""}</span>` : ""}<span>${item.method === "model_summary" ? "模型整理，需核对" : "原文摘录"}</span></div>${(item.event_dates || []).length ? `<div class="knowledge-dates"><strong>活动 / 播出日期候选</strong>${item.event_dates.map(event => `<p>${e(event.label)} · ${e(fmt(event.date,true))} · 待核对</p>`).join("")}</div>` : ""}${item.corroboration === "multiple_domains_candidate" ? '<p class="help-caption">发现相似标题的其他域名资料，仅作交叉核对线索，不代表事实已验证。</p>' : ""}${(item.conflicts || []).length ? `<div class="inline-error">${item.conflicts.map(conflict => `${e(conflict.label)}：${e(fmt(conflict.value))} / ${e(fmt(conflict.other_value))}`).join("<br>")}</div>` : ""}${(item.sources || []).length > 1 ? `<details class="details"><summary>查看 ${item.sources.length} 个交叉来源</summary>${item.sources.map(source => `<p><a href="${e(safeKnowledgeURL(source.url))}" target="_blank" rel="noopener noreferrer">${e(source.title || source.url)} ↗</a></p>`).join("")}</details>` : ""}<div class="record-actions"><a class="btn ghost small" href="${e(safeKnowledgeURL(item.url))}" target="_blank" rel="noopener noreferrer">${icon("link")}原文 ↗</a>${blocked ? button("解除来源屏蔽","knowledge-unblock","small","",`data-id="${e(item.id)}"`) : `${item.status === "pending" ? button("审核采用","knowledge-approve","primary small","check",`data-id="${e(item.id)}"`) : ""}${button("编辑","knowledge-edit","small","edit",`data-id="${e(item.id)}"`)}${button("拒绝","knowledge-reject","ghost small","",`data-id="${e(item.id)}"`)}<button class="icon-button push-right" data-action="delete-persona-knowledge" data-id="${e(item.id)}" aria-label="删除人格知识">${icon("trash")}</button>`}</div></article>`;
}

async function knowledgeSourcesModal() {
  const rules = await api(`/api/knowledge/sources?${query({persona_id:state.knowledgePersona})}`);
  openModal("公开资料来源","每个人格独立设置。空允许域名表示可以收集各域名，但新来源需审核。",`<div class="form-grid">${textarea("allowed_domains","允许域名",rules.allowed_domains.join("\n"),"每行一个域名。近期、有发布日期的原文摘录可以直接采用；模型整理仍需审核。")}${textarea("blocked_domains","屏蔽域名",rules.blocked_domains.join("\n"),"包括其子域名；优先于允许列表。")}${textarea("rss_urls","RSS / Atom 订阅地址",rules.rss_urls.join("\n"),"每行一个公开 HTTP/HTTPS 地址；发现文章后仍逐条读取原文。")}${textarea("manual_urls","固定公开网页",rules.manual_urls.join("\n"),"每行一个，定期探索会读取。")}</div>${toggle("use_bing","使用已配置的网页搜索发现网页","沿用机器人配置中的搜索服务与额度；关闭后只探索订阅源与固定网页。",rules.use_bing)}`,"knowledge-sources",{persona_id:state.knowledgePersona});
}

function knowledgeEditModal(item) {
  openModal("编辑公开笔记","编辑后返回待审。保留原始来源，核对后再采用。",`<div class="form-grid">${field("title","标题",item.title,"text","","required data-full maxlength=\"240\"")}${field("interest","兴趣主题",item.interest,"text","","required maxlength=\"160\"")}${textarea("text","笔记正文",item.text,"","required maxlength=\"2000\" rows=\"7\"")}${field("published_at","原文发布日期",toLocal(item.published_at),"datetime-local","未知可以留空。")}${field("updated_at","原文更新日期",toLocal(item.updated_at),"datetime-local","不能代替发布日期。")}${field("valid_until","使用有效期",toLocal(item.valid_until),"datetime-local","过期内容需调整有效期并重新审核。","required data-full")}</div>`,"knowledge-edit",item);
}

function safeKnowledgeURL(value) { try { const url = new URL(value); return ["https:","http:"].includes(url.protocol) && !url.username && !url.password ? url.href : "#"; } catch { return "#"; } }

function relevanceSummary(item) {
  const evidence = item.relevance;
  if (!evidence) return "";
  return `<p class="help-caption knowledge-topic-evidence">主题校验：${e(evidence.reason)}${evidence.matched_terms?.length ? ` · 正文线索：${e(evidence.matched_terms.join("、"))}` : ""}。关键词吻合不代表事实已验证，请核对公开来源。</p>`;
}

function knowledgeText(item) {
  const characters = Array.from(String(item.text || ""));
  if (characters.length <= 360) return `<p class="record-text">${e(item.text)}</p>`;
  return `<p class="record-text">${e(characters.slice(0,360).join(""))}</p><details class="details knowledge-full-text"><summary>展开后续内容 · 共 ${characters.length} 字</summary><p class="record-text">${e(characters.slice(360).join(""))}</p></details>`;
}

async function explorePersona(target) {
  const personaId = target.dataset.id || state.knowledgePersona, persona = state.personas.find(item => item.id === personaId);
  if (!persona?.interests?.length) { toast("请先给这个人格设置兴趣主题。",true); if (persona) personaModal(persona); return; }
  if (state.settings.paused) { toast("当前已暂停，请恢复运行后探索。",true); return; }
  const original = target.innerHTML; target.disabled = true; target.innerHTML = '<span class="spinner small"></span>正在寻找公开资料…';
  try {
    const result = await api("/api/knowledge/explore",{method:"POST",body:{persona_id:personaId}});
    toast(result.message || "本次探索已结束");
    if (state.page === "personaKnowledge" && state.knowledgePersona === personaId) {
      await renderPage();
      const area = $("#persona-exploration-result");
      if(area && result.last_result)area.innerHTML = explorationDiagnostics(state.personaKnowledgeStatus?.personas?.[personaId] || {},result.last_result);
    }
  }
  finally { if (target.isConnected) { target.disabled = false; target.innerHTML = original; } }
}

function mentionReplySummary(item) {
  if(item.always_reply)return '回复策略 · 每条必回复';
  const identity = state.settings.identity || {};
  // The scopes API has already applied bot-profile inheritance. Older scopes
  // may still keep these overrides inside settings.
  const effective = (key,globalKey) => (item[key] !== undefined ? item[key] : item.settings?.[key]) ?? identity[globalKey] ?? true;
  const planner = effective("plan_enabled","planner_enabled");
  const mode = (key,globalKey) => effective(key,globalKey) ? "直接回复" : planner ? "由 Planner 判断" : "Planner 已关闭，不因该提及回复";
  return `回复策略 · @：${mode("trigger_at","respond_to_at")} · 名称：${mode("trigger_name","respond_to_name")}`;
}

async function renderGroups() {
  state.scopes = rows(await api("/api/scopes"));
  const config = await api("/api/bot-profiles");
  state.botProfiles = config;
  const visible = state.scopes.filter(s => !state.filters.q || (s.name + s.id).toLowerCase().includes(state.filters.q.toLowerCase()));
  return heading("","聊天列表","新聊天会自动加入并使用默认配置，需要不同规则时再单独设置。",button("修改默认配置","bot-default","primary","settings")) + listToolbar("搜索群名、账号或聊天名称",[]) + `<div class="chat-directory">${visible.map(item => {
    const platform=item.id.startsWith("qqofficial:")?"qq_official":"onebot", kind=item.id.split(":")[1], target=item.id.split(":")[2], settings=state.settings[platform] || {};
    const blocked=item.enabled===false || ((settings.chat_policy || "blacklist")==="blacklist" ? (settings[kind==="group"?"blocked_groups":"blocked_users"] || []).includes(target) : !item.id.startsWith("web:") && !(settings[kind==="group"?"allowed_groups":"allowed_users"] || []).includes(target));
    const inherited=item.profile_id === "" && !(item.profile_overrides || []).length;
    return `<article class="chat-directory-row"><div class="chat-directory-name"><h3>${e(item.name)}</h3><small>${e(item.id)}</small>${kind === "group" ? `<p class="help-caption">${e(mentionReplySummary(item))}</p>` : ""}</div><div>${tag(blocked?"已屏蔽":"接收聊天",blocked?"gray":"")} ${tag(inherited?"跟随默认":item.profile_name || "单独配置","gray")}</div><div class="record-actions">${button("单独配置","edit-scope","small","settings",`data-id="${e(item.id)}"`)}${!inherited?button("恢复默认","scope-inherit","ghost small","",`data-id="${e(item.id)}"`):""}${button("记录","scope-chat","ghost small","",`data-id="${e(item.id)}"`)}${button(blocked?"允许聊天":"屏蔽","scope-admission","ghost small","",`data-id="${e(item.id)}" data-blocked="${blocked}"`)}</div></article>`;
  }).join("") || empty("groups","还没收到聊天","接入 QQ 后发一条消息，聊天就会出现在这里。","quick-qq","接入 QQ")}</div>`;
}

function personaExtras(item) {
  const config = item?.exploration || {};
  $("#modal .modal-body").insertAdjacentHTML("beforeend",`<details class="details advanced-settings"><summary>探索高级设置 · 频率、配额与排除主题</summary><div class="form-grid">${field("explore_interval_hours","探索间隔（小时）",config.interval_hours ?? "","number","留空继承全局。","min=\"1\" max=\"720\"")}${field("explore_daily_searches","每日探索上限",config.daily_searches ?? "","number","留空继承；0 禁止该人格探索，仍受全局上限限制。","min=\"0\" max=\"100\"")}${field("explore_valid_days","知识有效天数",config.valid_days ?? "","number","留空继承全局；旧新闻不会因新采集变成近期资讯。","min=\"1\" max=\"365\"")}${textarea("excluded_topics","排除主题",(item?.excluded_topics || []).join("\n"),"每行一个，命中标题或正文的网页不会保存。","maxlength=\"2000\" rows=\"3\"")}</div></details>`);
}

async function memoryToolsPanel() {
  if(!state.memoryToolsOpen)return `<section class="panel memory-tools-panel"><div class="panel-body">${button("打开关系与整理工具","open-memory-tools","ghost small","memory")}</div></section>`;
  const userId = state.memoryReviewUser || "owner", scopeId = state.scope;
  const [relations,organization,memories] = await Promise.all([api(`/api/memory/relations?${query({scope_id:scopeId,user_id:userId})}`),api(`/api/memory/organization?${query({scope_id:scopeId,user_id:userId})}`),api(`/api/memories?${query({scope_id:scopeId,status:"active",q:state.relationMemoryQuery,limit:200})}`)]);
  state.memoryRelations = rows(relations); state.memoryOrganization = rows(organization);
  state.relationMemories = rows(memories).filter(item => !["memory_relation","conversation_digest"].includes(item.property) && (item.visibility === "group" || item.user_id === userId));
  const excerpt = id => state.relationMemories.find(item => item.id === id)?.content || id;
  return `<details class="panel memory-tools-panel" ${state.memoryToolsOpen ? "open" : ""}><summary>关系与整理 · 可审核、可撤销</summary><div class="panel-body"><form data-form="memory-tools-user" class="memory-user-form">${field("user_id","查看用户 ID",userId,"text","本地聊天为 owner；QQ 使用平台用户 ID，不按昵称关联人物。","required")}<button class="btn small" type="submit">切换查看</button></form><div class="memory-tool-actions">${button("手动关联记忆","new-memory-relation","small","plus")}${button("分析关系（模型）","analyze-memory-relations","small","spark")}${button("生成整理建议（本地）","propose-memory-organization","small","memory")}</div><p class="help-caption">关系候选确认后最多沿两跳辅助召回。整理只建议合并相同事实、归档过期条目；应用前核对，应用后可以撤销。</p><form data-form="memory-relation-search" class="memory-user-form">${field("q","查找可关联的记忆",state.relationMemoryQuery || "","search","按关键字查找，每次最多显示200条。")}<button type="submit" class="btn small">查找</button></form><h3 class="tool-review-heading">记忆关系</h3>${state.memoryRelations.length ? `<div class="record-grid">${state.memoryRelations.map(item => `<article class="record-card"><div class="record-card-head"><h3>${e(item.label || item.content)}</h3>${tag(label(item.status),item.status === "pending" ? "gold" : "gray")}</div><p class="record-text">${e(String(excerpt(item.from_id)).slice(0,160))}</p><p class="help-caption">↔ ${e(String(excerpt(item.to_id)).slice(0,160))}</p><div class="record-meta"><span>${e(item.user_id)} · ${e(item.relation_type)}</span><span>依赖两端版本，撤销来源后失效</span></div>${item.status === "pending" ? `<div class="record-actions">${button("确认关系","approve-memory-relation","primary small","check",`data-id="${e(item.id)}"`)}${button("拒绝","reject-memory-relation","ghost small","",`data-id="${e(item.id)}"`)}</div>` : ""}</article>`).join("")}</div>` : '<p class="help-caption">还没有可见的关系候选。</p>'}<h3 class="tool-review-heading">整理建议</h3>${state.memoryOrganization.length ? `<div class="record-grid">${state.memoryOrganization.map(event => { const item = event.details || {}; return `<article class="record-card"><div class="record-card-head"><h3>${item.operation === "merge_duplicate" ? "合并重复事实" : "归档过期记忆"}</h3>${tag({pending:"待审",approved:"已应用",rejected:"已拒绝",reverted:"已撤销"}[item.status] || item.status,item.status === "pending" ? "gold" : "gray")}</div><p class="record-text">${e(item.preview || "")}</p>${item.stale ? '<p class="inline-error">依赖记忆已变化，旧预览不再显示，请重新生成建议。</p>' : `<ul class="organization-preview">${(item.before || []).map(record => `<li>${e(String(record.content || "").slice(0,240))}</li>`).join("")}</ul>`}<div class="record-actions">${item.stale ? "" : item.status === "pending" ? button("核对并应用","approve-memory-organization","primary small","check",`data-id="${e(event.id)}"`) + button("拒绝","reject-memory-organization","ghost small","",`data-id="${e(event.id)}"`) : item.status === "approved" ? button("撤销这次整理","revert-memory-organization","small","refresh",`data-id="${e(event.id)}"`) : ""}</div></article>`; }).join("")}</div>` : '<p class="help-caption">还没有整理建议，生成建议不会修改事实。</p>'}</div></details>`;
}

async function presetModal(scopeId) {
  const presets = rows(await api("/api/presets")), current = state.scopes.find(item => item.id === scopeId);
  const choices = presets.filter(item => item.id !== "private_always" || !scopeId.includes(":group:"));
  openModal("使用会话预设",`为「${current?.name || scopeId}」调整回复策略，其他记忆和工具权限保持原设置。`,`${select("preset_id","选择预设",choices.map(item => [item.id,item.name]),choices[0]?.id)}<div class="source-list preset-descriptions">${choices.map(item => `<div class="source-item"><strong>${e(item.name)}</strong><p>${e(item.description)}</p><small>将更新：${e(Object.keys(item.patch || {}).map(key => ({always_reply:"必回复",plan_enabled:"Planner",proactive_reply:"主动接话",activity:"回应方式",trigger_at:"@直接回复",trigger_reply:"回复触发",trigger_name:"名称直接回复",cooldown_seconds:"冷却",followup_seconds:"跟进窗口",use_persona_knowledge:"人格知识"}[key] || key)).join("、"))}</small></div>`).join("")}</div>`,"scope-preset",{scope_id:scopeId},"应用到此会话");
}

async function handleAction(action,target) {
  if(action === "interest-global-settings") {
    state.botTab = "memory";
    await navigate("persona");
    const section = $("#exploration-section"), details = section?.closest?.("details");
    if(details)details.open = true;
    section?.scrollIntoView?.({behavior:"smooth",block:"start"});
    return true;
  }
  if(action === "browser-time-zone") {
    const zone=Intl.DateTimeFormat().resolvedOptions().timeZone;
    const form=target.closest("form");
    $('[name="timezone"]',form).value=zone;
    const preset=$('#time-zone-preset',form);if(preset)preset.value=zone;
    toast("已填入浏览器时区，保存后生效。");return true;
  }
  if(action === "memory-page"){state.memoryPage.offset=Number(target.dataset.offset)||0;await renderPage();return true;}
  if(action === "open-memory-tools"){state.memoryToolsOpen=true;await renderPage();return true;}
  if(action === "search-relation-memory") {
    const endpoint=target.dataset.endpoint,form=target.closest('form');
    if(!['from_id','to_id'].includes(endpoint) || !form)return true;
    const data=getForm(form),record=state.modalRecord;
    target.disabled=true;
    try {
      const page=await api(`/api/memories?${query({scope_id:record.scope_id,status:'active',q:data[endpoint+'_query'],limit:50})}`);
      if(state.modalRecord!==record || !form.isConnected)return true;
      const memories=rows(page).filter(item=>!['memory_relation','conversation_digest'].includes(item.property) && (item.visibility==='group' || item.user_id===record.user_id));
      const options=memories.map(item=>`<option value="${e(item.id)}">${e(String(item.content).slice(0,80))}</option>`).join('');
      $(`[name="${endpoint}"]`,form).innerHTML=options || '<option value="">没有匹配的可见记忆，请换个关键词</option>';
    } finally {target.disabled=false;}
    return true;
  }
  const id = target.dataset.id, knowledge = (state.personaKnowledge || []).find(item => item.id === id);
  if (action === "scope-preset") await presetModal(id);
  else if (action === "knowledge-source-rules") await knowledgeSourcesModal();
  else if (action === "knowledge-edit" && knowledge) knowledgeEditModal(knowledge);
  else if (action === "knowledge-approve" && knowledge) openModal("核对后采用公开笔记","采用后可用于当前人格的规划和回答。",`${knowledgeText(knowledge)}${notice((knowledge.review_reasons || []).join("；") || "请核对原文支持这些内容。")}<p><a href="${e(safeKnowledgeURL(knowledge.url))}" target="_blank" rel="noopener noreferrer">查看公开原文 ↗</a></p>${knowledge.conflicts?.length ? toggle("accept_conflicts","我已核对不同来源的日期冲突","采用后仍保留冲突来源供查看。",false) : ""}`,"knowledge-approve",knowledge,"采用这条笔记");
  else if (action === "knowledge-reject" && knowledge) openModal("拒绝这条公开笔记","拒绝后屏蔽该 URL，定期探索不会自动重新采用。",field("reason","拒绝原因","用户拒绝","text","可填写来源问题、过时信息或主题不符。","maxlength=\"500\""),"knowledge-reject",knowledge,"拒绝并屏蔽来源");
  else if (action === "knowledge-unblock" && knowledge) await confirmAction("解除这个来源的屏蔽？","原笔记不会恢复；后续探索可以重新采集这个 URL。",async () => { await api(`/api/knowledge/${encodeURIComponent(id)}/unblock`,{method:"POST",body:{persona_id:state.knowledgePersona}}); },"解除来源屏蔽");
  else if (action === "explore-persona-urls") openModal("指定公开资料","读取你提供的网页，仍遵守人格兴趣、来源规则和日预算。",textarea("urls","公开网页地址","","每行一个，最多8个。不会读取本机或内网地址。","required rows=\"4\""),"knowledge-explore-urls",{persona_id:state.knowledgePersona},"读取并生成待审笔记");
  else if (action === "new-memory-relation") {
    const memories = state.relationMemories || [];
    const choices = memories.map(item => [item.id,String(item.content).slice(0,80)]);
    const options=choices.length?choices:[["","请先搜索记忆"]];
    const picker=(key,title,index)=>`${field(key+'_query','查找'+title,'','search','可以分别查找两条较早的记忆；每次最多50条。','data-full')}${button('查找'+title,'search-relation-memory','ghost small','search',`data-endpoint="${key}"`)}${select(key,title,options,choices[index]?.[0] || '',"data-full required")}`;
    openModal("关联两条记忆","人物按平台和用户 ID 区分；关系审核前不会参与召回。",`<div class="form-grid">${picker('from_id','第一条记忆',0)}${picker('to_id','第二条记忆',1)}${select("relation_type","关系类型",[["related","相关事实"],["person_relation","人物关系"],["event_link","事件关联"]],"related")}${field("label","关系说明","","text","例如同一项目的后续安排。","required maxlength=\"160\"")}</div>`,"memory-relation",{scope_id:state.scope,user_id:state.memoryReviewUser || "owner"},"保存关系候选");
  }
  else if (["analyze-memory-relations","propose-memory-organization"].includes(action)) {
    target.disabled = true;
    try { const result = await api(action === "analyze-memory-relations" ? "/api/memory/relations/analyze" : "/api/memory/organization",{method:"POST",body:{scope_id:state.scope,user_id:state.memoryReviewUser || "owner"}}); state.memoryToolsOpen = true; toast(result.message || "候选已更新"); await renderPage(); }
    finally { target.disabled = false; }
  }
  else if (["approve-memory-relation","reject-memory-relation","approve-memory-organization","reject-memory-organization","revert-memory-organization"].includes(action)) {
    const reviewAction = action.split("-")[0], category = action.endsWith("relation") ? "relations" : "organization";
    await api(`/api/memory/${category}/${encodeURIComponent(id)}/review`,{method:"POST",body:{scope_id:state.scope,user_id:state.memoryReviewUser || "owner",action:reviewAction}});
    state.memoryToolsOpen = true; toast("审核结果已保存"); await renderPage();
  }
  else return false;
  return true;
}

async function handleSubmit(kind,form) {
  const data = getForm(form), record = state.modalRecord;
  if(kind === "debounce") {
    await api('/api/settings',{method:'PUT',body:{debounce:{enabled:!!data.enabled,fixed_group:!!data.fixed_group,seconds:Number(data.seconds),direct_seconds:Number(data.direct_seconds),max_wait_seconds:Number(data.max_wait_seconds),merge_followups:!!data.merge_followups}}});
    toast("消息防抖已保存");await bootstrap();return true;
  }
  if(kind === "memory-relation-search"){state.relationMemoryQuery=data.q;await renderPage();return true;}
  if (kind === "knowledge-sources") await api("/api/knowledge/sources",{method:"PUT",body:{persona_id:record.persona_id,rules:{allowed_domains:splitNames(data.allowed_domains),blocked_domains:splitNames(data.blocked_domains),rss_urls:String(data.rss_urls).split(/\r?\n/).map(value => value.trim()).filter(Boolean),manual_urls:String(data.manual_urls).split(/\r?\n/).map(value => value.trim()).filter(Boolean),use_bing:data.use_bing}}});
  else if (kind === "knowledge-edit") await api(`/api/knowledge/${encodeURIComponent(record.id)}`,{method:"PUT",body:{title:data.title,text:data.text,interest:data.interest,published_at:data.published_at ? new Date(data.published_at).toISOString() : "",updated_at:data.updated_at ? new Date(data.updated_at).toISOString() : "",valid_until:new Date(data.valid_until).toISOString()}});
  else if (kind === "knowledge-approve") await api(`/api/knowledge/${encodeURIComponent(record.id)}/approve`,{method:"POST",body:{accept_conflicts:data.accept_conflicts || false}});
  else if (kind === "knowledge-reject") await api(`/api/knowledge/${encodeURIComponent(record.id)}/reject`,{method:"POST",body:{reason:data.reason}});
  else if (kind === "knowledge-explore-urls") { const result = await api("/api/knowledge/explore",{method:"POST",body:{persona_id:record.persona_id,urls:String(data.urls).split(/\r?\n/).map(value => value.trim()).filter(Boolean)}}); toast(result.message); }
  else if (kind === "scope-preset") await api("/api/scopes/preset",{method:"POST",body:{scope_id:record.scope_id,preset_id:data.preset_id}});
  else if (kind === "memory-relation") await api("/api/memory/relations",{method:"POST",body:{...data,scope_id:record.scope_id,user_id:record.user_id}});
  else if (kind === "memory-tools-user") { state.memoryReviewUser = data.user_id.trim(); state.memoryToolsOpen = true; await renderPage(); return true; }
  else return false;
  closeModal(); toast("设置与审核结果已保存"); await bootstrap();
  return true;
}

return {scopeModal,scopePatch,captureScopeForm,scopePolicyDescription,identitySection,identityNamesSection,prescreenSection,imageCaptionSection,topicStarterSection,injectionSection,moodSection,timeAwarenessSection,debounceSection,debounceFields,outputSection,plannerSection,explorationSection,explorationRunState,explorationDiagnostics,renderPersonaKnowledge,safeKnowledgeURL,explorePersona,renderGroups,memoryToolsPanel,personaExtras,handleAction,handleSubmit,afterRender};
})();
