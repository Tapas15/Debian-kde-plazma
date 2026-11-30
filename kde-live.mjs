#!/usr/bin/env node
/**
 * Live interactive KDE desktop viewer/controller (BrowserOS-like observe-act loop).
 * Serves a local web UI that streams screenshots and sends click/type/key actions
 * through kde_mcp_server.py tool functions (docker exec fallback).
 */
import http from "node:http";
import { spawn } from "node:child_process";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PORT = Number(process.env.KDE_LIVE_PORT || 8765);
const PY = process.env.PYTHON || "python";
const MCP = path.join(__dirname, "kde_mcp_server.py");

function py(code) {
  return new Promise((resolve, reject) => {
    const p = spawn(PY, ["-c", code], { cwd: __dirname, env: process.env });
    let out = "", err = "";
    p.stdout.on("data", d => out += d);
    p.stderr.on("data", d => err += d);
    p.on("close", c => c === 0 ? resolve(out) : reject(new Error(err || out || `exit ${c}`)));
  });
}
const pyq = s => JSON.stringify(s);
async function call(fn, args=[]) {
  const argStr = args.map(a => JSON.stringify(a)).join(",");
  const code = `
import json,base64,os
os.environ.setdefault('KDE_CONTAINER','debian-kde')
os.environ.setdefault('KDE_DISPLAY',':1')
from importlib import util
spec=util.spec_from_file_location('m', ${pyq(MCP)})
m=util.module_from_spec(spec); spec.loader.exec_module(m)
r=m.${fn}(${argStr})
try:
  from mcp.server.fastmcp import Image as I
  if isinstance(r,I): print(json.dumps({'__image':'png','data':base64.b64encode(r.data).decode()}))
  else: print(json.dumps(r))
except Exception:
  print(json.dumps(r))
`;
  const out = await py(code);
  return JSON.parse(out.trim());
}

