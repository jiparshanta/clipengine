"""Static local review page (no server needed: open review.html in a browser)."""
from __future__ import annotations

import html
import re
import json
from pathlib import Path
from . import crowd as CR

CSS = """
.warnbar{margin:10px 0 0;padding:9px 12px;border-radius:9px;background:#3a2a0b;color:#fbbf24;border:1px solid #5c4511}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.78);display:none;z-index:50;align-items:center;justify-content:center}
.modal.on{display:flex}.mbox{display:flex;gap:18px;max-height:94vh;max-width:96vw}
.mbox video{height:86vh;max-height:900px;aspect-ratio:9/16;background:#000;border-radius:14px}
.side{width:380px;display:flex;flex-direction:column;gap:10px;background:#17191f;border-radius:14px;padding:14px;border:1px solid #2b2f39}
.chatlog{flex:1;overflow:auto;display:flex;flex-direction:column;gap:8px;min-height:200px}
.msg{padding:8px 11px;border-radius:12px;max-width:92%;font-size:13px}.me{align-self:flex-end;background:#3b2a6b}.bot{align-self:flex-start;background:#23262e}
.chatin{display:flex;gap:8px}.chatin input{flex:1;background:#0f1115;color:var(--fg);border:1px solid #2b2f39;border-radius:20px;padding:10px 14px;font:inherit}
.vers{display:flex;gap:6px;flex-wrap:wrap}.vers button.cur{background:#7c3aed}.x{align-self:flex-end}
.hint2{font-size:12px;color:var(--mut)}
:root{--bg:#0e0f12;--card:#17191f;--mut:#8b90a0;--fg:#eef0f5;--ok:#22c55e;--bad:#ef4444;--warn:#f59e0b;--man:#60a5fa}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,Segoe UI,Roboto,sans-serif}
header{padding:20px 28px;border-bottom:1px solid #262a33}h1{margin:0 0 4px;font-size:20px}.mut{color:var(--mut)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:18px;padding:22px 28px}
.card{background:var(--card);border-radius:14px;overflow:hidden;border:1px solid #23262e;display:flex;flex-direction:column}
.card video{width:100%;aspect-ratio:9/16;max-height:620px;background:#000;display:block}
.body{padding:14px 16px;display:flex;flex-direction:column;gap:9px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.rank{font-weight:800;font-size:18px}
.badge{padding:2px 9px;border-radius:999px;font-weight:700;font-size:12px}.PASS{background:#14361f;color:var(--ok)}
.FAIL{background:#3d1515;color:var(--bad)}.sprint{background:#3a1d0b;color:#fb923c}.deep{background:#10283a;color:#38bdf8}.WARN{background:#3a2a0b;color:var(--warn)}.MANUAL{background:#132a45;color:var(--man)}
.bar{height:6px;background:#262a33;border-radius:4px;overflow:hidden;flex:1}.bar i{display:block;height:100%;background:linear-gradient(90deg,#a855f7,#f43f5e)}
.hook{font-weight:700;font-size:15px}textarea{width:100%;min-height:74px;background:#0f1115;color:var(--fg);border:1px solid #2b2f39;border-radius:8px;padding:8px;font:13px/1.4 inherit}
button{background:#2b2f39;color:var(--fg);border:0;border-radius:8px;padding:6px 12px;cursor:pointer}button:hover{background:#3a3f4c}
details summary{cursor:pointer;color:var(--mut)}ul.checks{list-style:none;padding:0;margin:6px 0}ul.checks li{padding:3px 0;border-bottom:1px dashed #23262e}
.kv{font-size:12px;color:var(--mut)}.opts{display:flex;flex-direction:column;gap:4px;background:#12141a;border-radius:8px;padding:8px}
.opt{display:flex;gap:6px;align-items:center;cursor:pointer}.custom{flex:1;background:#0f1115;color:var(--fg);border:1px solid #2b2f39;border-radius:6px;padding:4px 6px}.take{display:flex;flex-direction:column;gap:6px;background:#12141a;border-radius:8px;padding:8px;margin:6px 0}.orig{font-size:12px}a{color:#93c5fd}table{border-collapse:collapse}td{padding:2px 10px 2px 0}
"""

