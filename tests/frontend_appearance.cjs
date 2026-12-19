"use strict";
const fs=require("fs"),path=require("path"),vm=require("vm"),assert=require("assert");
const root=path.join(__dirname,"../shiori/static"),source=fs.readFileSync(path.join(root,"appearance.js"),"utf8");
const KEY="shiori-appearance-v1",IMAGE="shiori-wallpaper-v1",PICTURE="data:image/webp;base64,UklGRg==";

// A page just large enough for the script: <html>, the theme-color tag, storage.
function page({nodes={},stored={},systemDark=false,framed=false,broken=false,bitmap=[4000,2000],encoded=()=>PICTURE,quota=Infinity}={}) {
  const listeners={},style={},meta={},items=new Map(Object.entries(stored)),canvases=[];
  const html={dataset:{},style:{setProperty:(k,v)=>{style[k]=v;},removeProperty:k=>{delete style[k];}}};
  const system={matches:systemDark,addEventListener:(type,run)=>{system.changed=run;}};
  const sandbox={JSON,Object,Array,Math,Number,String,Error,Promise,
    localStorage:{getItem:k=>{if(broken)throw new Error("denied");return items.has(k)?items.get(k):null;},
      setItem:(k,v)=>{if(broken||v.length>quota)throw new Error("quota");items.set(k,v);},removeItem:k=>items.delete(k)},
    document:{documentElement:html,querySelector:s=>s==='meta[name="theme-color"]'?{setAttribute:(k,v)=>{meta[k]=v;}}:null,getElementById:id=>nodes[id]||null,
      addEventListener:(type,run)=>{listeners[type]=run;},
      createElement:()=>{const c={getContext:()=>({fillRect(){},drawImage(){}}),toDataURL:(type,q)=>encoded(c,type,q)};canvases.push(c);return c;}},
    createImageBitmap:async()=>({width:bitmap[0],height:bitmap[1],close(){}})};
  sandbox.window=sandbox;sandbox.parent=framed?{}:sandbox;sandbox.matchMedia=()=>system;
  sandbox.addEventListener=(type,run)=>{listeners[type]=run;};
  vm.createContext(sandbox);vm.runInContext(source,sandbox);
  return {look:sandbox.ShioriAppearance,html,style,meta,items,listeners,system,canvases};
}
const plain=value=>JSON.parse(JSON.stringify(value));

