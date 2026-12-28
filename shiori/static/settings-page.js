"use strict";

// Page functions use the shared authenticated shell; no page executes at load.
function modelTransportFields(model = {}) {
  return `<details class="details"><summary>流式接收与故障恢复</summary>${select("stream_mode","模型响应方式",[["auto","自动（优先流式，兼容普通响应）"],["on","流式"],["off","普通JSON"]],model.stream_mode || "auto")}${field("first_token_timeout_seconds","首次有效内容等待（秒）",model.first_token_timeout_seconds ?? 90,"number","心跳和空事件不算有效内容。","min=\"5\" max=\"600\"")}${field("total_timeout_seconds","整轮模型等待上限（秒）",model.total_timeout_seconds ?? 300,"number","包含排队与备用模型尝试；不会无限等待。","min=\"5\" max=\"1800\"")}${toggle("timeout_fallback","响应超时或断流后尝试备用模型","默认关闭。原请求可能仍被收费；开启允许额外消费。已执行工具的续答及电脑任务不会自动重放。开启后，较短的首次有效内容等待只用于能换备用的初次聊天、Planner 和总结；图片描述等其他任务仍至少等 90 秒。",!!model.timeout_fallback)}</details>`;
}

// One shared advanced-parameter block, used by the default/settings model form
// and by the model-catalog editor. Numbers carry the form name; ranges stay
// anonymous and are paired through data-sync attributes handled in ui-core.js.
function advancedModelFields(model = {}) {
  const item = model || {};
  const uid = `advanced-${++fieldId}`;
  const pair = (name,title,value,min,max,step,hint) => {
    const rangeId = `${uid}-${name}-range`, numberId = `${uid}-${name}-number`;
    return `<div class="field"><label for="${rangeId}">${e(title)}</label><div class="range-with-value"><input id="${rangeId}" type="range" min="${e(min)}" max="${e(max)}" step="${e(step)}" value="${e(value)}" aria-label="${e(title)}" data-sync-target="${numberId}"><input id="${numberId}" name="${name}" type="number" min="${e(min)}" max="${e(max)}" step="${e(step)}" value="${e(value)}" aria-label="${e(title)}" data-sync-source="${rangeId}"></div><small>${e(hint)}</small></div>`;
  };
  return `<div class="form-grid advanced-parameters">${pair("temperature","对话温度",item.temperature ?? .7,"0","2","0.1","数值越高回答越发散；默认 0.7。")}${pair("top_p","Top-p",item.top_p ?? 1,"0","1","0.01","按累计概率截取候选；默认 1。")}${pair("max_tokens","最大 Tokens",item.max_tokens ?? 0,"0","100000","1","0 表示不额外限制；设置后聊天按该额度发送，其他任务最多使用该上限。")}${select("reasoning_effort","思考强度",[["","未指定"],["low","low"],["medium","medium"],["high","high"],["max","max"]],item.reasoning_effort || "")}</div>${textarea("custom_params","自定义参数",JSON.stringify(item.custom_params || {},null,2),"发送到模型接口的额外 JSON 参数，须为 JSON 对象，例如 {\"seed\":7}；值可以是文字、数字、布尔值，或一层由这些值组成的对象，例如 {\"thinking\":{\"type\":\"disabled\"}}；不能覆盖模型、消息、工具或输出额度等核心字段。","rows=\"4\"")}`;
}

function settingsModelForm(model = {},wizard = false) {
  const advanced = !wizard ? advancedModelFields(model) : "";
  return `${!wizard ? modelTransportFields(model) : ""}<div class="form-grid">${field("base_url","API 地址",model.base_url || "https://api.openai.com/v1","url","填写兼容 OpenAI Chat Completions 的服务地址。","required data-full placeholder=\"https://…/v1\"")}${field("api_key","API 密钥","","password",model.api_key_set ? "已保存密钥。留空可继续使用当前密钥。" : "密钥只保存在本机，不会在页面中回显。","autocomplete=\"new-password\" data-full placeholder=\"sk-…\"")}${field("model","模型名称",model.model || "","text","与服务商提供的名称一致。","required data-full placeholder=\"输入模型名称\" list=\"model-list\"")}<datalist id="model-list"></datalist>${!wizard ? field("timeout_seconds","模型等待超时（秒）",model.timeout_seconds ?? 90,"number","默认90秒，可设5—600秒；较慢的模型或图片任务可适当增大。","min=\"5\" max=\"600\" step=\"1\"") + field("input_price","输入价格 / 百万 Token",model.input_price || 0,"number","填写人民币价格，用于本地费用估算。","min=\"0\" step=\"0.01\"") + field("output_price","输出价格 / 百万 Token",model.output_price || 0,"number","未配置单价时显示费用未知；实际账单以服务商为准。","min=\"0\" step=\"0.01\"") : ""}</div>${advanced}${toggle("vision","启用图片理解","仅当所选模型支持图片时开启。",model.vision)}`;
}