JS = """
const SERVED = location.protocol.startsWith('http');
function cp(id,b){const t=document.getElementById(id);navigator.clipboard.writeText(t.value).then(()=>{b.textContent='Copied';setTimeout(()=>b.textContent='Copy caption',1200)})}
function chosen(k){const c=document.querySelector(`input[name=h${k}]:checked`);if(!c)return '';
  return c.value==='__custom'?document.getElementById('custom'+k).value.trim():c.value}
async function pick(k,name,btn){const t=chosen(k);if(!t)return;
  const st=document.getElementById('st'+k);
  if(!SERVED){PICKS[name]=t;st.textContent='saved in picks (download below)';return}
  btn.disabled=true;st.textContent='re-rendering…';
  try{const r=await fetch('/api/pick',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name,title:t})});
    const j=await r.json();if(!j.ok)throw new Error(j.error);
    st.textContent='done: '+j.status+(j.warnings.length?' · warning: '+j.warnings.join('; '):'');
    const v=document.getElementById('v'+k);v.src=v.src.split('?')[0]+'?t='+Date.now();v.load();
    document.getElementById('cap'+k).value=document.getElementById('cap'+k).value.replace(/^[^\\n]*/,t);
  }catch(e){st.textContent='error: '+e.message}finally{btn.disabled=false}}
const PICKS={};
const RUN=(location.pathname.match(new RegExp('/runs/([^/]+)/'))||[])[1]||'';
let CUR=null;
function openViewer(clip,src,title){CUR=clip;const m=document.getElementById('viewer');m.classList.add('on');
  const v=document.getElementById('mv');v.src=src;v.play().catch(()=>{});document.getElementById('mtitle').textContent=title;
  document.getElementById('chatlog').innerHTML='';document.getElementById('chatin').style.display=SERVED&&RUN?'flex':'none';document.getElementById('takebox').style.display=SERVED&&RUN?'flex':'none';
  document.getElementById('nochat').style.display=SERVED&&RUN?'none':'block';loadVers()}
function openEditor(c){if(!(SERVED&&RUN)){alert('Open this page from the ClipEngine app to use the video editor.');return}(window.top||window).location.href='/editor?run='+encodeURIComponent(RUN)+'&clip='+encodeURIComponent(c)}
function closeViewer(){document.getElementById('viewer').classList.remove('on');document.getElementById('mv').pause();if(CHANGED)location.reload()}
let CHANGED=false;
function say(t,who){const d=document.createElement('div');d.className='msg '+who;d.textContent=t;const l=document.getElementById('chatlog');l.appendChild(d);l.scrollTop=l.scrollHeight}
function showVers(vs){document.getElementById('vers').innerHTML=vs.map(x=>`<button class="${x.current?'cur':''}" title="${(x.message||'').replace(/"/g,'&quot;')}" onclick="pickVer(${x.v})">v${x.v}</button>`).join('')+(vs.length>1?' <button onclick="pickVer()">Undo</button>':'')}
async function loadVers(){if(!(SERVED&&RUN))return;try{const r=await fetch(`/api/clip/versions?run=${encodeURIComponent(RUN)}&clip=${encodeURIComponent(CUR)}`);const j=await r.json();if(j.ok){showVers(j.versions);
  if(!document.getElementById('chatlog').children.length)j.versions.filter(x=>x.v>1).forEach(x=>{say(x.message,'me');say(x.reply+' (v'+x.v+')','bot')})}}catch(e){}}
document.addEventListener('DOMContentLoaded',()=>{const m=location.hash.match(/^#open=([A-Za-z0-9_.-]+)/);if(m){const b=document.querySelector(`[data-clip="${m[1]}"]`);if(b)b.click()}});
function setSrc(url){const v=document.getElementById('mv');v.src=url+'?t='+Date.now();v.play().catch(()=>{})}
async function post(path,body){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.assign({run:RUN,clip:CUR},body))});return r.json()}
async function sendEdit(ev){ev.preventDefault();const i=document.getElementById('msgin');const t=i.value.trim();if(!t)return;i.value='';say(t,'me');
  const b=document.getElementById('sendbtn');b.disabled=true;say('Working on it… (re-rendering takes ~10-40 s)','bot');
  try{const j=await post('/api/clip/edit',{message:t});document.getElementById('chatlog').lastChild.remove();say(j.reply||j.error||'done','bot');
    if(j.ok){CHANGED=true;setSrc(j.url);showVers(j.versions)}}catch(e){say('error: '+e.message,'bot')}finally{b.disabled=false}}
async function pickVer(v){const j=await post('/api/clip/undo',{v:v===undefined?'':v});say(j.reply,'bot');if(j.ok){CHANGED=true;setSrc(j.url);showVers(j.versions)}}
let REC=null,CHUNKS=[];
async function recTake(b){if(REC&&REC.state==='recording'){REC.stop();return}
  try{const st=await navigator.mediaDevices.getUserMedia({audio:true});CHUNKS=[];REC=new MediaRecorder(st);
    REC.ondataavailable=e=>CHUNKS.push(e.data);
    REC.onstop=()=>{st.getTracks().forEach(t=>t.stop());b.textContent='Record again';document.getElementById('takeadd').disabled=false;
      document.getElementById('takeprev').src=URL.createObjectURL(new Blob(CHUNKS,{type:REC.mimeType}));document.getElementById('takeprev').style.display='block'};
    REC.start();b.textContent='Stop';setTimeout(()=>{if(REC.state==='recording')REC.stop()},20000)}
  catch(e){say('Microphone not available: '+e.message,'bot')}}
async function addTake(btn){if(!CHUNKS.length)return;btn.disabled=true;say('Adding your take…','bot');
  const blob=new Blob(CHUNKS,{type:REC.mimeType});const buf=new Uint8Array(await blob.arrayBuffer());let s='';
  for(let i=0;i<buf.length;i+=32768)s+=String.fromCharCode.apply(null,buf.subarray(i,i+32768));
  const ext=(REC.mimeType.match(/audio\\/(\\w+)/)||[0,'webm'])[1].replace('mpeg','mp3');
  try{const j=await post('/api/clip/take',{audio:btoa(s),ext,mode:document.getElementById('takemode').value,text:document.getElementById('taketext').value});
    document.getElementById('chatlog').lastChild.remove();say(j.reply||j.error,'bot');if(j.ok){CHANGED=true;setSrc(j.url);showVers(j.versions)}}
  catch(e){say('error: '+e.message,'bot')}finally{btn.disabled=false}}
function dl(){const b=new Blob([JSON.stringify(PICKS,null,1)],{type:'application/json'});const a=document.createElement('a');
  a.href=URL.createObjectURL(b);a.download='picks.json';a.click()}
"""


