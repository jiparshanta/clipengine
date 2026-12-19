/* ClipEngine video editor (local page). Plain JS, no build step.
   The project JSON (P) is the single source of truth; every control edits P, the preview redraws from P,
   and the server renders exactly P with ffmpeg. */
'use strict';
const Q = new URLSearchParams(location.search);
const RUN = Q.get('run') || '', CLIP = Q.get('clip') || '';
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const clamp = (x, a, b) => Math.max(a, Math.min(b, x));
const FPS = 30;

let D = null;          // page data from the server (fonts, presets, proxies...)
let P = null;          // the project
let committed = '';    // JSON of P at the last commit (undo point)
const hist = [], fut = [];
let T = 0, playing = false, curRow = 0;
let rows = [], total = 0, wins = [];
let sel = {kind: 'seg', id: null};
let tab = 'clip';
let pps = 40;          // timeline pixels per second
let W = 1080, H = 1920, K = 0.3; // canvas size and stage scale
let hookImg = null;    // {url,w,h,y} exact hook PNG from the server
const vids = {};       // source id -> <video>
let saveTimer = null, saving = false, jobTimer = null;

// ------------------------------------------------------------------ server
async function api(path, body) {
  const r = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(Object.assign({run: RUN, clip: CLIP}, body || {}))});
  let j; try { j = await r.json(); } catch (e) { j = {ok: false, error: 'bad response ' + r.status}; }
  if (!j.ok && !j.job) throw new Error(j.error || j.reply || ('HTTP ' + r.status));
  return j;
}
async function getJSON(path) {
  const r = await fetch(path); const j = await r.json();
  if (!j.ok) throw new Error(j.error || 'HTTP ' + r.status); return j;
}

// ------------------------------------------------------------------ timeline maths (mirror of editor.py)
function computeTimeline() {
  const segs = P.segments, durs = segs.map(s => (s.out - s.in) / s.speed);
  rows = []; let t = 0;
  segs.forEach((s, i) => {
    let tr = 0;
    if (i + 1 < segs.length && s.transition.type !== 'none') tr = Math.min(s.transition.dur, durs[i] / 2, durs[i + 1] / 2);
    rows.push({seg: s, i, start: t, dur: durs[i], tr}); t += durs[i] - tr;
  });
  total = Math.max(0.01, t);
  wins = rows.map((r, i) => [r.start + (i ? rows[i - 1].tr / 2 : 0), r.start + r.dur - r.tr / 2]);
}
function rowAt(t) { for (let i = 0; i < rows.length; i++) if (t < wins[i][1] || i === rows.length - 1) return i; return 0; }
function srcTime(r, t) { return r.seg.in + (t - r.start) * r.seg.speed; }
function outTime(r, st) { return r.start + (st - r.seg.in) / r.seg.speed; }

function captionWords() {
  const out = [];
  for (const w of P.captions.words) {
    const mid = (w.t0 + w.t1) / 2;
    rows.forEach((r, i) => {
      const s = r.seg; const [lo, hi] = wins[i];
      if (s.src !== w.src || !(s.in <= mid && mid < s.out)) return;
      const a = Math.max(lo, outTime(r, Math.max(w.t0, s.in))), b = Math.min(hi, outTime(r, Math.min(w.t1, s.out)));
      const m = outTime(r, mid);
      if (b - a > 0.02 && lo <= m && m < hi) out.push({id: w.id, word: w.text.trim(), start: a, end: b, hidden: w.hidden || !w.text.trim()});
    });
  }
  return out.sort((a, b) => a.start - b.start);
}

// caption blocks like subtitles._collect_word_blocks (+ a width check with the real font)
const measure = document.createElement('canvas').getContext('2d');
let capCache = {key: '', blocks: []};
function captionBlocks() {
  const st = P.captions.style;
  const words = captionWords().filter(w => !w.hidden);
  const key = JSON.stringify([words, st.max_chars, st.max_duration, st.font_name, st.font_size, st.uppercase, P.canvas.aspect]);
  if (key === capCache.key) return capCache.blocks;
  const fpx = st.font_size * 0.85 * H / 288;
  measure.font = `bold ${fpx}px "${st.font_name}"`;
  const budget = W * 0.9;
  const width = ws => measure.measureText(ws.map(w => st.uppercase ? w.word.toUpperCase() : w.word).join(' ')).width * (st.effect === 'pop' ? 1.05 : 1);
  const blocks = []; let cur = [];
  for (const w of words) {
    if (!cur.length) { cur = [w]; continue; }
    const len = cur.reduce((a, x) => a + x.word.length + 1, 0);
    const dur = w.end - cur[0].start;
    const tooWide = st.max_chars > 1 && width(cur.concat([w])) > budget;
    if (len + w.word.length > st.max_chars || dur > st.max_duration || tooWide) { blocks.push(cur); cur = [w]; } else cur.push(w);
  }
  if (cur.length) blocks.push(cur);
  capCache = {key, blocks}; return blocks;
}

// ------------------------------------------------------------------ history
function snapshot() { return JSON.stringify(P); }
function commit() {
  const s = snapshot();
  if (s === committed) return;
  hist.push(committed); if (hist.length > 200) hist.shift();
  committed = s; fut.length = 0; scheduleSave(); updateUndo();
}
function undo() {
  commit(); if (!hist.length) return;
  fut.push(committed); committed = hist.pop(); P = JSON.parse(committed); afterLoad(false); scheduleSave(); updateUndo();
}
function redo() {
  if (!fut.length) return;
  hist.push(committed); committed = fut.pop(); P = JSON.parse(committed); afterLoad(false); scheduleSave(); updateUndo();
}
function updateUndo() { $('#undo').disabled = !hist.length; $('#redo').disabled = !fut.length; }
function change(fn, structural = true) { fn(); computeTimeline(); if (structural) { commit(); drawTimeline(); renderPanel(); } draw(); }

function scheduleSave() {
  $('#saveState').textContent = 'Unsaved'; clearTimeout(saveTimer);
  saveTimer = setTimeout(save, 1200);
}
async function save() {
  clearTimeout(saveTimer); if (saving) { saveTimer = setTimeout(save, 500); return; }
  saving = true; $('#saveState').textContent = 'Saving…';
  try { await api('/api/editor/save', {project: P}); $('#saveState').textContent = 'Saved'; }
  catch (e) { $('#saveState').textContent = 'Not saved: ' + e.message; }
  finally { saving = false; }
}

// ------------------------------------------------------------------ loading
async function load() {
  if (!RUN || !CLIP) { document.body.innerHTML = '<p style="padding:20px">Open the editor from a run’s review page.</p>'; return; }
  $('#back').href = `/runs/${encodeURIComponent(RUN)}/review.html`;
  try { D = await getJSON(`/api/editor/project?run=${encodeURIComponent(RUN)}&clip=${encodeURIComponent(CLIP)}`); }
  catch (e) { $('#saveState').textContent = 'Could not open: ' + e.message; return; }
  P = D.project; committed = snapshot();
  for (const f of D.fonts) { try { const ff = new FontFace(f.name, `url(${f.url})`); document.fonts.add(ff); ff.load().then(() => { capCache.key = ''; draw(); }).catch(() => {}); } catch (e) {} }
  $('#clipPick').innerHTML = D.clips.map(c => `<option value="${esc(c.name)}" ${c.name === P.clip ? 'selected' : ''}>${esc(c.name)} · ${esc(c.title).slice(0, 40)}</option>`).join('');
  $('#addClip').innerHTML = '<option value="">+ Add clip…</option>' + D.clips.map(c => `<option value="${esc(c.name)}">${esc(c.name)} · ${esc(c.title).slice(0, 30)}</option>`).join('');
  $('#title').textContent = P.title || P.clip;
  buildVideos(); afterLoad(true); updateUndo(); $('#saveState').textContent = 'Saved';
  refreshHook(); requestAnimationFrame(tick);
}
function buildVideos() {
  const box = $('#vids'); box.innerHTML = ''; const notes = [];
  for (const [sid, px] of Object.entries(D.proxies)) {
    if (!px.url) { notes.push(`Preview for ${sid} is missing: ${px.error || ''}`); continue; }
    const v = document.createElement('video'); v.src = px.url; v.preload = 'auto'; v.playsInline = true; v.dataset.src = sid;
    v.addEventListener('loadeddata', () => draw()); box.appendChild(v); vids[sid] = v;
  }
  $('#notice').classList.toggle('hidden', !notes.length); $('#notice').textContent = notes.join(' ');
}
function afterLoad(first) {
  computeTimeline(); capCache.key = '';
  if (!P.segments.find(s => s.id === sel.id) && sel.kind === 'seg') sel = {kind: 'seg', id: P.segments[0].id};
  [W, H] = D.aspects[P.canvas.aspect]; layoutStage();
  if (first) fitZoom();
  T = clamp(T, 0, total); seek(T); drawTimeline(); renderPanel(); draw();
}

// ------------------------------------------------------------------ stage / preview
function layoutStage() {
  const wrap = $('#stageWrap'); const r = wrap.getBoundingClientRect();
  K = Math.min((r.width - 20) / W, (r.height - 20) / H); K = Math.max(K, 0.05);
  const st = $('#stage'); st.style.width = W * K + 'px'; st.style.height = H * K + 'px';
  const c = $('#bg'); c.width = Math.max(2, Math.round(W * K / 4)); c.height = Math.max(2, Math.round(H * K / 4));
  capCache.key = '';
}
window.addEventListener('resize', () => { if (P) { layoutStage(); draw(); drawTimeline(); } });