function chatAdmissionPanel(sectionName,prefix) {
  const cfg=state.settings[sectionName] || {}, policy=cfg.chat_policy === "whitelist" ? "whitelist" : "blacklist";
  const onebot=sectionName === "onebot", userName=onebot ? "owner_ids" : "allowed_users", groupName=onebot ? "allowed_groups" : "official_allowed_groups";
  const users=cfg.allowed_users || cfg.owner_ids || [], groups=cfg.allowed_groups || [];
  const summary=policy === "blacklist" ? "当前为黑名单：接收所有未屏蔽的聊天；空名单不限制聊天。" : "当前为白名单：仅接收下方指定聊天。切换为黑名单后会接收其他未屏蔽的聊天。";
  return `<section class="admission-policy" data-policy-prefix="${prefix}">${select(prefix+"_chat_policy","聊天接收规则",[["blacklist","黑名单：接收未屏蔽的聊天（默认）"],["whitelist","白名单：只接收指定聊天"]],policy,"data-full")}<p class="help-caption" data-admission-summary>${e(summary)}</p><div data-admission-mode="blacklist" ${policy === "blacklist" ? "" : "hidden"}>${textarea(prefix+"_blocked_users",onebot?"屏蔽的 QQ 号":"屏蔽的用户 OpenID",(cfg.blocked_users || []).join("\n"),"每行一个；留空不屏蔽任何用户。")}${textarea(prefix+"_blocked_groups",onebot?"屏蔽的 QQ 群号":"屏蔽的群 OpenID",(cfg.blocked_groups || []).join("\n"),"每行一个；未屏蔽的群自动接收，无需逐个添加。")}</div><div data-admission-mode="whitelist" ${policy === "whitelist" ? "" : "hidden"}>${textarea(userName,onebot?"允许私聊的 QQ 号":"允许的用户 OpenID",users.join("\n"),"仅接收列表中的用户。聊天权限不会授予管理员或电脑权限。")}${textarea(groupName,onebot?"允许的 QQ 群号":"允许的群 OpenID",groups.join("\n"),"每行一个；白名单模式下未列出的群不处理。")}</div><p class="help-caption">收到的聊天会自动出现在“群与会话”。是否回复由默认机器人配置决定；屏蔽/允许聊天不会授予电脑权限。</p>${onebot ? textarea("onebot_bot_accounts","群里的其他机器人",(cfg.bot_accounts || []).join("\n"),"填其他机器人的 QQ 号，每行一个。它们的消息仍作为上下文，回复判断会知道那是机器人；但 Shiori 不会回复它们，被它们 @ 也不回，避免机器人之间互相接话。") : ""}</section>`;
}

function updateAdmissionPolicy(target) {
  if(!/^(onebot|official)_chat_policy$/.test(target?.name || ""))return false;
  const panel=target.closest?.('[data-policy-prefix]');if(!panel)return false;
  const policy=target.value === "whitelist" ? "whitelist" : "blacklist";
  panel.querySelectorAll('[data-admission-mode]').forEach(node=>{node.hidden=node.dataset.admissionMode !== policy;});
  const summary=panel.querySelector('[data-admission-summary]');
  if(summary)summary.textContent=policy === "blacklist" ? "保存后接收所有未屏蔽的聊天；空名单不限制聊天。" : "保存后仅接收白名单中的聊天，未列出的聊天不处理。";
  return true;
}