def _e(s):
    return html.escape(str(s if s is not None else ""))


def build(run_dir: Path) -> Path:
    d = json.loads((run_dir / "scores.json").read_text())
    camp = d.get("brief", {}).get("campaign", {})
    t = d.get("timings", {})
    cards = []
    for c in d["clips"]:
        comp = c.get("compliance", {})
        lj = c.get("llm_detail") or {}
        vs = c.get("versions") or []
        cur_path = vs[c.get("version", len(vs)) - 1]["path"] if vs else c["path"]
        rel = Path(cur_path).relative_to(run_dir).as_posix()
        thumb = Path(c["thumb"]).relative_to(run_dir).as_posix() if c.get("thumb") else ""
        checks = "".join(f"<li><span class='badge {_e(x['status'])}'>{_e(x['status'])}</span> {_e(x['label'])}"
                         f"{(' <span class=mut>— ' + _e(x['detail']) + '</span>') if x['detail'] else ''}</li>"
                         for x in comp.get("checks", []))
        src_link = ""
        if d.get("webpage_url") and "youtu" in d["webpage_url"]:
            src_link = f"<a href='{_e(d['webpage_url'])}&t={int(c['source_start'])}s' target=_blank>open source at {_e(c['source_ts'])}</a>"
        llm = (f"tournament: {lj.get('wins')} wins in {lj.get('games')} games · BT strength {lj.get('bt')}"
               if lj.get("llm") is not None else "LLM: not used (heuristic only)")
        f = c.get("features", {})
        extras = []
        if f.get("laughter", 0) >= 0.3:
            extras.append(f"laughter {f['laughter']:.2f}")
        if f.get("crowd", 0) >= 0.3:
            extras.append(f"crowd {f['crowd']:.2f}")
        if extras:
            llm += " · " + ", ".join(extras)
        vj = c.get("vision") or {}
        if vj:
            llm += f" · looks {vj.get('visual', 0):.0f}/10, muted hook {vj.get('mute_hook', 0):.0f}/10 ({vj.get('why', '')})"
        cw = c.get("crowd") or {}
        lane_badge = (f"<span class='badge {_e(cw['lane'])}' title='{_e(CR.describe(cw))}'>"
                      f"{'SPRINT' if cw['lane'] == 'sprint' else 'DEEP CUT'}</span>"
                      f"<span class=kv>crowd {cw.get('crowd_p', 0):.0%}</span>") if cw.get("lane") else ""
        og = c.get("originality") or {}
        og_html = ""
        if og:
            fixes = "".join(f"<li>{_e(it['label'])}: <span class=mut>{_e(it['fix'])}</span></li>"
                            for it in og.get("items", []) if it.get("ok") is False)
            warn = "".join(f"<li><span class='badge FAIL'>REUSED</span> {_e(w)}</li>" for w in og.get("warnings", []))
            lvl = {"original": "PASS", "thin": "WARN"}.get(og.get("level"), "FAIL")
            og_html = (f"<details class=orig {'open' if og.get('warnings') else ''}><summary>Originality "
                       f"<span class='badge {lvl}'>{og.get('score')}/100 {_e(og.get('level'))}</span></summary>"
                       f"<ul class=checks>{warn}{fixes or '<li>Nothing to add.</li>'}</ul></details>")
        acc = c.get("account_exports") or []
        if acc:
            og_html += "<div class=kv>Per-account cuts: " + " · ".join(
                f"<a href='{_e(Path(x['path']).relative_to(run_dir).as_posix())}' download>{_e(x['account'])}</a>"
                for x in acc if x.get("path") and Path(x["path"]).is_relative_to(run_dir)) + "</div>"
        k = re.sub(r"[^A-Za-z0-9_]", "_", Path(c["path"]).stem)  # unique per variant (clip_01_A / clip_01_B)
        opts = c.get("hook_options") or [{"text": c["title"], "source": c.get("title_source"), "pattern": ""}]
        texts = [o["text"] for o in opts]
        radios = "".join(
            f"<label class=opt><input type=radio name=h{k} value='{_e(o['text'])}' {'checked' if o['text']==c['title'] else ''}>"
            f" {_e(o['text'])} <span class=kv>({_e(o.get('source'))}, pattern {_e(o.get('pattern'))}{(', rubric ' + str(o['rubric']['total']) + ': ' + _e(o['rubric']['reason'])) if o.get('rubric') else ''})</span></label>"
            for o in opts)
        if c["title"] not in texts:
            radios = (f"<label class=opt><input type=radio name=h{k} value='{_e(c['title'])}' checked> {_e(c['title'])}"
                      f" <span class=kv>(current)</span></label>") + radios
        radios += (f"<label class=opt><input type=radio name=h{k} value='__custom'> "
                   f"<input id=custom{k} class=custom placeholder='write your own hook'></label>")
        rej = c.get("hook_rejected") or []
        rej_html = "".join(f"<li>{_e(r.get('hook', r.get('error','')))} <span class=mut>— {_e('; '.join(r.get('problems', [])))}</span></li>" for r in rej)
        cid = f"cap{k}"
        cards.append(f"""
<div class=card><div class=row style="padding:8px 12px 0"><button data-clip="{_e(Path(c['path']).stem)}" onclick="openViewer('{_e(Path(c['path']).stem)}','{_e(rel)}','#{c['rank']} {_e(c['title'])}')">Open &amp; edit</button> <button onclick="openEditor('{_e(Path(c['path']).stem)}')">Video editor</button>{(' <span class=kv>v' + str(c.get('version')) + '</span>') if vs else ''}</div><video id=v{k} controls preload=metadata poster='{_e(thumb)}' src='{_e(rel)}'></video>
<div class=body>
 <div class=row><span class=rank>#{c['rank']}{(' ' + _e(c['variant']['variant_id'])) if c.get('variant') and c.get('name','').endswith(('_A','_B')) else ''}</span><span class='badge {_e(comp.get('status'))}'>{_e(comp.get('status'))}</span>{lane_badge}
  <span class=mut>{c['duration']:.0f}s · {comp.get('fails',0)} fail · {comp.get('warns',0)} warn</span></div>
 <div class=row><span class=kv>score {c['score']:.2f}</span><div class=bar><i style='width:{max(3, c['score']*100):.0f}%'></i></div></div>
 <div class=hook>{_e(c['title'])} <span class=kv>({_e(c.get('title_source'))})</span></div>
 <div class=opts>{radios}<div class=row><button onclick="pick('{k}','{_e(Path(c['path']).name)}',this)">Use this hook</button>
  <span id=st{k} class=kv></span></div></div>
 <div class=kv>{_e(llm)}<br>{_e(c.get('why',''))}</div>
 <div class=kv>source {_e(c['source_ts'])} · heuristic {c['heuristic']:.3f} · {src_link}</div>
 <textarea id={cid}>{_e(c['caption'])}</textarea><div class=row><button onclick="cp('{cid}',this)">Copy caption</button>
 <a href='{_e(rel)}' download>Download</a></div>
 {og_html}
 <details {'open' if comp.get('status')=='FAIL' else ''}><summary>Compliance checklist</summary><ul class=checks>{checks}</ul></details>
 <details><summary>Rejected hooks ({len(rej)})</summary><ul class=checks>{rej_html}</ul></details>
 <details><summary>Transcript</summary><p>{_e(c['text'])}</p></details>
 <details><summary>Signals</summary><pre class=kv>{_e(json.dumps(c.get('features',{}), indent=1))}</pre></details>
</div></div>""")
    meta = []
    if camp.get("cpm_usd"):
        meta.append(f"${camp['cpm_usd']}/1k views")
    if camp.get("min_payout_views"):
        meta.append(f"payout from {camp['min_payout_views']:,} views")
    if camp.get("max_payout_usd"):
        meta.append(f"cap ${camp['max_payout_usd']}/clip")
    meta.append("platforms: " + ", ".join(camp.get("platforms", [])))
    warns = [w for w in (d.get("brief_warning"), d.get("llm_warning") or d.get("rank_meta", {}).get("llm_warning")) if w]
    if any((o.get("rubric") or {}).get("by") == "heuristic" for c in d["clips"] for o in (c.get("hook_options") or [])) and not d.get("llm_warning"):
        warns.append("Hooks were scored by simple rules, not the local AI model (it wasn't reachable for this run).")
    warn_html = "".join(f"<div class=warnbar>⚠ {_e(w)}</div>" for w in warns)
    tim = " · ".join(f"{k} {v:.0f}s" for k, v in t.get("stages", {}).items())
    learned = (d.get("mix") or {}).get("take_mode")
    take_opts = "".join(f"<option value={m}{' selected' if m == learned else ''}>{lab}"
                        f"{' (earns most so far)' if m == learned else ''}</option>"
                        for m, lab in (("pre", "before the clip"), ("post", "after the clip"), ("over", "over the opening")))
    page = f"""<!doctype html><html><head><meta charset=utf-8><title>ClipEngine review: {_e(d.get('title'))}</title>
<style>{CSS}</style><script>{JS}</script></head><body>
<header><h1>{_e(d.get('title'))}</h1>
<div class=mut>Campaign: <b>{_e(camp.get('name'))}</b> · {_e(' · '.join(meta))}</div>
<div class=mut>{len(d['clips'])} clips · {sum(1 for c in d['clips'] if c['compliance']['status']=='PASS')} pass compliance ·
 LLM: {_e(d.get('rank_meta',{}).get('llm_model') or 'off (heuristic only)')} · total {t.get('total',0):.0f}s ({_e(tim)})</div>
<div class=mut id=mode></div>
<script>document.getElementById('mode').innerHTML = SERVED ? 'Live mode: "Use this hook" re-renders the clip here.' :
 'File mode: pick hooks, then <button onclick="dl()">Download picks.json</button> and run <code>clipengine rerender {_e(run_dir)} --picks picks.json</code> (or open this page with <code>clipengine serve {_e(run_dir)}</code> to re-render in place).';</script>
<div class=mut>Post within the brief's rules, then run <code>clipengine posted clip_NN.mp4 --run {_e(run_dir)}</code> to log the 30-minute submit deadline.</div>
{warn_html}</header><div class=grid>{''.join(cards)}</div>
<div class=modal id=viewer onclick="if(event.target===this)closeViewer()"><div class=mbox>
<video id=mv controls playsinline></video>
<div class=side><div class=row><b id=mtitle style="flex:1"></b><button class=x onclick="closeViewer()">✕</button></div>
<div class=vers id=vers></div>
<div class=chatlog id=chatlog></div>
<div id=nochat class=hint2>Open this page from the ClipEngine app (Make Clips → this run) to edit by chat.</div>
<div class=take id=takebox><b>Your take</b> <span class=kv>5 to 20 seconds in your own voice: why this moment matters. Platforms count this as original work.</span>
<div class=row><button onclick="recTake(this)">Record</button><select id=takemode>{take_opts}</select>
<button id=takeadd disabled onclick="addTake(this)">Add to clip</button></div>
<audio id=takeprev controls style="display:none;width:100%"></audio>
<input id=taketext class=custom placeholder="what you said (shown as a caption, optional)"></div>
<form class=chatin id=chatin onsubmit="sendEdit(event)"><input id=msgin placeholder="Message about this clip..." autocomplete=off><button id=sendbtn>Send</button></form>
<div class=hint2>Try: cut the first 3 seconds · end at 0:25 · bigger captions · use pill captions · captions in the middle · no zooms · change hook to … · show the hook · start 2 seconds earlier · speed it up to 1.1</div>
</div></div></div></body></html>"""
    out = run_dir / "review.html"
    out.write_text(page)
    return out