function activeVideo() { const r = rows[curRow]; return r ? vids[r.seg.src] : null; }
function proxyTime(sid, st) { return st - (D.proxies[sid] ? D.proxies[sid].offset : 0); }
function fromProxy(sid, pt) { return pt + (D.proxies[sid] ? D.proxies[sid].offset : 0); }

function seek(t) {
  T = clamp(t, 0, total); curRow = rowAt(T);
  const r = rows[curRow]; if (!r) return;
  const v = vids[r.seg.src];
  for (const x of Object.values(vids)) if (x !== v) { x.pause(); x.style.display = 'none'; }
  if (v) { const pt = proxyTime(r.seg.src, srcTime(r, T)); if (Math.abs(v.currentTime - pt) > 0.03) v.currentTime = Math.max(0, pt); }
  syncAudio(); draw();
}
function play() {
  if (T >= total - 0.05) seek(0);
  playing = true; $('#tPlay').textContent = '❚❚'; startRow();
}
function pause() {
  playing = false; $('#tPlay').textContent = '▶'; for (const v of Object.values(vids)) v.pause(); $('#music').pause();
}
function startRow() {
  const r = rows[curRow]; const v = vids[r.seg.src]; if (!v) return;
  for (const x of Object.values(vids)) if (x !== v) x.pause();
  v.currentTime = Math.max(0, proxyTime(r.seg.src, srcTime(r, T)));
  v.playbackRate = r.seg.speed; applyVolume(); v.play().catch(() => {}); syncAudio(true);
}
function applyVolume() {
  const r = rows[curRow]; const v = r && vids[r.seg.src]; if (!v) return;
  v.muted = r.seg.mute; v.volume = clamp(r.seg.volume * P.audio.master, 0, 1);
}
function syncAudio(force) {
  const m = $('#music'); const mu = P.audio.music; const a = mu.asset && D.assets.find(x => x.name === mu.asset);
  if (!a) { m.pause(); return; }
  if (!m.src.endsWith(a.url)) m.src = a.url;
  const want = mu.offset + T;
  if (m.duration && isFinite(m.duration)) { const tt = want % m.duration; if (force || Math.abs(m.currentTime - tt) > 0.3) m.currentTime = tt; }
  if (playing) m.play().catch(() => {}); else m.pause();
}
function tick() {
  if (playing && rows.length) {
    const r = rows[curRow]; const v = vids[r.seg.src];
    if (v) {
      const st = fromProxy(r.seg.src, v.currentTime);
      let t = outTime(r, st);
      if (t >= wins[curRow][1] - 0.005 || st >= r.seg.out - 0.01 || v.ended) {
        if (curRow + 1 < rows.length) { curRow++; T = Math.max(t, wins[curRow][0]); startRow(); }
        else { T = total; pause(); }
      } else T = Math.max(t, 0);
    }
  }
  if (playing || drawNeeded) draw();
  requestAnimationFrame(tick);
}
let drawNeeded = false;

const LOOK_CSS = {none: '', warm: 'sepia(.12) saturate(1.12)', cool: 'hue-rotate(-8deg) saturate(1.05) brightness(1.02)',
  vivid: 'saturate(1.35) contrast(1.06)', punchy: 'contrast(1.15) saturate(1.2)', cinematic: 'contrast(1.1) saturate(.9) sepia(.08)',
  vintage: 'sepia(.35) contrast(.92) saturate(.85)', faded: 'contrast(.85) saturate(.85) brightness(1.05)', bw: 'grayscale(1)',
  noir: 'grayscale(1) contrast(1.3)'};
function lookCSS() {
  const lk = P.look;
  return `${LOOK_CSS[lk.preset] || ''} brightness(${1 + lk.brightness * 1.2}) contrast(${lk.contrast}) saturate(${lk.saturation})`.trim();
}
function pieceFrame(r, st) {
  // framing for the live preview: {mode, cx, cy, zoom, flip}
  const fr = r.seg.frame; const src = P.sources[r.seg.src];
  if (fr.mode !== 'auto') return fr;
  const lay = (src.layout || []).slice().sort((a, b) => a.t0 - b.t0);
  let L = lay.find(x => st >= x.t0 && st < x.t1) || (lay.length ? (st < lay[0].t0 ? lay[0] : lay[lay.length - 1]) : null);
  if (L && L.layout === 'track' && L.cx) return {mode: 'fill', cx: L.cx / src.w, cy: 0.5, zoom: 1, flip: fr.flip};
  if (L && (L.layout === 'fit' || L.layout === 'native')) return {mode: 'fit', cx: 0.5, cy: 0.5, zoom: 1, flip: fr.flip, nudge: L.layout === 'fit' ? -120 : 0};
  return {mode: 'fill', cx: 0.5, cy: 0.5, zoom: 1, flip: fr.flip};
}
function placeVideo(v, r, st) {
  const src = P.sources[r.seg.src]; const sw = src.w, sh = src.h; const fr = pieceFrame(r, st);
  let k, x, y;
  if (fr.mode === 'fill') {
    const cw = Math.min(sw, sh * W / H) / fr.zoom, ch = cw * H / W;
    const ox = clamp(fr.cx * sw - cw / 2, 0, sw - cw), oy = clamp(fr.cy * sh - ch / 2, 0, sh - ch);
    k = W / cw * K; x = -ox * k; y = -oy * k;
  } else {
    k = Math.min(W / sw, H / sh) * fr.zoom * K;
    x = (W * K - sw * k) / 2 + (fr.cx - 0.5) * W * K; y = (H * K - sh * k) / 2 + (fr.cy - 0.5) * H * K + (fr.nudge || 0) * K;
  }
  v.style.width = sw * k + 'px'; v.style.height = sh * k + 'px';
  v.style.transform = `translate(${x}px,${y}px)` + (fr.flip ? ` translate(${sw * k}px,0) scaleX(-1)` : '');
  v.style.filter = lookCSS(); v.style.display = 'block';
  return fr.mode;
}
function hexDim(hex, op) {
  const n = parseInt(hex.slice(1), 16); const f = x => Math.round(x * op);
  return `rgb(${f(n >> 16 & 255)},${f(n >> 8 & 255)},${f(n & 255)})`;
}
function rgba(hex, a) { const n = parseInt(hex.slice(1), 16); return `rgba(${n >> 16 & 255},${n >> 8 & 255},${n & 255},${a})`; }
function lum(hex) { const n = parseInt(hex.slice(1), 16); return (0.299 * (n >> 16 & 255) + 0.587 * (n >> 8 & 255) + 0.114 * (n & 255)) / 255; }

function draw() {
  drawNeeded = false; if (!P || !rows.length) return;
  const r = rows[curRow]; const v = vids[r.seg.src]; const st = srcTime(r, T);
  for (const x of Object.values(vids)) if (x !== v) x.style.display = 'none';
  const stage = $('#stage');
  if (v) {
    const mode = placeVideo(v, r, st);
    const bg = $('#bg');
    if (mode === 'fit' && P.canvas.bg === 'blur' && v.readyState >= 2) {
      const c = bg.getContext('2d'); const src = P.sources[r.seg.src];
      const s = Math.max(bg.width / src.w, bg.height / src.h);
      c.drawImage(v, (bg.width - src.w * s) / 2, (bg.height - src.h * s) / 2, src.w * s, src.h * s);
      bg.style.display = 'block'; bg.style.filter = `blur(14px) brightness(.8) ${lookCSS()}`;
    } else bg.style.display = 'none';
    stage.style.background = (mode === 'fit' && P.canvas.bg === 'color') ? P.canvas.bg_color : '#000';
  }
  $('#vig').style.opacity = P.look.vignette;
  // fades to black at the start / end
  const vd = P.video; let fade = 1;
  if (vd.fade_in > 0 && T < vd.fade_in) fade = T / vd.fade_in;
  if (vd.fade_out > 0 && T > total - vd.fade_out) fade = Math.min(fade, (total - T) / vd.fade_out);
  $('#vids').style.opacity = fade;
  drawImages(); drawHook(); drawCaptions(); drawTexts();
  $('#time').textContent = `${fmt(T)} / ${fmt(total)}`;
  $('#playhead').style.left = (78 + T * pps) + 'px';
  if (playing) followPlayhead();
}
function fmt(t) { t = Math.max(0, t); const m = Math.floor(t / 60); return `${m}:${(t - m * 60).toFixed(2).padStart(5, '0')}`; }