async function renderSettingsBase() {
  const [settings,qq,events,usage,system,history] = await Promise.all([api("/api/settings"),api("/api/qq/status"),api("/api/events"),api("/api/usage"),api("/api/system"),api("/api/settings/history").catch(() => ({items:[]}))]);
  state.settings = settings; const model = settings.model || {}, onebot = settings.onebot || {}, official = settings.qq_official || {}, budget = settings.budget || {};
  const adapter = onebot.adapter || "napcat", connected = qq.connected === true || qq.status === "connected";
  return heading("","设置与连接","模型、QQ、预算和本地数据。") + `<div class="settings-layout"><div class="settings-main"><section class="panel settings-section" id="model-section"><div class="section-title"><span>${icon("spark")}</span><div><h2>语言模型</h2><p>对话、记忆和工具共用这套模型配置。</p></div>${tag(model.model ? "已配置" : "待连接",model.model ? "" : "gold")}</div><form data-form="model">${settingsModelForm(model)}<div class="section-actions"><button class="btn primary" type="submit">保存配置</button>${button("测试连接","test-model","","link")}${button("读取模型列表","list-models","ghost","refresh")}</div><div id="model-result" aria-live="polite"></div></form></section><section class="panel settings-section" id="qq-section"><div class="section-title"><span>${icon("groups")}</span><div><h2>QQ 接入</h2><p>选择连接方式，登录完成后再启用。</p></div>${tag(connected ? "已连接" : "未连接",connected ? "" : "gray")}</div><form data-form="qq"><div class="form-grid">${select("adapter","接入方式",[["napcat","NapCat · OneBot v11"],["snowluma","SnowLuma · OneBot v11"],["official","QQ 官方机器人"]],adapter,"data-full")}</div><div id="onebot-fields"><div class="help-caption" id="adapter-guide"></div>${toggle("enabled","启用 QQ 连接","按下方黑名单或白名单接收聊天；回复由统一配置决定。",onebot.enabled)}<div class="form-grid">${field("ws_url","正向 WebSocket 地址（可选）",onebot.ws_url || "","url","留空时使用反向 WebSocket 接入。","data-full placeholder=\"ws://127.0.0.1:3001\"")}${field("onebot_max_message_chars","OneBot 单条长度保护",onebot.max_message_chars ?? 0,"number","0 继承全局发送长度保护；本机保护值并非平台承诺。","data-full min=\"0\" max=\"20000\"")}${field("access_token","OneBot Access Token","","password",onebot.access_token_set ? "已保存，留空保持原值。" : "与 QQ 连接器中配置的 Token 一致。","data-full autocomplete=\"new-password\"")}</div>${chatAdmissionPanel("onebot","onebot")}<div class="code-block">反向 WebSocket 地址：\n${e((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/onebot/v11/ws")}</div><div class="section-actions"><button class="btn primary" type="submit">保存接入配置</button>${button("重新连接","qq-reconnect","","refresh")}</div></div><div id="official-fields"><p class="help-caption">在 QQ 开放平台创建机器人，使用 AppID 与 AppSecret。官方权限、可用场景及审核要求以平台为准。</p>${toggle("official_enabled","启用 QQ 官方机器人","使用官方接口接收与发送消息。",official.enabled)}${toggle("official_input_notify","私聊时显示“正在输入…”","写回复时先让对方看到“正在输入…”。只对私聊有效；平台没写明它算不算一次被动回复，回复次数紧张时别开。",official.input_notify === true)}<div class="form-grid">${field("app_id","AppID",official.app_id || "","text","QQ 开放平台的应用 ID。","data-full")}${field("official_max_message_chars","官方通道单条长度保护",official.max_message_chars ?? 0,"number","0 继承全局发送长度保护。","data-full min=\"0\" max=\"20000\"")}${field("app_secret","AppSecret","","password",official.app_secret_set ? "已保存，留空保持原值。" : "仅保存在本机，不回显。","data-full autocomplete=\"new-password\"")}</div>${chatAdmissionPanel("qq_official","official")}<div class="section-actions"><button class="btn primary" type="submit">保存接入配置</button>${button("验证官方凭据","test-official","","shield")}${button("重新连接","qq-reconnect","ghost","refresh")}</div></div><div id="qq-result" aria-live="polite"></div></form><details class="details"><summary>查看连接状态与接入提示</summary><div class="code-block">${e(JSON.stringify(qq,null,2))}</div><p class="help-caption">收到的聊天会自动进入「群与会话」，没有单独配置时继承默认机器人配置。无需逐个添加。NapCat 与 SnowLuma 需独立安装并完成 QQ 登录。</p><p class="help-caption"><a href="https://napneko.github.io/" target="_blank" rel="noopener noreferrer">NapCat 文档 ↗</a> · <a href="https://snowluma.github.io/" target="_blank" rel="noopener noreferrer">SnowLuma 文档 ↗</a> · <a href="https://q.qq.com/" target="_blank" rel="noopener noreferrer">QQ 开放平台 ↗</a></p></details></section><section class="panel settings-section"><div class="section-title"><span>${icon("shield")}</span><div><h2>预算与运行</h2><p>费用按填写的单价估算，实际账单以服务商为准。</p></div></div><form data-form="budget"><div class="form-grid">${field("daily_tokens","每日 Token 上限",budget.daily_tokens || 0,"number","0 表示不限。输入与输出 Token 合计。","min=\"0\" step=\"1\"")}${field("daily_cost","每日费用上限（元）",budget.daily_cost || 0,"number","0 表示不限；需要先填写模型单价。","min=\"0\" step=\"0.01\"")}</div>${toggle("paused","暂停自动回复","暂停后保留管理能力，适合维护与恢复期间。",settings.paused)}<div class="section-actions"><button class="btn primary" type="submit">保存预算与运行设置</button></div></form>${system.supported ? `<form data-form="system">${toggle("autostart","登录 Windows 后启动shiori","登录后在托盘运行，默认不开启。",system.autostart)}<div class="section-actions"><button class="btn" type="submit">保存开机启动设置</button></div></form>` : ""}</section><section class="panel settings-section"><div class="section-title"><span>${icon("memory")}</span><div><h2>备份与恢复</h2><p>导出或恢复本地数据库与设置。</p></div></div><p class="help-caption" style="margin-top:0">备份包含数据库与设置，不包含模型、OneBot 和官方机器人密钥。恢复会替换现有数据并暂停回复，之后请重新填写密钥。</p><div class="section-actions">${button("下载备份","download-backup","","download")}${button("从备份恢复","restore-backup","ghost","upload")}${button("退出Shiori","shutdown","ghost","stop")}</div></section><section class="panel settings-section"><div class="section-title"><span>${icon("clock")}</span><div><h2>最近用量与运行记录</h2><p>只展示真实记录，不填充演示数据。</p></div></div>${rows(usage).length ? `<div style="overflow:auto"><table class="usage-table"><thead><tr><th>时间</th><th>模型</th><th>输入</th><th>输出</th><th>费用</th></tr></thead><tbody>${rows(usage).slice(0,15).map(item => `<tr><td>${e(fmt(item.created_at))}</td><td>${e(item.model || "—")}</td><td>${number(item.input_tokens)}</td><td>${number(item.output_tokens)}</td><td>${window.ShioriExperience.costLabel(item)}</td></tr>`).join("")}</tbody></table></div>` : '<p class="help-caption">还没有模型调用记录。发送第一条消息后，用量会出现在这里。</p>'}<details class="details"><summary>查看运行记录（${rows(events).length}）</summary><div class="event-list">${rows(events).slice(0,30).map(item => `<div class="activity-item"><span class="activity-dot"></span><div class="activity-copy"><strong>${e(item.message || item.kind)}</strong><p>${e(item.kind)}</p></div><span class="activity-time">${e(fmt(item.created_at))}</span></div>`).join("") || '<p class="help-caption">暂无运行记录。</p>'}</div></details></section>${settingsHistorySection(history)}</div><aside class="settings-aside"><section class="panel"><div class="panel-head"><h2>运行状态</h2></div><div class="panel-body"><div class="connection-badge"><span class="status-dot ${state.boot?.setup_required ? "" : "online"}"></span>${state.boot?.setup_required ? "等待配置语言模型" : "本地服务正常运行"}</div><div class="info-pair"><span>版本</span><strong>${e(state.boot?.version || "0.1")}</strong></div><div class="info-pair"><span>QQ 接入</span><strong>${connected ? "在线" : "离线"}</strong></div><div class="info-pair"><span>今日估算费用</span><strong>${window.ShioriExperience.costLabel({cost:state.boot?.stats?.cost_today,cost_known:state.boot?.stats?.cost_known_today})}</strong></div><div class="info-pair"><span>会话空间</span><strong>${state.scopes.length} 个</strong></div></div></section><section class="panel"><div class="panel-head"><h2>第一次配置？</h2></div><div class="panel-body"><ol class="guide-list"><li>确认机器人的名称与别名，默认佐藤栞。</li><li>填写并测试模型，或先跳过使用本地功能。</li><li>选择 QQ 接入方式，默认黑名单可留空；只需屏蔽不想接收的聊天。</li></ol>${button("重新打开向导","setup","small","arrow")}</div></section><section class="panel"><div class="panel-head"><h2>数据留在本机</h2></div><div class="panel-body"><p>聊天记录、记忆、群词典与任务保存在本地。使用模型时，相关对话和召回内容会发送给你配置的模型服务。</p><p style="margin-top:12px">及时备份，也可以在各页面纠正、归档或删除记录。</p></div></section></aside></div>`;
}