(async()=>{
  const usual={mode:"light",accent:"chestnut",backdrop:"none",dim:78,blur:6,card:88};
  // Nothing stored: the look the console always had, whatever the system prefers.
  let p=page({systemDark:true});
  assert.deepStrictEqual(plain(p.look.current()),usual);
  assert.strictEqual(p.html.dataset.theme,"light");assert(!("backdrop" in p.html.dataset));
  assert.strictEqual(p.meta.content,"#f4f3ef");

  // Anything unexpected in storage falls back, field by field.
  for(const text of ["not json","null","[]",'"dark"','{"mode":"<img>","accent":"url(x)","backdrop":"__proto__","dim":"90","blur":1e9,"card":-1}'])
    assert.deepStrictEqual(plain(page({stored:{[KEY]:text}}).look.current()),usual,text);
  p=page({stored:{[KEY]:'{"mode":"dark","accent":"pine","dim":85.4,"extra":"x"}'}});
  assert.deepStrictEqual(plain(p.look.current()),{...usual,mode:"dark",accent:"pine",dim:85});
  assert.strictEqual(p.html.dataset.theme,"dark");assert.strictEqual(p.html.dataset.accent,"pine");assert.strictEqual(p.meta.content,"#19161a");

  // 跟随系统 changes with the system, a fixed choice does not.
  p=page({stored:{[KEY]:'{"mode":"auto"}'}});
  assert.strictEqual(p.html.dataset.theme,"light");
  p.system.matches=true;p.system.changed();assert.strictEqual(p.html.dataset.theme,"dark");
  p.look.save({mode:"light"});p.system.changed();assert.strictEqual(p.html.dataset.theme,"light");
  assert.strictEqual(JSON.parse(p.items.get(KEY)).mode,"light");

  // Only a picture this page could have written reaches the stylesheet.
  const shown=JSON.stringify({backdrop:"image"});
  p=page({stored:{[KEY]:shown,[IMAGE]:PICTURE}});
  assert.strictEqual(p.style["--backdrop-image"],`url("${PICTURE}")`);assert.strictEqual(p.html.dataset.backdrop,"image");
  for(const bad of ["https://example.com/a.png",'data:image/webp;base64,AA") , url("https://example.com/a',"data:image/svg+xml;base64,AAAA"]){
    p=page({stored:{[KEY]:shown,[IMAGE]:bad}});
    assert(!("--backdrop-image" in p.style),bad);assert(!("backdrop" in p.html.dataset),bad);
  }
  // An extension page leaves the picture to the console around it and takes no clicks.
  p=page({framed:true,stored:{[KEY]:shown,[IMAGE]:PICTURE}});
  assert(!("--backdrop-image" in p.style));assert.strictEqual(p.html.dataset.backdrop,"image");assert(!p.listeners.click);
  // ... and follows a change made there.
  p.items.set(KEY,'{"mode":"dark"}');p.listeners.storage({key:KEY});assert.strictEqual(p.html.dataset.theme,"dark");

  // A chosen photo is shrunk, and shrunk further until the browser takes it.
  const photo={type:"image/jpeg"};
  p=page();await p.look.wallpaper(photo);
  assert.deepStrictEqual([p.canvases[0].width,p.canvases[0].height],[1920,960]);
  assert.strictEqual(p.items.get(IMAGE),PICTURE);assert.strictEqual(p.look.current().backdrop,"image");
  p=page({encoded:c=>PICTURE.replace("==","A".repeat(c.width)+"=="),quota:1300});await p.look.wallpaper(photo);
  assert(p.canvases.length>1&&p.canvases.at(-1).width<1300);
  // Safari has no WebP encoder and answers with a PNG.
  p=page({encoded:(c,type)=>type==="image/webp"?"data:image/png;base64,AAAA":"data:image/jpeg;base64,AAAA"});await p.look.wallpaper(photo);
  assert.strictEqual(p.items.get(IMAGE),"data:image/jpeg;base64,AAAA");
  // Failures say why and change nothing.
  p=page({quota:10});await assert.rejects(p.look.wallpaper(photo),/存不下/);assert.strictEqual(p.look.current().backdrop,"none");assert(!p.items.has(IMAGE));
  for(const file of [null,{type:"text/html"},{type:"image/svg+xml"}])await assert.rejects(page().look.wallpaper(file),/选择一张图片/);

  // Storage switched off: still usable, and it says the choice will not last.
  p=page({broken:true});assert.deepStrictEqual(plain(p.look.current()),usual);
  assert.strictEqual(p.look.save({mode:"dark"}),false);assert.strictEqual(p.html.dataset.theme,"dark");

  // The panel marks the current choice; sliders appear only where they do something.
  p=page();let html=p.look.markup();
  assert(html.includes('data-value="light" aria-pressed="true"'));assert(!html.includes("data-look-range"));
  p.look.save({backdrop:"plaid"});html=p.look.markup();
  assert(html.includes('data-look-range="dim"')&&!html.includes('data-look-range="blur"')&&!html.includes("data-look-file"));
  p.look.save({backdrop:"image"});html=p.look.markup();assert(html.includes('data-look-range="blur"')&&html.includes("选择图片")&&!html.includes("删除图片"));

  // A click elsewhere closes the panel; the file dialog it opened itself does not.
  const node={hidden:true,innerHTML:"",contains:t=>Boolean(t?.inside),querySelector:()=>({focus(){},classList:{add(){}}})};
  let picked=0;const file={id:"appearance-file",closest:()=>null,click(){picked++;p.listeners.click({target:file});}};
  const button={setAttribute(){},focus(){}},on=(selector,extra={})=>({inside:true,closest:s=>s===selector?{dataset:extra}:null});
  p=page({nodes:{"appearance-panel":node,"appearance-button":button,"appearance-file":file}});
  p.listeners.click({target:{closest:s=>s==="#appearance-button"?button:null}});assert.strictEqual(node.hidden,false);
  p.listeners.click({target:on("[data-look]",{look:"backdrop",value:"image"})});
  assert.strictEqual(picked,1);assert.strictEqual(node.hidden,false,"still open, to show the result");
  p.listeners.click({target:{closest:()=>null}});assert.strictEqual(node.hidden,true);

  // The page is painted once, in the chosen look: the script runs before any stylesheet, not deferred.
  const index=fs.readFileSync(path.join(root,"index.html"),"utf8");
  const tag=index.match(/<script src="\/static\/appearance\.js[^>]*>/);assert(tag&&!tag[0].includes("defer"));
  assert(tag.index<index.indexOf('<link rel="stylesheet"'));
  // Every accent on offer has its colour in the stylesheet.
  const css=fs.readFileSync(path.join(root,"appearance.css"),"utf8");
  for(const [,name,colour] of source.matchAll(/\["(\w+)","[^"]+","(#[0-9a-f]{6})"\]/g))
    assert(css.includes(name==="chestnut"?`--accent-base:${colour};`:`:root[data-accent=${name}]{--accent-base:${colour}}`),name);
  console.log("appearance frontend checks passed");
})().catch(error=>{console.error(error);process.exitCode=1;});