function drawCaptions() {
  const box = $('#cap'); const c = P.captions;
  if (!c.enabled) { box.innerHTML = ''; return; }
  const st = c.style; const blocks = captionBlocks();
  const b = blocks.find(b => T >= b[0].start && T < b[b.length - 1].end);
  if (!b) { box.innerHTML = ''; return; }
  let ai = b.length - 1; for (let i = 0; i < b.length - 1; i++) if (T < b[i + 1].start) { ai = i; break; }
  const u = H * K / 288; const fpx = st.font_size * 0.85 * u;
  const base = hexDim(st.font_color, st.base_opacity);
  const stroke = st.border_width * u * 2;
  const shadow = st.shadow ? `${st.shadow * u}px ${st.shadow * u}px 0 rgba(0,0,0,.55)` : 'none';
  const parts = b.map((w, i) => {
    let txt = esc(st.uppercase ? w.word.toUpperCase() : w.word);
    let css = `color:${base};-webkit-text-stroke:${stroke}px ${st.border_color};text-shadow:${shadow}`;
    if (i === ai) {
      const hl = st.highlight_color;
      if (st.effect === 'pop') css = `color:${hl};-webkit-text-stroke:${stroke}px ${st.border_color};text-shadow:${shadow};transform:scale(1.08)`;
      else if (st.effect === 'glow') css = `color:#fff;-webkit-text-stroke:${Math.max(3, st.border_width + 2) * u}px ${hl};text-shadow:0 0 ${6 * u}px ${hl}`;
      else if (st.effect === 'box') css = `color:#fff;-webkit-text-stroke:${Math.max(4, st.border_width + 3) * u * 2}px ${hl}`;
      else if (st.effect === 'highlight') css = `color:${lum(hl) > .6 ? '#000' : st.font_color};background:${hl};padding:0 ${fpx * .12}px;border-radius:${fpx * .08}px;-webkit-text-stroke:0`;
      else css = `color:${hl};-webkit-text-stroke:${stroke}px ${st.border_color};text-shadow:${shadow}`;
    } else if (st.reveal && i > ai) css += ';visibility:hidden';
    return `<span style="${css}">${txt}</span>`;
  }).join(' ');
  let pos;
  const mv = st.margin_v * u;
  if (st.alignment === 'top') pos = `top:${mv}px`; else if (st.alignment === 'middle') pos = 'top:50%;transform:translateY(-50%)'; else pos = `bottom:${mv}px`;
  const bgc = st.bg_opacity > 0 ? `background:${rgba(st.bg_color, st.bg_opacity)};padding:${fpx * .1}px ${fpx * .25}px;border-radius:${fpx * .12}px;` : '';
  box.style.height = H * K + 'px';
  box.innerHTML = `<div class="line" style="${pos};font-family:'${esc(st.font_name)}';font-size:${fpx}px"><span style="${bgc}display:inline;transform:none">${parts}</span></div>`;
}

function textAnim(t, lt, dur) {
  // returns {op, tf, chars}
  const out = {op: 1, tf: '', chars: null};
  const e = Math.min(0.25, dur / 3);
  if (t.anim === 'fade') out.op = Math.min(1, lt / e, (dur - lt) / e);
  else if (t.anim === 'pop') { const s = lt < 0.18 ? 0.4 + 0.72 * lt / 0.18 : lt < 0.26 ? 1.12 - 0.12 * (lt - 0.18) / 0.08 : 1; out.tf = ` scale(${s})`; out.op = Math.min(1, (dur - lt) / Math.min(.15, dur / 4)); }
  else if (t.anim === 'slide') { const p = Math.min(1, lt / 0.22); out.tf = ` translateY(${(1 - p) * H * 0.04 * K}px)`; out.op = Math.min(p * 1.5, 1, (dur - lt) / Math.min(.2, dur / 4)); }
  else if (t.anim === 'typewriter') { const n = t.text.length; const step = clamp(dur * 0.6 / Math.max(1, n), 0.02, 0.08); out.chars = Math.min(n, Math.floor(lt / step) + 1); }
  return out;
}
function drawTexts() {
  const box = $('#texts'); const want = new Set();
  for (const t of P.texts) {
    if (!(T >= t.start && T < t.end) && !(sel.kind === 'text' && sel.id === t.id && !playing)) continue;
    want.add(t.id);
    let el = box.querySelector(`[data-id="${t.id}"]`);
    if (!el) { el = document.createElement('div'); el.className = 'tx'; el.dataset.id = t.id; box.appendChild(el); dragOnStage(el, 'text', t.id); }
    const inTime = T >= t.start && T < t.end;
    const a = inTime ? textAnim(t, T - t.start, t.end - t.start) : {op: 0.35, tf: '', chars: null};
    let txt = t.uppercase ? t.text.toUpperCase() : t.text; if (a.chars !== null) txt = txt.slice(0, a.chars);
    const fs = t.size * K;
    const box3 = t.bg_opacity > 0;
    el.textContent = txt;
    el.style.cssText = `left:${t.x * W * K}px;top:${t.y * H * K}px;font-family:'${t.font}';font-size:${fs}px;color:${t.color};` +
      `opacity:${a.op};transform:translate(-50%,-50%) rotate(${-t.rotate}deg)${a.tf};` +
      (box3 ? `background:${rgba(t.bg_color, t.bg_opacity)};padding:${fs * .18}px ${fs * .3}px;border-radius:${fs * .12}px;` :
        `-webkit-text-stroke:${t.outline * K * 2}px ${t.outline_color};paint-order:stroke fill;`) +
      (t.shadow ? `text-shadow:${t.shadow * K * 2}px ${t.shadow * K * 2}px 0 rgba(0,0,0,.6);` : '');
    el.classList.toggle('sel', sel.kind === 'text' && sel.id === t.id);
  }
  for (const el of $$('.tx', box)) if (!want.has(el.dataset.id)) el.remove();
}
function drawImages() {
  const box = $('#imgs'); const want = new Set();
  for (const im of P.images) {
    const a = D.assets.find(x => x.name === im.asset); if (!a) continue;
    const selIt = sel.kind === 'img' && sel.id === im.id;
    if (!(T >= im.start && T < im.end) && !(selIt && !playing)) continue;
    want.add(im.id);
    let el = box.querySelector(`[data-id="${im.id}"]`);
    if (!el) { el = document.createElement('img'); el.dataset.id = im.id; el.draggable = false; box.appendChild(el); dragOnStage(el, 'img', im.id); }
    if (!el.src.endsWith(a.url)) el.src = a.url;
    let op = im.opacity; const lt = T - im.start, dur = im.end - im.start;
    if (!(T >= im.start && T < im.end)) op = 0.35;
    else if (im.fade) { const e = Math.min(.25, dur / 3); op *= Math.min(1, lt / e, (dur - lt) / e); }
    el.style.cssText = `left:${im.x * W * K}px;top:${im.y * H * K}px;width:${im.w * W * K}px;opacity:${op}`;
    el.classList.toggle('sel', selIt);
  }
  for (const el of $$('img', box)) if (!want.has(el.dataset.id)) el.remove();
}
function drawHook() {
  const el = $('#hook'); const hk = P.hook;
  const on = hk.enabled && hk.text.trim() && (!hk.seconds || T <= hk.seconds) && hookImg && hookImg.url;
  if (!on) { el.innerHTML = ''; return; }
  const f = W / 1080;
  if (!el.firstChild || el.firstChild.getAttribute('src') !== hookImg.url) el.innerHTML = `<img src="${hookImg.url}" style="display:block;width:100%">`;
  el.style.top = hookImg.y * K + 'px'; el.style.width = hookImg.w * f * K + 'px';
}
let hookTimer = null;
function refreshHook() {
  clearTimeout(hookTimer);
  hookTimer = setTimeout(async () => {
    if (!P.hook.enabled || !P.hook.text.trim()) { hookImg = null; draw(); return; }
    try { hookImg = await api('/api/editor/hook', {project: P}); draw(); } catch (e) { hookImg = null; }
  }, 350);
}

// drag texts and pictures around the stage
function dragOnStage(el, kind, id) {
  el.addEventListener('pointerdown', ev => {
    ev.preventDefault(); ev.stopPropagation(); if (playing) pause();
    select(kind, id);
    const list = kind === 'text' ? P.texts : P.images; const it = list.find(x => x.id === id); if (!it) return;
    const sr = $('#stage').getBoundingClientRect();
    const ox = it.x - (ev.clientX - sr.left) / sr.width, oy = it.y - (ev.clientY - sr.top) / sr.height;
    const mv = e => { it.x = clamp((e.clientX - sr.left) / sr.width + ox, 0, 1); it.y = clamp((e.clientY - sr.top) / sr.height + oy, 0, 1); draw(); syncPanelValues(); };
    const up = () => { window.removeEventListener('pointermove', mv); window.removeEventListener('pointerup', up); commit(); renderPanel(); };
    window.addEventListener('pointermove', mv); window.addEventListener('pointerup', up);
  });
}