function updateAdapterFields() {
  const adapter = $('[name="adapter"]')?.value || "napcat";
  if (!$("#onebot-fields")) return;
  $("#onebot-fields").hidden = adapter === "official"; $("#official-fields").hidden = adapter !== "official";
  $("#adapter-guide").textContent = adapter === "snowluma" ? "SnowLuma 支持 OneBot v11 正向 / 反向 WebSocket。请先启动 SnowLuma 并完成 QQ 登录。" : "请先启动 NapCat 并登录 QQ，再配置正向或反向 WebSocket。";
}

async function renderSettingsV02() {
  let html = await renderSettingsBase();
  const memory = state.settings.memory || {};
  const section = `<section class="panel settings-section" id="memory-settings-section"><div class="section-title"><span>${icon("memory")}</span><div><h2>记忆与检索能力</h2><p>默认使用基础检索，语义增强可按需开启。</p></div>${tag("可选增强","gray")}</div><p class="help-caption">嵌入模型现已集中到“机器人配置 → 模型 → 嵌入模型”，可直接添加、测试并启用。</p>${button("配置嵌入模型","open-embedding-models","primary","search")}<form data-form="memory-settings">${select("review_mode","自动记忆审核",[["automatic","明确可靠且无冲突的内容自动确认"],["manual","全部先审后用"]],memory.review_mode || "automatic")}${toggle("organization_enabled","定期生成记忆整理建议","只产生重复与过期建议，应用前仍需审核，可以撤销。",memory.organization_enabled ?? true)}${toggle("semantic_enabled","启用 Embedding 语义检索","使用同一服务地址与密钥，调用独立的 Embedding 模型。默认关闭。",memory.semantic_enabled ?? false)}<div class="form-grid" style="margin-top:17px">${field("embedding_model","Embedding 模型名",memory.embedding_model || "","text","与聊天模型分别设置。服务需支持 /embeddings。","data-full placeholder=\"填写服务商提供的嵌入模型名\"")}${field("embedding_price","Embedding 价格 / 百万 Token",memory.embedding_price || 0,"number","人民币估算价格，纳入预算统计。","min=\"0\" step=\"0.001\"")}${field("top_k","每次最多召回",memory.top_k || 5,"number","每次回复最多带上的记忆条数，默认 5；越多上下文越长。","min=\"1\" max=\"20\" step=\"1\"")}</div><p class="help-caption">自动审核仅接纳无冲突、有来源且置信度较高的事实、偏好与事件；冲突内容仍需确认。候选、归档与被替代记忆不参与正常召回。</p><div class="section-actions"><button class="btn primary" type="submit">保存记忆设置</button>${button("打开召回试验台","go-knowledge","ghost","search")}</div></form></section>`;
  html = html.replace('<section class="panel settings-section" id="qq-section">',`<details class="panel advanced-settings settings-foldout"><summary>高级设置 · 记忆与语义检索</summary>${section}</details>` + '<section class="panel settings-section" id="qq-section">');
  return html;
}

