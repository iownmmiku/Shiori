"use strict";

// How the console looks in this browser: light or dark, accent colour,
// backdrop. Loaded first and without defer, so the page is painted once, in
// the chosen look. Like the sidebar layout this is a local preference: it
// lives in localStorage and never reaches the backend. Whatever is read from
// storage is checked against the lists below before it is used.
window.ShioriAppearance = (() => {
  const KEY = "shiori-appearance-v1", IMAGE_KEY = "shiori-wallpaper-v1";
  const MODES = [["light","浅色"],["dark","深色"],["auto","跟随系统"]];
  const ACCENTS = [["chestnut","栗色","#8c5b4c"],["amber","琥珀","#9a6420"],["berry","莓红","#a2486a"],
    ["violet","藤紫","#75589f"],["indigo","黛蓝","#466a9c"],["pine","松绿","#3f7864"]];
  const BACKDROPS = [["none","纯色"],["glow","柔光"],["plaid","格纹"],["image","图片"]];
  // [lowest, highest, default, title, hint]
  const RANGES = {dim:[70,95,78,"遮罩","越大，背景越淡，文字越清楚"],blur:[0,24,6,"模糊","只对图片有效"],card:[70,100,88,"卡片","越小，卡片越透"]};
  const MAX_SIDE = 1920, MAX_CHARS = 1600000;
  const IMAGE = /^data:image\/(webp|jpeg);base64,[A-Za-z0-9+/=]+$/;
  const framed = window.parent !== window;       // an extension page inside the console
  const root = document.documentElement;
  const system = window.matchMedia?.("(prefers-color-scheme: dark)");

  const pick = (list, value) => (list.some(item => item[0] === value) ? value : list[0][0]);
  function clean(raw) {
    const value = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
    const result = {mode:pick(MODES,value.mode),accent:pick(ACCENTS,value.accent),backdrop:pick(BACKDROPS,value.backdrop)};
    for (const [name,[low,high,fallback]] of Object.entries(RANGES)) {
      result[name] = typeof value[name] === "number" && value[name] >= low && value[name] <= high ? Math.round(value[name]) : fallback;
    }
    return result;
  }
  const read = key => { try { return localStorage.getItem(key); } catch { return null; } };
  function load() {
    try { return clean(JSON.parse(read(KEY) || "{}")); } catch { return clean({}); }
  }
  const image = () => { const value = read(IMAGE_KEY); return value && value.length <= MAX_CHARS && IMAGE.test(value) ? value : ""; };

  let prefs = load();

  function dark() { return prefs.mode === "dark" || (prefs.mode === "auto" && system?.matches === true); }

  function apply() {
    const night = dark(), picture = prefs.backdrop === "image" ? image() : "";
    root.dataset.theme = night ? "dark" : "light";
    root.dataset.accent = prefs.accent;
    // A picture that could not be read leaves the plain background.
    const backdrop = prefs.backdrop === "image" && !picture ? "none" : prefs.backdrop;
    if (backdrop === "none") delete root.dataset.backdrop; else root.dataset.backdrop = backdrop;
    root.style.setProperty("--backdrop-dim",`${prefs.dim}%`);
    root.style.setProperty("--backdrop-blur",`${prefs.blur}px`);
    root.style.setProperty("--card-alpha",`${prefs.card}%`);
    if (picture && !framed) root.style.setProperty("--backdrop-image",`url("${picture}")`);
    else root.style.removeProperty("--backdrop-image");
    document.querySelector('meta[name="theme-color"]')?.setAttribute("content",night ? "#19161a" : "#f4f3ef");
  }

  function save(patch) {
    prefs = clean({...prefs,...patch});
    apply();
    try { localStorage.setItem(KEY,JSON.stringify(prefs)); return true; } catch { return false; }
  }

  // Shrunk and re-encoded here, so a photo straight from a phone fits in the
  // browser's storage and its location data is left behind.
  async function wallpaper(file) {
    if (!file || !/^image\/(png|jpeg|webp|gif|bmp|avif)$/.test(file.type)) throw new Error("请选择一张图片。");
    let bitmap;
    try { bitmap = await createImageBitmap(file); } catch { throw new Error("这张图片打不开，换一张试试。"); }
    try {
      for (let side = MAX_SIDE, quality = .84; side >= 800; side *= .8, quality -= .06) {
        const scale = Math.min(1,side / Math.max(bitmap.width,bitmap.height));
        const canvas = document.createElement("canvas");
        canvas.width = Math.max(1,Math.round(bitmap.width * scale)); canvas.height = Math.max(1,Math.round(bitmap.height * scale));
        const context = canvas.getContext("2d");
        context.fillStyle = "#ffffff"; context.fillRect(0,0,canvas.width,canvas.height);
        context.drawImage(bitmap,0,0,canvas.width,canvas.height);
        let data = canvas.toDataURL("image/webp",quality);
        if (!data.startsWith("data:image/webp")) data = canvas.toDataURL("image/jpeg",quality);
        if (data.length > MAX_CHARS) continue;
        try { localStorage.setItem(IMAGE_KEY,data); } catch { continue; }      // storage is nearly full: try smaller
        save({backdrop:"image"});
        return;
      }
    } finally { bitmap.close?.(); }
    throw new Error("这张图片太大，浏览器存不下，换一张小一点的试试。");
  }

  // ---------- the panel behind the 外观 button ----------
  const escape = value => String(value).replace(/[&<>"']/g,ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
  const choices = (name,title,list) => `<div class="look-row"><span id="look-${name}">${title}</span><div class="look-choices" role="group" aria-labelledby="look-${name}">${list.map(([value,label]) => `<button type="button" data-look="${name}" data-value="${value}" aria-pressed="${prefs[name] === value}">${escape(label)}</button>`).join("")}</div></div>`;
  function markup() {
    const ranges = Object.entries(RANGES).filter(([name]) => name !== "blur" || prefs.backdrop === "image");
    return `<h2>外观</h2>${choices("mode","明暗",MODES)}`
      + `<div class="look-row"><span id="look-accent">主题色</span><div class="look-swatches" role="group" aria-labelledby="look-accent">${ACCENTS.map(([value,label,colour]) => `<button type="button" data-look="accent" data-value="${value}" aria-pressed="${prefs.accent === value}" aria-label="${escape(label)}" title="${escape(label)}" style="--swatch:${colour}"></button>`).join("")}</div></div>`
      + choices("backdrop","背景",BACKDROPS)
      + (prefs.backdrop === "image" ? `<div class="look-image"><button type="button" class="btn small" data-look-file>${image() ? "换一张图片" : "选择图片"}</button>${image() ? '<button type="button" class="btn small ghost" data-look-clear>删除图片</button>' : ""}</div>` : "")
      + (prefs.backdrop === "none" ? "" : ranges.map(([name,[low,high,,title,hint]]) => `<label class="look-range"><span>${title}<small>${hint}</small></span><input type="range" data-look-range="${name}" min="${low}" max="${high}" value="${prefs[name]}"></label>`).join(""))
      + `<p class="look-note" role="status">只保存在这个浏览器里，图片不会上传。</p>`;
  }

  function panel() { return document.getElementById("appearance-panel"); }
  function draw(message = "") {
    const node = panel(); if (!node) return;
    const held = document.activeElement, kept = held && node.contains(held) ? `[data-look="${held.dataset.look}"][data-value="${held.dataset.value}"]` : "";
    node.innerHTML = markup();
    if (message) { const note = node.querySelector(".look-note"); note.textContent = message; note.classList.add("error"); }
    if (kept) node.querySelector(kept)?.focus();
  }
  function toggle(open) {
    const node = panel(), button = document.getElementById("appearance-button"); if (!node || !button) return;
    const next = open ?? node.hidden;
    if (next) draw();
    node.hidden = !next; button.setAttribute("aria-expanded",String(next));
    if (next) node.querySelector("button")?.focus(); else if (node.contains(document.activeElement)) button.focus();
  }

  function listen() {
    document.addEventListener("click",event => {
      const target = event.target, node = panel();
      // Opening the file dialog from here is a click of its own, outside the panel.
      if (!node || !target?.closest || target.id === "appearance-file") return;
      if (target.closest("#appearance-button")) { toggle(); return; }
      if (!node.contains(target)) { if (!node.hidden) toggle(false); return; }
      const choice = target.closest("[data-look]");
      if (choice) {
        const name = choice.dataset.look, value = choice.dataset.value;
        const stored = save({[name]:value});
        draw(stored ? "" : "浏览器不允许保存，刷新后会恢复原样。");
        if (name === "backdrop" && value === "image" && !image()) document.getElementById("appearance-file")?.click();
      } else if (target.closest("[data-look-file]")) document.getElementById("appearance-file")?.click();
      else if (target.closest("[data-look-clear]")) {
        try { localStorage.removeItem(IMAGE_KEY); } catch { /* nothing was stored either */ }
        save({backdrop:"none"}); draw();
      }
    });
    document.addEventListener("input",event => {
      const name = event.target?.dataset?.lookRange;
      if (name && Object.hasOwn(RANGES,name)) save({[name]:Number(event.target.value)});
    });
    document.addEventListener("change",async event => {
      if (event.target?.id !== "appearance-file") return;
      const file = event.target.files?.[0]; event.target.value = "";
      if (!file) return;
      try { await wallpaper(file); draw(); } catch (error) { draw(error.message); }
    });
    document.addEventListener("keydown",event => {
      if (event.key === "Escape" && panel() && !panel().hidden) { event.stopPropagation(); toggle(false); }
    });
  }

  apply();
  system?.addEventListener?.("change",apply);
  window.addEventListener("storage",event => { if (event.key === KEY || event.key === IMAGE_KEY) { prefs = load(); apply(); } });
  if (!framed) listen();
  return {clean,load,save,wallpaper,markup,toggle,apply,current:() => ({...prefs}),dark};
})();