// ------------------------------------------------------------------ timeline UI
function fitZoom() {
  const w = $('#tlscroll').clientWidth - 100; pps = clamp(w / Math.max(total, 1), 4, 400);
  $('#zoom').value = 0; $('#zoom').dataset.base = pps;
}
function followPlayhead() {
  const sc = $('#tlscroll'); const x = 78 + T * pps;
  if (x > sc.scrollLeft + sc.clientWidth - 40 || x < sc.scrollLeft + 78) sc.scrollLeft = x - 120;
}
function drawTimeline() {
  const inner = $('#tlinner'); const width = 78 + total * pps + 200;
  inner.style.width = width + 'px';
  // ruler
  const step = [0.5, 1, 2, 5, 10, 15, 30, 60].find(s => s * pps >= 60) || 60;
  let rh = '';
  for (let t = 0; t <= total + step; t += step) rh += `<div class="tick" style="left:${t * pps}px">${fmt(t).replace(/\.\d+$/, '')}</div>`;
  $('#ruler').innerHTML = rh;
  // video track
  const tv = $('#trVideo'); tv.innerHTML = '<span class="tname">Video</span>';
  rows.forEach((r, i) => {
    const s = r.seg; const src = P.sources[s.src];
    const b = document.createElement('div'); b.className = 'blk seg' + (sel.kind === 'seg' && sel.id === s.id ? ' sel' : '');
    b.style.left = (r.start * pps) + 'px'; b.style.width = Math.max(6, r.dur * pps) + 'px';
    b.innerHTML = `${esc(src.clip)} · ${r.dur.toFixed(1)}s${s.speed !== 1 ? ' · ' + s.speed + 'x' : ''}${s.mute ? ' · muted' : ''}<span class="h l"></span><span class="h r"></span>`;
    b.title = `${src.clip}: ${s.in.toFixed(2)}–${s.out.toFixed(2)}s of the source`;
    tv.appendChild(b); segDrag(b, s, r);
    if (i < rows.length - 1) {
      const d = document.createElement('div'); d.className = 'tr' + (s.transition.type !== 'none' ? ' on' : '');
      d.style.left = ((r.start + r.dur - r.tr / 2) * pps) + 'px'; d.title = 'Transition: ' + s.transition.type;
      d.onclick = e => { e.stopPropagation(); select('seg', s.id); setTab('clip'); setTimeout(() => { const x = $('#transSel'); if (x) x.focus(); }, 0); };
      tv.appendChild(d);
    }
  });
  // captions track
  const tc = $('#trCap'); tc.innerHTML = '<span class="tname">Captions</span>';
  if (P.captions.enabled) for (const w of captionWords()) {
    const e = document.createElement('div'); e.className = 'wd' + (w.hidden ? ' hid' : '') + (sel.kind === 'word' && sel.id === w.id ? ' sel' : '');
    e.style.left = (w.start * pps) + 'px'; e.style.width = Math.max(2, (w.end - w.start) * pps - 1) + 'px';
    e.textContent = w.word; e.title = w.word;
    e.onclick = ev => { ev.stopPropagation(); select('word', w.id); setTab('words'); seek(w.start + 0.01); };
    tc.appendChild(e);
  }
  // text and picture tracks
  const tt = $('#trText'); tt.innerHTML = '<span class="tname">Text</span>';
  for (const t of P.texts) tt.appendChild(itemBlock('txt', 'text', t, t.text));
  const ti = $('#trImg'); ti.innerHTML = '<span class="tname">Pictures</span>';
  for (const im of P.images) ti.appendChild(itemBlock('img', 'img', im, im.asset));
  const tm = $('#trMusic'); tm.innerHTML = '<span class="tname">Music</span>';
  if (P.audio.music.asset) {
    const b = document.createElement('div'); b.className = 'blk mus'; b.style.left = '0px'; b.style.width = total * pps + 'px';
    b.textContent = `♪ ${P.audio.music.asset} · ${Math.round(P.audio.music.volume * 100)}%${P.audio.music.duck ? ' · ducks under speech' : ''}`;
    b.onclick = () => setTab('media'); tm.appendChild(b);
  }
  draw();
}
function itemBlock(cls, kind, it, label) {
  const b = document.createElement('div'); b.className = `blk ${cls}` + (sel.kind === kind && sel.id === it.id ? ' sel' : '');
  b.style.left = (it.start * pps) + 'px'; b.style.width = Math.max(6, (it.end - it.start) * pps) + 'px';
  b.innerHTML = `${esc(label)}<span class="h l"></span><span class="h r"></span>`;
  b.addEventListener('pointerdown', ev => {
    ev.preventDefault(); if (playing) pause(); select(kind, it.id); setTab(kind === 'text' ? 'text' : 'media');
    const x0 = ev.clientX, a0 = it.start, b0 = it.end; const hnd = ev.target.classList.contains('l') ? 'l' : ev.target.classList.contains('r') ? 'r' : 'm';
    const mv = e => {
      const dt = (e.clientX - x0) / pps;
      if (hnd === 'l') it.start = clamp(a0 + dt, 0, b0 - 0.1);
      else if (hnd === 'r') it.end = clamp(b0 + dt, a0 + 0.1, total);
      else { const d = b0 - a0; it.start = clamp(a0 + dt, 0, Math.max(0, total - d)); it.end = it.start + d; }
      it.start = +it.start.toFixed(3); it.end = +it.end.toFixed(3);
      b.style.left = (it.start * pps) + 'px'; b.style.width = Math.max(6, (it.end - it.start) * pps) + 'px'; draw();
    };
    const up = () => { window.removeEventListener('pointermove', mv); window.removeEventListener('pointerup', up); commit(); drawTimeline(); renderPanel(); };
    window.addEventListener('pointermove', mv); window.addEventListener('pointerup', up);
  });
  return b;
}
function segDrag(b, s, r) {
  b.addEventListener('pointerdown', ev => {
    ev.preventDefault(); if (playing) pause();
    const hnd = ev.target.classList.contains('l') ? 'l' : ev.target.classList.contains('r') ? 'r' : 'm';
    select('seg', s.id);
    const x0 = ev.clientX, in0 = s.in, out0 = s.out; const win = P.sources[s.src].window; let moved = false;
    const mv = e => {
      const dx = e.clientX - x0; if (Math.abs(dx) > 3) moved = true;
      const dt = dx / pps * s.speed;
      if (hnd === 'l') { s.in = +clamp(in0 + dt, win[0], out0 - 0.2).toFixed(3); computeTimeline(); seek(rows[r.i].start); drawTimeline(); }
      else if (hnd === 'r') { s.out = +clamp(out0 + dt, in0 + 0.2, win[1]).toFixed(3); computeTimeline(); const rr = rows[r.i]; seek(rr.start + rr.dur - 0.02); drawTimeline(); }
      else { b.classList.add('drag'); b.style.transform = `translateX(${dx}px)`; }
    };
    const up = e => {
      window.removeEventListener('pointermove', mv); window.removeEventListener('pointerup', up);
      if (hnd === 'm') {
        b.classList.remove('drag'); b.style.transform = '';
        if (moved) {
          const x = (e.clientX - $('#tlinner').getBoundingClientRect().left - 78) / pps;
          let to = rows.findIndex(rr => x < rr.start + rr.dur / 2); if (to < 0) to = rows.length;
          const from = P.segments.indexOf(s); if (to > from) to--;
          if (to !== from) { P.segments.splice(from, 1); P.segments.splice(to, 0, s); }
        } else { const x = (e.clientX - $('#tlinner').getBoundingClientRect().left - 78) / pps; seek(x); }
      }
      computeTimeline(); commit(); drawTimeline(); renderPanel();
    };
    window.addEventListener('pointermove', mv); window.addEventListener('pointerup', up);
  });
}
function rulerSeek(ev) {
  const x = (ev.clientX - $('#tlinner').getBoundingClientRect().left - 78) / pps; if (playing) pause(); seek(x);
}
$('#ruler').addEventListener('pointerdown', ev => {
  rulerSeek(ev); const mv = e => rulerSeek(e);
  const up = () => { window.removeEventListener('pointermove', mv); window.removeEventListener('pointerup', up); };
  window.addEventListener('pointermove', mv); window.addEventListener('pointerup', up);
});
$('#zoom').addEventListener('input', e => { const base = +e.target.dataset.base || pps; pps = base * Math.pow(12, e.target.value / 100); drawTimeline(); });