async function saveSettings(kind,form) {
  if (kind === 'resource-settings') return window.ShioriResources.handleSubmit(form);
  const data = getForm(form); let payload;
  if (kind === "system") { await api("/api/system",{method:"PUT",body:{autostart:data.autostart}}); toast("开机启动设置已保存"); await bootstrap(); return; }
  if (kind === "model" || kind === "wizard") payload = {model:modelPayload(form)};
  else if (kind === "budget") payload = {budget:{daily_tokens:Number(data.daily_tokens),daily_cost:Number(data.daily_cost)},paused:data.paused};
  else if (kind === "memory-settings") { if (data.semantic_enabled && !data.embedding_model.trim() && !state.settings.routing?.embedding) throw new Error("请填写独立的 Embedding 模型名，或先指定语义检索专用模型配置。"); payload = {memory:{semantic_enabled:data.semantic_enabled,embedding_model:data.embedding_model.trim(),embedding_price:Number(data.embedding_price),top_k:Number(data.top_k),review_mode:data.review_mode || "automatic",organization_enabled:data.organization_enabled}}; }
  else if (kind === "routing") { const routing = Object.fromEntries(Object.keys(routeNames).map(key => [key,data[key] || ""])); routing.fallback = [...new Set(Object.keys(data).filter(key => key.startsWith("fallback_")).sort((a,b) => Number(a.split("_")[1])-Number(b.split("_")[1])).map(key => data[key]).filter(Boolean))]; payload = {routing}; }
  else if (kind === "context-settings") { if (Number(data.keep_recent) >= Number(data.trigger_messages)) throw new Error("保留的近期消息数应少于触发消息数。"); payload = {context:{enabled:data.enabled,trigger_messages:Number(data.trigger_messages),max_chars:Number(data.max_chars),keep_recent:Number(data.keep_recent)}}; }
  else if (kind === "identity") {
    // Names and triggers are two forms now; each sends only its own fields (the server merges them).
    const identity = {};
    if (data.name !== undefined) { identity.name = data.name.trim(); identity.aliases = splitNames(data.aliases); }
    for (const key of ["respond_to_at","respond_to_reply","respond_to_name","planner_enabled","proactive_enabled"]) if (data[key] !== undefined) identity[key] = data[key];
    payload = {identity,...(data.eagerness!==undefined&&data.eagerness!==""?{planner:{eagerness:Number(data.eagerness)}}:{})};
  }
  else if (kind === "output") { if (Number(data.target_chars) > Number(data.max_chars)) throw new Error("目标长度不能大于单段最大长度。"); payload = {output:{enabled:data.enabled,mode:data.mode || "model",reply_max_chars:Number(data.reply_max_chars ?? 0),message_max_chars:Number(data.message_max_chars ?? 0),remove_parentheses:!!data.remove_parentheses,send_early:!!data.send_early,target_chars:Number(data.target_chars),max_chars:Number(data.max_chars),interval_ms:Number(data.interval_ms),typing_cpm:Number(data.typing_cpm ?? 0),max_parts:Number(data.max_parts),platform_max_chars:Number(data.platform_max_chars)}}; }
  else if (kind === "planner") { payload = {planner:{min_interval_ms:Number(data.min_interval_ms),daily_calls:Number(data.daily_calls),daily_tokens:Number(data.daily_tokens),max_age_ms:Number(data.max_age_ms),...(data.group_batch_ms!==undefined?{group_batch_ms:Number(data.group_batch_ms),group_batch_messages:Number(data.group_batch_messages)}:{}),...(data.proactive_max_replies!==undefined?{proactive_max_replies:Number(data.proactive_max_replies),proactive_window_seconds:Number(data.proactive_window_seconds)}:{}),...(data.local_filter!==undefined?{local_filter:String(data.local_filter)}:{}),...(data.skip_out_of_reach!==undefined?{skip_out_of_reach:data.skip_out_of_reach===true}:{})}}; }
  else if (kind === "prescreen") { if (data.mode !== "off" && !data.source_id) throw new Error("请先选择供应商连接；还没有的话，先到“机器人配置 → 模型”添加供应商。"); payload = {prescreen:prescreenPayload(data)}; }
  else if (kind === "topic-starter") {
    const policy=prefix=>{
      const v={adaptive:data[prefix+"adaptive"]===true};
      for(const key of ["daily","quiet_minutes","gap_hours","start_hour","end_hour"])v[key]=Number(data[prefix+key]);
      if(v.start_hour>=v.end_hour)throw new Error("开始钟点要早于结束钟点。");
      return v;
    };
    payload={topic_starter:{enabled:data.enabled===true,private_ids:String(data.private_ids??"").split(/[,，\s]+/).filter(Boolean),...policy(""),private:policy("pm_")}};
  }
  else if (kind === "injection") { payload = {injection_check:{mode:data.mode || "rules"}}; }
  else if (kind === "mood") { payload = {mood:{enabled:data.enabled === true}}; }
  else if (kind === "image-captions") { payload = {image_captions:{enabled:data.enabled === true,daily_limit:Number(data.daily_limit),wait_ms:Number(data.wait_ms)}}; }
  else if (kind === "alerts") { payload = {alerts:{enabled:data.enabled === true,model_failures:Number(data.model_failures),model_minutes:Number(data.model_minutes),repeat_minutes:Number(data.repeat_minutes)}}; }
  else if (kind === "exploration") { payload = {exploration:{enabled:data.enabled,interval_hours:Number(data.interval_hours),daily_searches:Number(data.daily_searches),max_results:Number(data.max_results),valid_days:Number(data.valid_days)}}; }
  else if (kind === "qq") {
    payload = {onebot:{adapter:data.adapter,enabled:data.adapter !== "official" && data.enabled,ws_url:data.ws_url,allowed_users:splitIds(data.owner_ids),allowed_groups:splitIds(data.allowed_groups),max_message_chars:Number(data.onebot_max_message_chars)},qq_official:{enabled:data.adapter === "official" && data.official_enabled,app_id:data.app_id,allowed_groups:splitIds(data.official_allowed_groups),allowed_users:splitIds(data.allowed_users),input_notify:data.official_input_notify === true,max_message_chars:Number(data.official_max_message_chars)}};
    for (const [key,prefix] of [["onebot","onebot"],["qq_official","official"]]) {
      payload[key].chat_policy = data[prefix + "_chat_policy"] || state.settings[key]?.chat_policy || "blacklist";
      payload[key].blocked_users = splitIds(data[prefix + "_blocked_users"] ?? (state.settings[key]?.blocked_users || []).join("\n"));
      payload[key].blocked_groups = splitIds(data[prefix + "_blocked_groups"] ?? (state.settings[key]?.blocked_groups || []).join("\n"));
    }
    if (data.onebot_bot_accounts !== undefined) payload.onebot.bot_accounts = splitIds(data.onebot_bot_accounts);
    if (data.access_token) payload.onebot.access_token = data.access_token;
    if (data.app_secret) payload.qq_official.app_secret = data.app_secret;
  }
  await api("/api/settings",{method:"PUT",body:payload});
  if (kind === "wizard") { closeModal(); sessionStorage.removeItem("shiori-wizard-skipped"); state.page = "chat"; localStorage.setItem("shiori-page","chat"); }
  toast("设置已保存"); await bootstrap();
}