const html = `<!doctype html>
<meta charset=utf-8>
<title>KDE Live Control</title>
<style>
body{margin:0;font:14px system-ui;background:#111;color:#eee;display:grid;grid-template-columns:1fr 320px;height:100vh}
#main{display:flex;flex-direction:column;min-width:0}
#bar{display:flex;gap:8px;padding:8px;background:#1b1b1b;align-items:center;flex-wrap:wrap}
button,input,select{background:#2a2a2a;color:#eee;border:1px solid #444;padding:6px 8px;border-radius:4px}
button{cursor:pointer} button:hover{background:#333}
#screenWrap{flex:1;overflow:auto;display:flex;justify-content:center;align-items:flex-start;background:#000;position:relative}
#screen{max-width:100%;height:auto;cursor:crosshair;image-rendering:auto}
#cursor{position:absolute;width:22px;height:22px;margin-left:-2px;margin-top:-1px;pointer-events:none;display:none;z-index:5;filter:drop-shadow(0 0 2px #000)}
#cursor::before{content:'';position:absolute;left:0;top:0;width:0;height:0;border-left:10px solid #fff;border-top:5px solid transparent;border-bottom:16px solid transparent;transform:rotate(-20deg)}
#cursor.click{transform:scale(0.75)}
#side{border-left:1px solid #333;padding:10px;overflow:auto}
#log{white-space:pre-wrap;font:12px ui-monospace,monospace;background:#0b0b0b;padding:8px;height:40vh;overflow:auto;border:1px solid #333}
.kv{font:12px ui-monospace,monospace;color:#bbb;margin-bottom:8px}
label{display:block;margin-top:8px;color:#bbb;font-size:12px}
</style>
<div id=main>
  <div id=bar>
    <button id=refresh>Screenshot</button>
    <label><input type=checkbox id=live checked> Live</label>
    <label>ms <input id=interval value=1000 size=5></label>
    <select id=mode><option value=click>Click</option><option value=double>Double</option><option value=right>Right</option><option value=move>Move</option></select>
    <span id=status></span>
  </div>
  <div id=screenWrap><img id=screen><div id=cursor></div></div>
</div>
<div id=side>
  <div class=kv id=state>loading...</div>
  <label>Text <input id=text style="width:100%"></label>
  <div style="display:flex;gap:6px;margin-top:6px"><button id=sendType>Type</button><button id=sendEnter>Enter</button></div>
  <label>Key/chord <input id=key style="width:100%" placeholder="ctrl+l, alt+F4"></label>
  <div style="display:flex;gap:6px;margin-top:6px"><button id=sendKey>Send key</button></div>
  <label>Log</label><div id=log></div>
</div>
<script>
const img=document.getElementById('screen'), cursorEl=document.getElementById('cursor'), logEl=document.getElementById('log'), stateEl=document.getElementById('state'), status=document.getElementById('status');
let busy=false, timer=null, liveMove=null, lastMouse=null;
function log(...a){logEl.textContent+=a.join(' ')+'\n'; logEl.scrollTop=logEl.scrollHeight;}
async function api(path, body){const r=await fetch(path,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined}); const t=await r.text(); let j; try{j=JSON.parse(t)}catch{throw new Error(t)} if(!r.ok) throw new Error(j.error||t); return j;}
function imgPoint(e){const r=img.getBoundingClientRect(); const x=Math.round((e.clientX-r.left)*img.naturalWidth/r.width); const y=Math.round((e.clientY-r.top)*img.naturalHeight/r.height); return {x,y};}
function placeCursor(mx,my){if(!img.naturalWidth) return; const ir=img.getBoundingClientRect(), wr=document.getElementById('screenWrap').getBoundingClientRect(); const x=ir.left-wr.left+(mx/img.naturalWidth)*ir.width; const y=ir.top-wr.top+(my/img.naturalHeight)*ir.height; cursorEl.style.left=x+'px'; cursorEl.style.top=y+'px'; cursorEl.style.display='block';}
async function observe(){const o=await api('/api/observe'); stateEl.textContent=JSON.stringify(o,null,2); const m=o.mouse||o.mouse_position||o.pointer; if(m && typeof m.x==='number'){lastMouse=m; placeCursor(m.x,m.y);} return o;}
async function pollMouse(){try{const o=await api('/api/observe'); const m=o.mouse||o.mouse_position||o.pointer; if(m && typeof m.x==='number'){ if(!lastMouse||lastMouse.x!==m.x||lastMouse.y!==m.y){placeCursor(m.x,m.y);} lastMouse=m; }}catch{}}
async function shot(){if(busy) return; busy=true; status.textContent='shot...'; try{const s=await api('/api/screenshot'); img.src='data:image/png;base64,'+s.data; await observe(); status.textContent=new Date().toLocaleTimeString();}catch(e){log('ERR',e.message); status.textContent='error'} finally{busy=false;}}
img.addEventListener('click', async e=>{const p=imgPoint(e); const mode=document.getElementById('mode').value; cursorEl.classList.add('click'); setTimeout(()=>cursorEl.classList.remove('click'),150); log(mode,p.x,p.y); try{await api('/api/click',{...p,button:mode==='double'?'double':mode==='right'?'right':'left',move:mode==='move'}); placeCursor(p.x,p.y); await shot();}catch(err){log('ERR',err.message)}});
document.getElementById('refresh').onclick=shot;
document.getElementById('sendType').onclick=async()=>{const text=document.getElementById('text').value; log('type',JSON.stringify(text)); await api('/api/type',{text}); await shot();};
document.getElementById('sendEnter').onclick=async()=>{await api('/api/key',{key:'Return'}); await shot();};
document.getElementById('sendKey').onclick=async()=>{const key=document.getElementById('key').value; log('key',key); await api('/api/key',{key}); await shot();};
function setLive(){clearInterval(timer); clearInterval(liveMove); if(document.getElementById('live').checked){const ms=Math.max(250, Number(document.getElementById('interval').value)||1000); timer=setInterval(shot, ms); liveMove=setInterval(pollMouse, 200);}}
document.getElementById('live').onchange=setLive; document.getElementById('interval').onchange=setLive;
img.onload=()=>{if(lastMouse) placeCursor(lastMouse.x,lastMouse.y)};
shot(); setLive();
</script>`;
async function body(req){return await new Promise((res,rej)=>{let b='';req.on('data',d=>b+=d);req.on('end',()=>{try{res(b?JSON.parse(b):{})}catch(e){rej(e)}});});}
const server=http.createServer(async (req,res)=>{
  try{
    if(req.url==='/'||req.url==='/index.html'){res.writeHead(200,{'Content-Type':'text/html; charset=utf-8'}); return res.end(html);}
    if(req.url==='/api/observe'){const r=await call('desktop_observe'); res.writeHead(200,{'Content-Type':'application/json'}); return res.end(JSON.stringify(r));}
    if(req.url==='/api/screenshot'){const r=await call('desktop_screenshot'); res.writeHead(200,{'Content-Type':'application/json'}); return res.end(JSON.stringify(r));}
    if(req.url==='/api/click' && req.method==='POST'){const b=await body(req); const fn=b.move?'desktop_move':'desktop_click'; const args=b.move?[b.x,b.y]:[b.x,b.y,b.button||'left']; const r=await call(fn,args); res.writeHead(200,{'Content-Type':'application/json'}); return res.end(JSON.stringify({ok:true,result:r}));}
    if(req.url==='/api/type' && req.method==='POST'){const b=await body(req); const r=await call('desktop_type',[b.text||'']); res.writeHead(200,{'Content-Type':'application/json'}); return res.end(JSON.stringify({ok:true,result:r}));}
    if(req.url==='/api/key' && req.method==='POST'){const b=await body(req); const r=await call('desktop_key',[b.key||'']); res.writeHead(200,{'Content-Type':'application/json'}); return res.end(JSON.stringify({ok:true,result:r}));}
    res.writeHead(404,{'Content-Type':'application/json'}); res.end(JSON.stringify({error:'not found'}));
  }catch(e){res.writeHead(500,{'Content-Type':'application/json'}); res.end(JSON.stringify({error:String(e.message||e)}));}
});
server.listen(PORT,'127.0.0.1',()=>console.log(`KDE live control: http://127.0.0.1:${PORT}`));