// ------------------------------------------------------------------ editing operations
function uid(p) { return p + Math.random().toString(16).slice(2, 10); }
function selectedSeg() { return P.segments.find(s => s.id === sel.id); }
function select(kind, id) { sel = {kind, id}; drawTimeline(); renderPanel(); }
function splitAtPlayhead() {
  const r = rows[rowAt(T)]; const s = r.seg; const st = srcTime(r, T);
  if (st - s.in < 0.2 || s.out - st < 0.2) return toast('Move the playhead inside a piece (at least 0.2 s from its edges) to split it.');
  change(() => {
    const b = JSON.parse(JSON.stringify(s)); b.id = uid('g'); b.in = +st.toFixed(3); s.out = +st.toFixed(3);
    b.transition = s.transition; s.transition = {type: 'none', dur: 0.4};
    P.segments.splice(P.segments.indexOf(s) + 1, 0, b); sel = {kind: 'seg', id: b.id};
  });
}
function deleteSel() {
  if (sel.kind === 'seg') { if (P.segments.length < 2) return toast('The timeline needs at least one piece.'); change(() => { const i = P.segments.findIndex(s => s.id === sel.id); P.segments.splice(i, 1); sel = {kind: 'seg', id: P.segments[Math.min(i, P.segments.length - 1)].id}; }); }
  else if (sel.kind === 'text') change(() => { P.texts = P.texts.filter(t => t.id !== sel.id); sel = {kind: 'seg', id: null}; });
  else if (sel.kind === 'img') change(() => { P.images = P.images.filter(t => t.id !== sel.id); sel = {kind: 'seg', id: null}; });
  else if (sel.kind === 'word') change(() => { const w = P.captions.words.find(w => w.id === sel.id); if (w) w.hidden = true; });
  seek(T);
}
function duplicateSel() {
  if (sel.kind === 'seg') change(() => { const s = selectedSeg(); if (!s) return; const b = JSON.parse(JSON.stringify(s)); b.id = uid('g'); P.segments.splice(P.segments.indexOf(s) + 1, 0, b); sel.id = b.id; });
  else if (sel.kind === 'text' || sel.kind === 'img') change(() => { const list = sel.kind === 'text' ? P.texts : P.images; const t = list.find(x => x.id === sel.id); if (!t) return; const b = JSON.parse(JSON.stringify(t)); b.id = uid(sel.kind === 'text' ? 't' : 'i'); const d = b.end - b.start; b.start = Math.min(total - 0.1, t.end); b.end = b.start + d; list.push(b); sel.id = b.id; });
}
function moveSeg(d) {
  const s = selectedSeg(); if (!s) return; const i = P.segments.indexOf(s), j = i + d; if (j < 0 || j >= P.segments.length) return;
  change(() => { P.segments.splice(i, 1); P.segments.splice(j, 0, s); });
}
function addText(preset) {
  const base = {title: {text: 'Your title', size: 140, y: 0.22, font: 'Luckiest Guy', anim: 'pop', outline: 6},
    subtitle: {text: 'Subtitle', size: 90, y: 0.32, font: 'Poppins ExtraBold', anim: 'fade', outline: 4},
    label: {text: 'LABEL', size: 72, y: 0.15, font: 'Montserrat ExtraBold', anim: 'slide', outline: 0, bg_opacity: 0.85, bg_color: '#7C5CFF'},
    callout: {text: 'Wait for it…', size: 120, y: 0.7, font: 'Bangers', anim: 'typewriter', outline: 5, color: '#FFE500'}}[preset || 'title'];
  const t = Object.assign({id: uid('t'), start: +T.toFixed(2), end: +Math.min(total, T + 3).toFixed(2), x: 0.5, color: '#FFFFFF',
    outline_color: '#000000', bg_color: '#000000', bg_opacity: 0, shadow: 0, rotate: 0, uppercase: false}, base);
  if (t.end - t.start < 0.5) { t.start = Math.max(0, total - 3); t.end = total; }
  change(() => { P.texts.push(t); sel = {kind: 'text', id: t.id}; }); setTab('text');
}
function addImage(asset) {
  const im = {id: uid('i'), asset, start: +T.toFixed(2), end: +Math.min(total, T + 3).toFixed(2), x: 0.5, y: 0.3, w: 0.4, opacity: 1, fade: true};
  if (im.end - im.start < 0.5) { im.start = Math.max(0, total - 3); im.end = total; }
  change(() => { P.images.push(im); sel = {kind: 'img', id: im.id}; });
}
async function addClip(name) {
  if (!name) return; commit();
  try {
    const j = await api('/api/editor/add_clip', {project: P, other: name});
    hist.push(committed); fut.length = 0; D = Object.assign(D, j); P = j.project; committed = snapshot();
    buildVideos(); sel = {kind: 'seg', id: j.new_segment}; afterLoad(true); updateUndo(); toast(`Added ${name} at the end.`);
  } catch (e) { toast('Could not add: ' + e.message); }
  $('#addClip').value = '';
}
let toastTimer = null;
function toast(msg) { const n = $('#notice'); n.textContent = msg; n.classList.remove('hidden'); clearTimeout(toastTimer); toastTimer = setTimeout(() => n.classList.add('hidden'), 3500); }

// ------------------------------------------------------------------ inspector panel
// generic binding: <input data-k="captions.style.font_size">; "seg." means the selected segment, "it." the selected item
function target(path) {
  let obj = P, parts = path.split('.');
  if (parts[0] === 'seg') { obj = selectedSeg(); parts = parts.slice(1); }
  else if (parts[0] === 'it') { obj = (sel.kind === 'text' ? P.texts : sel.kind === 'img' ? P.images : P.captions.words).find(x => x.id === sel.id); parts = parts.slice(1); }
  for (let i = 0; i < parts.length - 1; i++) obj = obj && obj[parts[i]];
  return [obj, parts[parts.length - 1]];
}
function getv(path) { const [o, k] = target(path); return o ? o[k] : undefined; }
function setv(path, v) { const [o, k] = target(path); if (o) o[k] = v; }
function bindPanel() {
  for (const el of $$('[data-k]', $('#panel'))) {
    const k = el.dataset.k; const v = getv(k);
    if (el.type === 'checkbox') el.checked = !!v; else if (v !== undefined && v !== null) el.value = v;
    const out = el.parentElement.querySelector('.v'); if (out) out.textContent = fmtv(el, v);
    const read = () => el.type === 'checkbox' ? el.checked : (el.type === 'range' || el.type === 'number') ? +el.value : el.value;
    el.addEventListener('input', () => {
      setv(k, read()); if (out) out.textContent = fmtv(el, read());
      if (k.startsWith('captions.style')) P.captions.preset = 'custom';
      computeTimeline(); capCache.key = ''; if (k.startsWith('hook.')) refreshHook(); if (k.startsWith('seg.') || k.startsWith('audio')) applyVolume();
      draw(); if (el.dataset.tl !== undefined) drawTimeline();
    });
    el.addEventListener('change', () => { commit(); if (el.dataset.re !== undefined) { drawTimeline(); renderPanel(); } if (k.startsWith('canvas.')) { afterLoad(false); refreshHook(); } });
  }
}
function syncPanelValues() { for (const el of $$('[data-k]', $('#panel'))) { const v = getv(el.dataset.k); if (el.type !== 'checkbox' && v !== undefined && document.activeElement !== el) el.value = v; } }
function fmtv(el, v) { if (el.type !== 'range') return ''; const p = el.dataset.fmt; if (p === '%') return Math.round(v * 100) + '%'; if (p === 'x') return (+v).toFixed(2) + 'x'; if (p === 's') return (+v).toFixed(2) + 's'; return (+v).toFixed(el.step && el.step.includes('.') ? (el.step.split('.')[1].length) : 0); }
const rng = (label, k, min, max, step, fmt = '', extra = '') => `<div class="f"><label>${label}</label><input type="range" data-k="${k}" min="${min}" max="${max}" step="${step}" data-fmt="${fmt}" ${extra}><span class="v"></span></div>`;
const num = (label, k, min, max, step, extra = '') => `<div class="f"><label>${label}</label><input type="number" data-k="${k}" min="${min}" max="${max}" step="${step}" ${extra}><span></span></div>`;
const chk = (label, k, extra = '') => `<div class="f"><label>${label}</label><input type="checkbox" data-k="${k}" ${extra}><span></span></div>`;
const col = (label, k) => `<div class="f"><label>${label}</label><input type="color" data-k="${k}"><span></span></div>`;
const sel_ = (label, k, opts, extra = '') => `<div class="f"><label>${label}</label><select data-k="${k}" ${extra}>${opts.map(o => Array.isArray(o) ? `<option value="${esc(o[0])}">${esc(o[1])}</option>` : `<option>${esc(o)}</option>`).join('')}</select><span></span></div>`;
const txt = (label, k) => `<div class="f"><label>${label}</label><input type="text" data-k="${k}"><span></span></div>`;

function setTab(t) { tab = t; $$('#tabs button').forEach(b => b.classList.toggle('on', b.dataset.tab === t)); renderPanel(); }
$$('#tabs button').forEach(b => b.onclick = () => setTab(b.dataset.tab));