function settingsHistorySection(history) {
  const items = (history && history.items) || [];
  const rows = items.slice(0,15).map(item => `<div class="admin-row"><div><strong>${e(fmt(item.replaced_at))} 之前的设置</strong><small>那次保存改了：${e((item.sections || []).join("、") || "未能判断")}${item.same_as_current ? " · 与当前设置相同" : ""}</small></div>${item.same_as_current ? "" : button("恢复到这一版","settings-restore","ghost small","",`data-id="${e(item.id)}"`)}</div>`).join("");
  return `<section class="panel settings-section" id="settings-history-section"><div class="section-title"><span>${icon("shield")}</span><div><h2>设置历史</h2><p>每次保存设置时，上一版留在本机；改错了可以整份恢复。</p></div></div>${rows || '<p class="help-caption">还没有历史版本，下次保存设置后会出现。</p>'}<p class="help-caption">最多保留 40 版，其中包含当时的密钥，只存在本机，不进入备份。恢复不改动“登录与远程入口”和更新授权；当前设置会先存进历史，可以再恢复回来。</p></section>`;
}

async function restoreSettings(target) {
  const id = target.dataset.id;
  await confirmAction("恢复到这一版设置？","全部设置（模型、供应商、QQ 连接、回复规则等）会回到这一版保存前的状态。当前设置会先存进历史。",async () => {
    await api(`/api/settings/history/${encodeURIComponent(id)}/restore`,{method:"POST",body:{}});
    toast("设置已恢复");
    await bootstrap();
  },"恢复");
}

function alertsSection() {
  return `<section class="panel settings-section" id="alerts-section"><div class="section-title"><span>${icon("shield")}</span><div><h2>故障提醒</h2><p>出问题时私聊 QQ 管理员，恢复后再发一条。</p></div></div>${alertsForm()}</section>`;
}

function alertsForm() {
  const a = state.settings.alerts || {};
  return `<form data-form="alerts">${toggle("enabled","故障时私聊提醒 QQ 管理员","模型或快速预筛连续调用失败、某项功能最近多数调用没成功（例如思考太久被截断）、QQ 连接中断后恢复、程序长时间卡住时发一条私聊，恢复后再发一条。只发固定格式的提示，不含聊天内容。",a.enabled === true)}<div class="form-grid">${field("model_failures","模型连续失败几次后提醒",a.model_failures ?? 5,"number","同一个模型（或快速预筛）连续失败达到这个次数。","min=\"2\" max=\"100\"")}${field("model_minutes","并且已持续（分钟）",a.model_minutes ?? 2,"number","避免偶发的一两次失败就打扰。","min=\"0\" max=\"120\"")}${field("repeat_minutes","同一问题再次提醒的间隔（分钟）",a.repeat_minutes ?? 30,"number","故障没恢复时每隔这么久再提醒一次；每天最多 20 条。","min=\"5\" max=\"1440\"")}</div><div id="alerts-result"></div><div class="section-actions"><button class="btn primary" type="submit">保存故障提醒</button>${button("发送测试提醒","alerts-test","ghost","search")}</div></form>`;
}

async function testAlerts(target) {
  const result = $("#alerts-result",target.closest("form"));
  target.disabled = true;
  try {
    const r = await api("/api/alerts/test",{method:"POST",body:{}});
    result.innerHTML = r.delivered
      ? `<div class="result-block">已发给 ${e(r.delivered)} 位管理员（共 ${e(r.recipients)} 位），请到 QQ 查看。</div>`
      : '<div class="modal-error">没有送达：请确认 QQ 已连接，且机器人和管理员互为好友。</div>';
  } catch (error) {
    result.innerHTML = `<div class="modal-error">${e(error.message || "发送失败")}</div>`;
  } finally { target.disabled = false; }
}

function prescreenPayload(data) {
  const prefix = String(data.auth_prefix || "").trim();
  return {mode:data.mode || "off",source_id:data.source_id || "",model:String(data.model || "").trim(),timeout_ms:Number(data.timeout_ms),
    max_bot_probability:Number(data.max_bot_probability),max_join_probability:Number(data.max_join_probability),
    auth_header:String(data.auth_header || "").trim() || "Authorization",auth_prefix:prefix ? prefix + " " : ""};
}