function renderPanel() {
  if (!P) return;
  const fn = {clip: panelClip, captions: panelCaptions, words: panelWords, text: panelText, media: panelMedia, look: panelLook, audio: panelAudio, export: panelExport}[tab];
  const scroll = $('#panel').scrollTop; $('#panel').innerHTML = fn(); bindPanel(); wirePanel(); $('#panel').scrollTop = scroll;
}
function panelClip() {
  const s = selectedSeg();
  let h = '<h3>Canvas</h3>' + sel_('Aspect ratio', 'canvas.aspect', Object.keys(D.aspects).map(a => [a, {'9:16': '9:16 TikTok / Reels / Shorts', '1:1': '1:1 square', '4:5': '4:5 feed', '16:9': '16:9 YouTube'}[a] || a])) +
    sel_('Fit background', 'canvas.bg', [['blur', 'Blurred video'], ['color', 'Solid colour']]) + col('Background colour', 'canvas.bg_color');
  if (!s) return h + '<p class="mut">Click a piece on the video track to edit it.</p>';
  const src = P.sources[s.src]; const r = rows.find(x => x.seg === s);
  h += `<h3>Selected piece</h3><p class="mut small">${esc(src.clip)} · source ${s.in.toFixed(2)}–${s.out.toFixed(2)}s · on the timeline ${fmt(r.start)}–${fmt(r.start + r.dur)}. Drag its edges on the timeline to trim, drag the middle to move it.</p>` +
    num('Start (source s)', 'seg.in', src.window[0], src.window[1], 0.01, 'data-tl data-re') + num('End (source s)', 'seg.out', src.window[0], src.window[1], 0.01, 'data-tl data-re') +
    rng('Speed', 'seg.speed', 0.25, 4, 0.05, 'x', 'data-tl') +
    `<div class="chips" style="margin:-2px 0 6px 116px">${[0.5, 0.75, 1, 1.25, 1.5, 2].map(x => `<button data-speed="${x}">${x}x</button>`).join('')}</div>` +
    rng('Volume', 'seg.volume', 0, 3, 0.05, '%') + chk('Mute', 'seg.mute', 'data-tl') +
    '<h3>Framing</h3>' + sel_('Mode', 'seg.frame.mode', [['auto', 'Auto (follow the speaker, from the pipeline)'], ['fill', 'Fill and crop (pan / zoom)'], ['fit', 'Fit whole frame']], 'data-re');
  if (s.frame.mode !== 'auto') h += rng('Pan left / right', 'seg.frame.cx', 0, 1, 0.005, '%') + rng('Pan up / down', 'seg.frame.cy', 0, 1, 0.005, '%') + rng('Zoom', 'seg.frame.zoom', 1, 4, 0.01, 'x');
  h += chk('Mirror', 'seg.frame.flip');
  if (P.segments.indexOf(s) < P.segments.length - 1) h += '<h3>Transition into the next piece</h3>' +
    `<div class="f"><label>Type</label><select id="transSel" data-k="seg.transition.type" data-tl>${D.transitions.map(t => `<option>${t}</option>`).join('')}</select><span></span></div>` +
    rng('Length', 'seg.transition.dur', 0.1, 2, 0.05, 's', 'data-tl') + `<div class="chips" style="margin-left:116px"><button id="trAll">Use on every cut</button></div>`;
  h += `<h3>Piece actions</h3><div class="chips"><button id="pSplit">✂ Split at playhead</button><button id="pDup">⧉ Duplicate</button><button id="pDel">🗑 Delete</button><button id="pReset">Reset framing</button></div>`;
  return h;
}
function fontButtons(cur, key) {
  const cats = {}; for (const f of D.fonts) (cats[f.category] = cats[f.category] || []).push(f);
  return Object.entries(cats).map(([c, fs]) => `<div class="mut small" style="margin:6px 0 3px">${esc(c)}</div><div class="fonts">` +
    fs.map(f => `<button data-font="${esc(f.name)}" data-fkey="${key}" class="${f.name === cur ? 'on' : ''}" style="font-family:'${esc(f.name)}'">Aa Hello<small>${esc(f.name)}</small></button>`).join('') + '</div>').join('');
}
function panelCaptions() {
  const st = P.captions.style;
  let h = chk('Show captions', 'captions.enabled', 'data-tl') + '<h3>Style presets</h3><div class="presets">' +
    Object.entries(D.presets).map(([n, p]) => `<button data-preset="${esc(n)}" class="${P.captions.preset === n ? 'on' : ''}" style="font-family:'${esc(p.font_name)}';color:${p.highlight_color};${p.bg_opacity ? `background:${rgba(p.bg_color, p.bg_opacity)}` : ''};-webkit-text-stroke:${Math.min(2, p.border_width / 2)}px ${p.border_color}">${esc(p.uppercase ? n.toUpperCase() : n)}</button>`).join('') + '</div>';
  h += '<h3>Font</h3>' + fontButtons(st.font_name, 'captions.style.font_name') +
    rng('Size', 'captions.style.font_size', 12, 160, 1) + chk('ALL CAPS', 'captions.style.uppercase') +
    '<h3>Colours</h3>' + col('Text', 'captions.style.font_color') + col('Spoken word', 'captions.style.highlight_color') + col('Outline', 'captions.style.border_color') +
    rng('Outline width', 'captions.style.border_width', 0, 10, 0.5) + rng('Shadow', 'captions.style.shadow', 0, 6, 1) +
    rng('Unspoken words', 'captions.style.base_opacity', 0.05, 1, 0.05, '%') + col('Box colour', 'captions.style.bg_color') + rng('Box behind line', 'captions.style.bg_opacity', 0, 1, 0.05, '%') +
    '<h3>Animation</h3>' + sel_('Spoken word', 'captions.style.effect', [['pop', 'Pop (grows)'], ['highlight', 'Highlight box'], ['glow', 'Glow'], ['box', 'Thick outline'], ['none', 'Colour only']]) +
    chk('Reveal word by word', 'captions.style.reveal') +
    '<h3>Layout</h3>' + rng('Max letters / line', 'captions.style.max_chars', 1, 40, 1) +
    `<div class="chips" style="margin:-2px 0 6px 116px"><button data-mc="1">1 word</button><button data-mc="9">short</button><button data-mc="18">normal</button><button data-mc="30">long</button></div>` +
    rng('Max seconds / line', 'captions.style.max_duration', 0.3, 6, 0.1, 's') +
    sel_('Position', 'captions.style.alignment', [['bottom', 'Bottom'], ['middle', 'Middle'], ['top', 'Top']]) + rng('Distance from edge', 'captions.style.margin_v', 0, 140, 1);
  return h;
}
function panelWords() {
  const ws = captionWords(); const cur = ws.find(w => T >= w.start && T < w.end);
  let h = `<p class="mut small">Edit what each caption says and when. Times are on the finished video. ± moves a word by 0.05 s; ⇤⇥ set its start or end to the playhead.</p>
  <div class="row" style="margin-bottom:6px"><input id="findTxt" type="text" placeholder="find" style="width:90px"><input id="replTxt" type="text" placeholder="replace with" style="width:110px"><button id="doRepl">Replace all</button></div>
  <div class="row" style="margin-bottom:8px"><span class="mut">Shift all captions</span><button data-shift="-0.1">−0.1s</button><button data-shift="-0.05">−0.05s</button><button data-shift="0.05">+0.05s</button><button data-shift="0.1">+0.1s</button></div><div class="words">`;
  for (const w of ws) {
    const sw = P.captions.words.find(x => x.id === w.id); if (!sw) continue;
    h += `<div class="wrow ${sw.hidden ? 'hid' : ''} ${cur && cur.id === w.id ? 'cur' : ''} ${sel.kind === 'word' && sel.id === w.id ? 'cur' : ''}" data-w="${w.id}">
      <span class="t" data-go="${w.start}">${fmt(w.start)}</span><input type="text" value="${esc(sw.text)}" data-wtext="${w.id}">
      <button data-n="${w.id}:t0:-1" title="start earlier">−</button><button data-n="${w.id}:t0:1" title="start later">+</button>
      <button data-ph="${w.id}:t0" title="start at playhead">⇤</button><button data-ph="${w.id}:t1" title="end at playhead">⇥</button>
      <input type="checkbox" title="show" data-wshow="${w.id}" ${sw.hidden ? '' : 'checked'}></div>`;
  }
  return h + '</div>' + (ws.length ? '' : '<p class="mut">No caption words on this timeline.</p>');
}
function panelText() {
  let h = '<h3>Hook title</h3>' + chk('Show hook title', 'hook.enabled', 'data-re') + txt('Text', 'hook.text') +
    sel_('Style', 'hook.style', D.hook_styles) + rng('Size', 'hook.scale', 0.6, 2.2, 0.05, 'x') +
    sel_('Position', 'hook.position', [['auto', 'Auto (off faces)'], ['top', 'Top'], ['high', 'High'], ['upper-third', 'Upper third'], ['middle', 'Middle'], ['low', 'Low']]) +
    num('Show for (s, 0 = all)', 'hook.seconds', 0, 600, 0.5) +
    '<h3>Text overlays</h3><div class="chips"><button data-addtext="title">＋ Title</button><button data-addtext="subtitle">＋ Subtitle</button><button data-addtext="label">＋ Label</button><button data-addtext="callout">＋ Callout</button></div><div class="list">' +
    P.texts.map(t => `<div class="it ${sel.kind === 'text' && sel.id === t.id ? 'sel' : ''}" data-selt="${t.id}"><b style="font-family:'${esc(t.font)}'">${esc(t.text).slice(0, 30)}</b><span class="grow"></span><span class="mut small">${fmt(t.start)}–${fmt(t.end)}</span></div>`).join('') + '</div>';
  const t = sel.kind === 'text' && P.texts.find(x => x.id === sel.id);
  if (t) h += '<h3>Selected text</h3><textarea data-k="it.text" rows="2" style="width:100%"></textarea>' +
    num('Start (s)', 'it.start', 0, 3600, 0.05, 'data-tl') + num('End (s)', 'it.end', 0, 3600, 0.05, 'data-tl') +
    `<div class="chips" style="margin:2px 0 6px 116px"><button id="tFromPh">Start at playhead</button><button id="tToPh">End at playhead</button></div>` +
    '<div class="mut small" style="margin-top:6px">Font</div>' + fontButtons(t.font, 'it.font') +
    rng('Size', 'it.size', 16, 400, 1) + col('Colour', 'it.color') + col('Outline', 'it.outline_color') + rng('Outline width', 'it.outline', 0, 20, 0.5) +
    col('Box colour', 'it.bg_color') + rng('Box', 'it.bg_opacity', 0, 1, 0.05, '%') + rng('Shadow', 'it.shadow', 0, 10, 1) + rng('Rotate', 'it.rotate', -45, 45, 1) +
    chk('ALL CAPS', 'it.uppercase') + sel_('Animation', 'it.anim', D.anims) + rng('Left / right', 'it.x', 0, 1, 0.005, '%') + rng('Up / down', 'it.y', 0, 1, 0.005, '%') +
    '<p class="mut small">Tip: drag the text on the video to move it.</p>';
  return h;
}
function panelMedia() {
  const imgs = D.assets.filter(a => a.kind === 'image'), auds = D.assets.filter(a => a.kind === 'audio');
  let h = `<h3>Pictures and stickers</h3><div class="drop" id="dropImg">Drop a PNG / JPG / WEBP here or click to upload</div><input type="file" id="fileImg" accept=".png,.jpg,.jpeg,.webp" class="hidden">
  <div class="assets" style="margin-top:6px">${imgs.map(a => `<div class="a" data-addimg="${esc(a.name)}" title="Add at the playhead"><img src="${a.url}"><span>${esc(a.name)}</span></div>`).join('')}</div>`;
  const im = sel.kind === 'img' && P.images.find(x => x.id === sel.id);
  if (im) h += `<h3>Selected picture · ${esc(im.asset)}</h3>` + num('Start (s)', 'it.start', 0, 3600, 0.05, 'data-tl') + num('End (s)', 'it.end', 0, 3600, 0.05, 'data-tl') +
    rng('Width', 'it.w', 0.02, 1.5, 0.01, '%') + rng('Left / right', 'it.x', 0, 1, 0.005, '%') + rng('Up / down', 'it.y', 0, 1, 0.005, '%') +
    rng('Opacity', 'it.opacity', 0, 1, 0.05, '%') + chk('Fade in / out', 'it.fade') + '<p class="mut small">Tip: drag the picture on the video to move it.</p>';
  h += `<h3>Background music</h3><div class="drop" id="dropAud">Drop an MP3 / M4A / WAV / OGG here or click to upload</div><input type="file" id="fileAud" accept=".mp3,.m4a,.wav,.ogg,.aac,.opus" class="hidden">` +
    `<div class="f"><label>Track</label><select data-k="audio.music.asset" data-re><option value="">None</option>${auds.map(a => `<option>${esc(a.name)}</option>`).join('')}</select><span></span></div>`;
  if (P.audio.music.asset) h += rng('Volume', 'audio.music.volume', 0, 2, 0.01, '%', 'data-tl') + chk('Duck under speech', 'audio.music.duck', 'data-tl') +
    num('Start music at (s)', 'audio.music.offset', 0, 3600, 0.5) + rng('Fade in', 'audio.music.fade_in', 0, 10, 0.1, 's') + rng('Fade out', 'audio.music.fade_out', 0, 10, 0.1, 's');
  return h + '<p class="mut small">Use music and pictures you have the rights to; campaign rules may forbid added music.</p>';
}
function panelLook() {
  return '<h3>Filter</h3><div class="chips">' + D.looks.map(l => `<button data-look="${l}" class="${P.look.preset === l ? 'on' : ''}">${l}</button>`).join('') + '</div>' +
    '<h3>Adjust</h3>' + rng('Brightness', 'look.brightness', -0.5, 0.5, 0.01) + rng('Contrast', 'look.contrast', 0.5, 2, 0.01, 'x') + rng('Saturation', 'look.saturation', 0, 3, 0.01, 'x') +
    rng('Vignette', 'look.vignette', 0, 1, 0.01, '%') + rng('Sharpen', 'look.sharpen', 0, 2, 0.05) +
    '<h3>Motion</h3>' + chk('Zoom punch-ins on key words', 'punch_ins') + '<p class="mut small">Punch-ins show in Render preview and Export.</p>' +
    '<h3>Video fades</h3>' + rng('Fade in from black', 'video.fade_in', 0, 5, 0.1, 's') + rng('Fade out to black', 'video.fade_out', 0, 5, 0.1, 's') +
    `<div class="chips"><button id="lookReset">Reset look</button></div>`;
}
function panelAudio() {
  return '<h3>Clip sound</h3>' + rng('Master volume', 'audio.master', 0, 3, 0.05, '%') + chk('Even loudness (-14 LUFS)', 'audio.loudnorm') +
    rng('Fade in', 'audio.fade_in', 0, 10, 0.1, 's') + rng('Fade out', 'audio.fade_out', 0, 10, 0.1, 's') +
    '<p class="mut small">Each piece has its own volume and mute in the Clip tab. Music is in the Media tab.</p>';
}
function panelExport() {
  const ex = P.extras || {};
  let h = '<h3>Export</h3>' + sel_('Quality', 'export.quality', [['high', 'High (CRF 20)'], ['medium', 'Smaller file (CRF 23)']]) +
    (D.project.extras && D.project.extras.card ? chk('Series card at the start', 'extras.card') : '') +
    (ex.take ? '<p class="mut small">Your recorded voice take is mixed in on export.</p>' : '') +
    `<p class="mut small">Length ${fmt(total)} · ${P.segments.length} piece(s) · ${W}×${H}. Export saves a new version of ${esc(P.clip)}; earlier versions stay.</p>
    <div class="chips"><button id="xPrev">Render preview</button><button id="xExp" class="primary">Export</button></div>
    <h3>Versions</h3><div class="chips">${(D.versions || []).map(v => `<a class="mut" href="/runs/${encodeURIComponent(RUN)}/clips/${encodeURIComponent(v.file)}" target="_blank">v${v.v}${v.current ? ' (current)' : ''}</a>`).join(' · ') || '<span class="mut">only the original</span>'}</div>
    <h3>Start over</h3><div class="chips"><button id="xReset">Reset to the current version</button><button id="xOrig">Reset to the original render</button></div><p class="mut small">Both can be undone.</p>
    <h3>Keys</h3><p class="mut small">Space play · S split · Delete remove · D duplicate · T text · ←/→ frame (Shift: 1 s) · Ctrl+Z undo · Ctrl+Shift+Z redo</p>`;
  return h;
}
function wirePanel() {
  const pn = $('#panel');
  $$('[data-speed]', pn).forEach(b => b.onclick = () => change(() => { selectedSeg().speed = +b.dataset.speed; }));
  $$('[data-font]', pn).forEach(b => b.onclick = () => change(() => { setv(b.dataset.fkey, b.dataset.font); if (b.dataset.fkey.startsWith('captions')) P.captions.preset = 'custom'; capCache.key = ''; }));
  $$('[data-preset]', pn).forEach(b => b.onclick = () => change(() => { const keep = {alignment: P.captions.style.alignment, margin_v: P.captions.style.margin_v}; P.captions.style = Object.assign({}, D.presets[b.dataset.preset], keep); P.captions.preset = b.dataset.preset; capCache.key = ''; }));
  $$('[data-mc]', pn).forEach(b => b.onclick = () => change(() => { P.captions.style.max_chars = +b.dataset.mc; capCache.key = ''; }));
  $$('[data-look]', pn).forEach(b => b.onclick = () => change(() => { P.look.preset = b.dataset.look; }));
  $$('[data-addtext]', pn).forEach(b => b.onclick = () => addText(b.dataset.addtext));
  $$('[data-selt]', pn).forEach(b => b.onclick = () => { select('text', b.dataset.selt); const t = P.texts.find(x => x.id === b.dataset.selt); if (t && !(T >= t.start && T < t.end)) seek(t.start + 0.01); });
  $$('[data-addimg]', pn).forEach(b => b.onclick = () => addImage(b.dataset.addimg));
  $$('[data-go]', pn).forEach(b => b.onclick = () => { if (playing) pause(); seek(+b.dataset.go + 0.01); renderPanel(); });
  $$('[data-wtext]', pn).forEach(i => { i.addEventListener('input', () => { const w = P.captions.words.find(x => x.id === i.dataset.wtext); w.text = i.value; capCache.key = ''; draw(); }); i.addEventListener('change', () => { commit(); drawTimeline(); }); i.addEventListener('focus', () => { sel = {kind: 'word', id: i.dataset.wtext}; }); });
  $$('[data-wshow]', pn).forEach(i => i.onchange = () => change(() => { P.captions.words.find(x => x.id === i.dataset.wshow).hidden = !i.checked; capCache.key = ''; }));
  $$('[data-n]', pn).forEach(b => b.onclick = () => { const [id, k, d] = b.dataset.n.split(':'); change(() => { const w = P.captions.words.find(x => x.id === id); nudgeWord(w, k, +d * 0.05); capCache.key = ''; }); });
  $$('[data-ph]', pn).forEach(b => b.onclick = () => { const [id, k] = b.dataset.ph.split(':'); change(() => { const w = P.captions.words.find(x => x.id === id); const r = rows[rowAt(T)]; if (r.seg.src !== w.src) return toast('The playhead is on another clip.'); const st = srcTime(r, T); if (k === 't0' && st < w.t1 - 0.02) w.t0 = +st.toFixed(3); if (k === 't1' && st > w.t0 + 0.02) w.t1 = +st.toFixed(3); capCache.key = ''; }); });
  $$('[data-shift]', pn).forEach(b => b.onclick = () => change(() => { const d = +b.dataset.shift; for (const w of P.captions.words) { w.t0 = +(w.t0 + d).toFixed(3); w.t1 = +(w.t1 + d).toFixed(3); } capCache.key = ''; }));
  const rp = $('#doRepl', pn); if (rp) rp.onclick = () => { const f = $('#findTxt').value, r = $('#replTxt').value; if (!f) return; let n = 0; change(() => { for (const w of P.captions.words) if (w.text.toLowerCase().includes(f.toLowerCase())) { w.text = w.text.replace(new RegExp(f.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'ig'), r); n++; } capCache.key = ''; }); toast(`Replaced in ${n} word(s).`); };
  const on = (id, f) => { const e = $('#' + id, pn); if (e) e.onclick = f; };
  on('pSplit', splitAtPlayhead); on('pDup', duplicateSel); on('pDel', deleteSel);
  on('pReset', () => change(() => { selectedSeg().frame = {mode: 'auto', cx: 0.5, cy: 0.5, zoom: 1, flip: false}; }));
  on('trAll', () => { const s = selectedSeg(); change(() => P.segments.forEach((x, i) => { if (i < P.segments.length - 1) x.transition = {type: s.transition.type, dur: s.transition.dur}; })); });
  on('tFromPh', () => change(() => { const t = P.texts.find(x => x.id === sel.id); t.start = +Math.min(T, t.end - 0.1).toFixed(2); }));
  on('tToPh', () => change(() => { const t = P.texts.find(x => x.id === sel.id); t.end = +Math.max(T, t.start + 0.1).toFixed(2); }));
  on('lookReset', () => change(() => { P.look = {preset: 'none', brightness: 0, contrast: 1, saturation: 1, vignette: 0, sharpen: 0}; }));
  on('xPrev', () => startRender('preview')); on('xExp', () => startRender('export'));
  on('xReset', () => resetProject(false)); on('xOrig', () => resetProject(true));
  wireDrop('dropImg', 'fileImg'); wireDrop('dropAud', 'fileAud');
  const sm = $('[data-k="audio.music.asset"]', pn); if (sm) sm.addEventListener('change', () => { if (!sm.value) P.audio.music.asset = null; commit(); syncAudio(true); drawTimeline(); renderPanel(); });
  const hs = $$('[data-k^="hook."]', pn); hs.forEach(x => x.addEventListener('change', refreshHook));
}
function nudgeWord(w, k, d) {
  if (k === 't0') w.t0 = +clamp(w.t0 + d, 0, w.t1 - 0.02).toFixed(3); else w.t1 = +Math.max(w.t0 + 0.02, w.t1 + d).toFixed(3);
}
function wireDrop(dropId, fileId) {
  const dz = $('#' + dropId), fi = $('#' + fileId); if (!dz) return;
  dz.onclick = () => fi.click(); fi.onchange = () => { if (fi.files[0]) upload(fi.files[0]); };
  dz.addEventListener('dragover', e => { e.preventDefault(); dz.classList.add('over'); });
  dz.addEventListener('dragleave', () => dz.classList.remove('over'));
  dz.addEventListener('drop', e => { e.preventDefault(); dz.classList.remove('over'); if (e.dataTransfer.files[0]) upload(e.dataTransfer.files[0]); });
}
async function upload(file) {
  if (file.size > 25e6) return toast('That file is larger than 25 MB.');
  toast('Uploading ' + file.name + '…');
  const data = await new Promise((ok, bad) => { const r = new FileReader(); r.onload = () => ok(String(r.result).split(',')[1]); r.onerror = bad; r.readAsDataURL(file); });
  try {
    const j = await api('/api/editor/upload', {name: file.name, data});
    D.assets.push(j.asset); toast('Uploaded ' + j.asset.name + '.');
    if (j.asset.kind === 'image') addImage(j.asset.name); else change(() => { P.audio.music.asset = j.asset.name; });
    syncAudio(true); renderPanel();
  } catch (e) { toast('Upload failed: ' + e.message); }
}
async function resetProject(original) {
  commit();
  try {
    const j = await api('/api/editor/reset', {original});
    hist.push(committed); fut.length = 0; D = Object.assign(D, j); P = j.project; committed = snapshot();
    buildVideos(); afterLoad(true); updateUndo(); refreshHook(); toast(original ? 'Back to the original render.' : 'Back to the current version.');
  } catch (e) { toast('Could not reset: ' + e.message); }
}

// ------------------------------------------------------------------ rendering jobs
async function startRender(mode) {
  commit(); clearTimeout(saveTimer);
  try {
    await api('/api/editor/render', {project: P, mode});
    $('#job').classList.remove('hidden'); $('#jobText').textContent = mode === 'export' ? 'Exporting…' : 'Rendering preview…';
    $('#btnPreview').disabled = $('#btnExport').disabled = true; $('#saveState').textContent = 'Saved';
    pollJob();
  } catch (e) { toast('Could not start: ' + e.message); }
}
async function pollJob() {
  clearTimeout(jobTimer);
  let j;
  try { j = (await getJSON(`/api/editor/job?run=${encodeURIComponent(RUN)}&clip=${encodeURIComponent(P.clip)}`)).job; }
  catch (e) { jobTimer = setTimeout(pollJob, 1500); return; }
  $('#jobBar i').style.width = Math.round((j.progress || 0) * 100) + '%';
  if (j.state === 'running') { $('#jobText').textContent = `${j.mode === 'export' ? 'Exporting' : 'Rendering preview'} ${Math.round((j.progress || 0) * 100)}%`; jobTimer = setTimeout(pollJob, 700); return; }
  $('#job').classList.add('hidden'); $('#btnPreview').disabled = $('#btnExport').disabled = false;
  if (j.state === 'done') {
    if (j.versions) D.versions = j.versions;
    showModal(j.mode === 'export' ? 'Exported' : 'Exact preview', j.url, (j.reply || '') + (j.seconds ? ` Took ${j.seconds}s.` : '') +
      (j.mode === 'export' ? ' It is now the current version on the review page.' : ''));
    if (tab === 'export') renderPanel();
  } else if (j.state === 'error') toast('Render failed: ' + (j.error || '').slice(-300));
  else if (j.state === 'cancelled') toast('Render cancelled.');
}
function showModal(title, url, text) {
  if (playing) pause();
  $('#mTitle').textContent = title; $('#mText').textContent = text; $('#mVideo').src = url; $('#modal').classList.remove('hidden'); $('#mVideo').play().catch(() => {});
}
$('#mClose').onclick = () => { $('#mVideo').pause(); $('#modal').classList.add('hidden'); };
$('#jobCancel').onclick = () => api('/api/editor/cancel', {}).catch(() => {});
$('#btnPreview').onclick = () => startRender('preview');
$('#btnExport').onclick = () => startRender('export');