async function testPrescreen(target) {
  const form = target.closest("form"), result = $("#prescreen-result",form), data = prescreenPayload(getForm(form));
  if (!data.source_id) { result.innerHTML = '<div class="modal-error">请先选择供应商连接。</div>'; return; }
  result.innerHTML = '<div class="section-actions inline-spinner"><span class="spinner small"></span>正在用一段虚构对话测试（不发送群聊内容）…</div>';
  target.disabled = true;
  try {
    const r = await api("/api/prescreen/test",{method:"POST",body:{source_id:data.source_id,model:data.model,auth_header:data.auth_header,auth_prefix:data.auth_prefix,timeout_ms:data.timeout_ms}});
    result.innerHTML = r.ok
      ? `<div class="result-block">连接成功 · ${e(r.latency_ms)} ms · 应答模型 ${e(r.model || "—")}\n测试句“几点开始能看到啊，有人知道吗”：对机器人说 ${e(r.p_bot)}，值得接 ${e(r.p_join)}，对象 ${e(r.audience)}</div>`
      : `<div class="modal-error">未成功：${e(r.error || "未知错误")}${r.error_detail ? "\n" + e(r.error_detail) : ""}\n请求地址：${e(r.url || "")}</div>`;
    if (!r.ok) toast("快速预筛连接未成功",true);
  } catch (error) { result.innerHTML = `<div class="modal-error">${e(error.message)}</div>`; }
  finally { target.disabled = false; }
}

async function testModel(target) {
  const form = target.closest("form"), result = $("#model-result",form);
  result.innerHTML = '<div class="section-actions inline-spinner"><span class="spinner small"></span>正在连接真实模型服务…</div>';
  target.disabled = true;
  try { const response = await api("/api/model/test",{method:"POST",body:modelPayload(form)}); result.innerHTML = `<div class="result-block">${e(response.ok === false ? "连接未成功" : "连接成功")} · ${e(response.latency_ms ?? "—")} ms\n${e(response.reply || response.message || "模型服务已返回结果。")}</div>`; if (response.ok === false) toast("模型测试未成功",true); }
  catch (error) { result.innerHTML = `<div class="modal-error">${e(error.message)}</div>`; }
  finally { target.disabled = false; }
}

function providerOptions(defaultLabel = "使用默认模型", purpose = "chat") {
  return [["",defaultLabel],...(state.settings.providers || []).filter(item => item.model_type !== (purpose === "embedding" ? "chat" : "embedding")).map(item => [item.id,`${item.name} · ${item.model}${item.enabled === false ? "（已停用）" : ""}`])];
}

function providerSection(status) {
  const providers = (state.settings.providers || []).filter(item => !item.source_id), routing = state.settings.routing || {}, statuses = status.providers || [];
  return `<section class="panel settings-section" id="provider-section"><div class="section-title"><span>${icon("spark")}</span><div><h2>模型池与任务分工</h2><p>为不同任务指定模型，可以设置备用服务。</p></div>${button("添加模型配置","new-provider","small","plus")}</div>${providers.length ? `<div class="provider-grid">${providers.map(item => { const health = Array.isArray(statuses) ? statuses.find(value => value.id === item.id) || {} : statuses[item.id] || {}; return `<article class="provider-card"><div class="record-card-head"><div><h3>${e(item.name)}</h3><p class="provider-model mono">${e(item.model)}</p></div>${tag(item.enabled === false ? "已停用" : health.circuit_open ? "暂时熔断" : "已启用",health.circuit_open ? "red" : item.enabled === false ? "gray" : "")}</div><div class="provider-flags">${tag(item.vision ? "图片输入" : "文本","gray")}${tag(item.tools === false ? "工具关闭" : "允许工具","gray")}${tag(item.api_key_set ? "密钥已保存" : "未配置密钥","gray")}</div>${health.last_error ? `<p class="provider-error">${e(health.last_error)}</p>` : `<p class="help-caption">${health.last_success_at ? `最近成功 · ${e(fmt(health.last_success_at))}` : "尚无成功调用记录；启用状态不代表已验证连接。"}</p>`}<div class="record-actions">${button("编辑","edit-provider","small","edit",`data-id="${e(item.id)}"`)}${button("测试已保存配置","test-provider","ghost small","link",`data-id="${e(item.id)}"`)}<button class="icon-button push-right" data-action="delete-provider" data-id="${e(item.id)}" aria-label="删除模型配置">${icon("trash")}</button></div></article>`; }).join("")}</div>` : empty("spark","没有专用模型","默认模型已能使用全部基础功能。需要时再为聊天、记忆、判断或整理指定专用配置。","new-provider","添加第一个专用配置")}<form data-form="routing" class="routing-form"><h3>让每种任务，各得其所。</h3><div class="form-grid" style="margin-top:16px">${Object.entries(routeNames).map(([key,title]) => select(key,title,providerOptions(key === "embedding" ? "默认服务 + 独立嵌入模型名" : key === "distillation" ? "继承日常对话模型" : "使用下方默认模型",key),routing[key] || "")).join("")}</div><h3 style="margin:21px 0 8px">备用顺序</h3><p class="help-caption" style="margin:0 0 12px">调用遇到可重试的服务故障时，按顺序尝试。备用服务会接收同一份相关上下文，请只选择你愿意使用的服务。</p><div class="form-grid">${Array.from({length:3},(_,index) => select(`fallback_${index}`,`第 ${index + 1} 个备用`,providerOptions("不使用备用"),routing.fallback?.[index] || "")).join("")}</div><p class="help-caption">仅对限流、服务端错误与建连失败回退。密钥错误、预算限制或响应中途超时不会自动换服务。Embedding 指定配置后，使用该配置的模型名与输入单价。</p><div class="section-actions"><button type="submit" class="btn primary">保存任务分工</button>${button("查看路由状态","go-diagnostics","ghost","shield")}</div></form></section>`;
}

function providerModal(item = null) {
  const generatedId = `provider-${Date.now().toString(36)}`;
  const fields = settingsModelForm(item || {}).replace('list="model-list"',"").replace('<datalist id="model-list"></datalist>',"");
  openModal(item ? "编辑一套模型配置" : "添加一套模型配置","保存后，可在模型卡片测试真实连接，再把它安排给具体任务。",`<input type="hidden" name="id" value="${e(item?.id || generatedId)}"><div class="form-grid">${field("name","配置名称",item?.name || "","text","例如：日常聊天、轻量判断、资料整理。","required data-full maxlength=\"100\"")}</div><div style="margin-top:16px">${fields}</div>${toggle("enabled","启用这套配置","只有启用的配置才能参与正常路由。",item?.enabled ?? true)}${toggle("tools","允许工具调用","用于聊天或办事的配置需要支持工具调用。",item?.tools ?? true)}${item?.api_key_set ? toggle("clear_api_key","清除已保存密钥","勾选后删除当前密钥。留空密钥且不勾选则保持原值。",false) : ""}<p class="help-caption">连接测试使用已保存配置，修改后请先保存。此配置的内部标识：${e(item?.id || generatedId)}</p>`,"provider",item);
}

function providerArray() { return (state.settings.providers || []).map(item => { const clean = {...item}; delete clean.api_key; delete clean.api_key_set; return clean; }); }

async function saveProvider(form) {
  const data = getForm(form), providers = providerArray(), current = {id:data.id,name:data.name,...modelPayload(form),enabled:data.enabled,tools:data.tools};
  if (data.clear_api_key) current.clear_api_key = true;
  const index = providers.findIndex(item => item.id === data.id);
  if (index >= 0) providers[index] = current; else providers.push(current);
  await api("/api/settings",{method:"PUT",body:{providers}}); closeModal(); toast("模型配置已保存，可以测试连接并安排任务"); await bootstrap();
}

async function renderSettings() {
  const [base,status] = await Promise.all([renderSettingsV02(),api("/api/providers/status")]);
  state.providerStatus = status;
  const resources = window.ShioriResources?.render() || '';
  let html = base.replace('<section class="panel settings-section" id="model-section">',`<details class="panel advanced-settings settings-foldout"><summary>高级设置 · 多模型与任务分工</summary>${providerSection(status)}</details>` + '<section class="panel settings-section" id="model-section">');
  html = html.replace('备份包含数据库与设置，不包含模型、OneBot 和官方机器人密钥。','备份包含数据库、设置、人格知识及脱敏工具历史，不包含模型、MCP、OneBot 和官方机器人密钥。工具历史恢复后只供查看，不会重新执行。');
  html = html.replace('<h2>语言模型</h2>','<h2>默认模型</h2>').replace('对话、记忆和工具共用这套模型配置。','未指定专用配置的任务使用这套模型。已有默认配置可以继续使用。');
  html = html.replace('>Embedding 模型名</label>','>未指定路由时的 Embedding 模型名</label>').replace('与聊天模型分别设置。服务需支持 /embeddings。','未指定语义检索专用配置时，使用默认服务与此模型名。').replace('>Embedding 价格 / 百万 Token</label>','>未指定路由时的 Embedding 单价</label>');
  html = html.replace('使用同一服务地址与密钥，调用独立的 Embedding 模型。默认关闭。','使用指定的语义检索配置；未指定时采用默认服务与独立模型名。默认关闭。');
  const context = state.settings.context || {};
  const contextSection = `<section class="panel settings-section" id="context-section"><div class="section-title"><span>${icon("memory")}</span><div><h2>长对话上下文</h2><p>把较早的消息整理成带来源的摘要，节省上下文长度。</p></div></div><form data-form="context-settings">${toggle("enabled","启用上下文整理","按消息数与长度触发；各会话还需独立开启。整理会调用指定模型并计入预算。",context.enabled ?? false)}<div class="form-grid" style="margin-top:17px">${field("trigger_messages","触发消息数",context.trigger_messages || 60,"number","累计到一定数量后整理较早消息。","min=\"20\" max=\"400\" step=\"1\"")}${field("max_chars","上下文字符阈值",context.max_chars || 18000,"number","控制对话上下文长度。","min=\"4000\" max=\"60000\" step=\"1000\"")}${field("keep_recent","保留近期消息数",context.keep_recent || 24,"number","这些消息保留原文，不纳入旧内容摘要。","min=\"6\" max=\"60\" step=\"1\"")}</div><p class="help-caption">摘要保留原始消息来源。事实与偏好仍由可纠正的记忆档案管理；资料中的文字不会变成系统指令。</p><div class="section-actions"><button type="submit" class="btn primary">保存上下文规则</button>${button("查看当前会话摘要","go-knowledge","ghost","memory")}</div></form></section>`;
  const toolsSection = `<section class="panel settings-section"><div class="section-title"><span>${icon("tools")}</span><div><h2>MCP</h2><p>连接 MCP 服务，每次调用都需要批准。</p></div></div><p class="help-caption" style="margin-top:0">服务、工具允许列表与审批记录集中放在 MCP 页。各会话默认关闭；开启后，模型可以提出请求，执行前仍需本地管理员确认。</p><div class="section-actions">${button("管理服务与调用审批","go-tools","","shield")}</div></section>`;
  return html.replace('<section class="panel settings-section" id="qq-section">',identityNamesSection() + identitySection() + resources + `<details class="panel advanced-settings settings-foldout"><summary>高级设置 · 模型分工、输出、探索与学习</summary>${plannerSection() + outputSection() + explorationSection() + contextSection + toolsSection}</details>` + '<section class="panel settings-section" id="qq-section">');
}