// ------------------------------------------------------------------ top bar, transport, keys
$('#undo').onclick = undo; $('#redo').onclick = redo;
$('#tPlay').onclick = () => playing ? pause() : play();
$('#tStart').onclick = () => { pause(); seek(0); };
$('#tBack').onclick = () => { pause(); seek(T - 1 / FPS); };
$('#tFwd').onclick = () => { pause(); seek(T + 1 / FPS); };
$('#bSplit').onclick = splitAtPlayhead; $('#bDel').onclick = deleteSel; $('#bDup').onclick = duplicateSel;
$('#bLeft').onclick = () => moveSeg(-1); $('#bRight').onclick = () => moveSeg(1);
$('#bAddText').onclick = () => addText('title');
$('#addClip').onchange = e => addClip(e.target.value);
$('#clipPick').onchange = async e => { await save(); location.search = `?run=${encodeURIComponent(RUN)}&clip=${encodeURIComponent(e.target.value)}`; };
$('#stage').addEventListener('pointerdown', () => { if (sel.kind === 'text' || sel.kind === 'img') { sel = {kind: 'seg', id: rows[curRow].seg.id}; drawTimeline(); renderPanel(); } });
document.addEventListener('keydown', e => {
  const tag = (e.target.tagName || '').toLowerCase();
  const typing = tag === 'textarea' || (tag === 'input' && !['range', 'checkbox', 'color'].includes(e.target.type)) || tag === 'select';
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z') { if (typing) return; e.preventDefault(); e.shiftKey ? redo() : undo(); return; }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'y') { if (typing) return; e.preventDefault(); redo(); return; }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') { e.preventDefault(); commit(); save(); return; }
  if (typing) return;
  if (e.key === ' ') { e.preventDefault(); playing ? pause() : play(); }
  else if (e.key === 'ArrowLeft') { e.preventDefault(); pause(); seek(T - (e.shiftKey ? 1 : 1 / FPS)); }
  else if (e.key === 'ArrowRight') { e.preventDefault(); pause(); seek(T + (e.shiftKey ? 1 : 1 / FPS)); }
  else if (e.key === 'Home') { pause(); seek(0); }
  else if (e.key === 'End') { pause(); seek(total - 0.01); }
  else if (e.key === 's' || e.key === 'S') splitAtPlayhead();
  else if (e.key === 'Delete' || e.key === 'Backspace') { e.preventDefault(); deleteSel(); }
  else if (e.key === 'd' || e.key === 'D') duplicateSel();
  else if (e.key === 't' || e.key === 'T') addText('title');
});
window.addEventListener('beforeunload', () => { if (snapshot() !== committed) commit(); if ($('#saveState').textContent !== 'Saved' && P) navigator.sendBeacon && fetch('/api/editor/save', {method: 'POST', keepalive: true, headers: {'Content-Type': 'application/json'}, body: JSON.stringify({run: RUN, clip: CLIP, project: P})}); });

load();
