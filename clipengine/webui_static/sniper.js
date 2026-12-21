'use strict';
const $ = (id) => document.getElementById(id);
let S = null, sel = localStorage.getItem('sniperSel') || null, settingsFor = null;

async function api(path, body) {
  const opt = body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json', 'X-ClipEngine-Sniper': '1'},
                                         body: JSON.stringify(body)};
  const r = await fetch(path, opt);
  let d = {};
  try { d = await r.json(); } catch (e) { d = {ok: false, error: `HTTP ${r.status}`}; }
  if (!r.ok || d.ok === false) throw new Error(d.error || `HTTP ${r.status}`);
  return d;
}
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
function ago(t) {
  if (!t) return '';
  const s = Math.round((S.now - t));
  if (s < -5) return 'in ' + dur(-s);
  if (s < 60) return 'just now';
  return dur(s) + ' ago';
}
function dur(s) {
  s = Math.abs(s);
  if (s < 60) return `${Math.round(s)} s`;
  if (s < 3600) return `${Math.round(s / 60)} min`;
  if (s < 86400) return `${(s / 3600).toFixed(s < 36000 ? 1 : 0)} h`;
  return `${Math.round(s / 86400)} d`;
}
const RUN_LABEL = {queued: 'queued', needs_ok: 'needs your OK', waiting_rules: 'held: rules changed', running: 'clipping',
  done: 'clips ready', failed: 'failed', skipped: 'skipped', canceled: 'canceled', dry_run: 'demo: would clip'};
const SRC_LABEL = {new: 'first check soon', ok: 'watching', error: 'retrying', paused: 'stopped'};

function render() {
  const camps = S.campaigns;
  if (!camps.find((c) => c.id === sel)) sel = camps.length ? camps[0].id : null;
  const nsrc = camps.reduce((a, c) => a + c.sources.filter((s) => s.status !== 'paused').length, 0);
  $('pulse').className = 'pulse' + (nsrc ? ' live' : '');
  const next = Math.min(...camps.flatMap((c) => c.paused ? [] : c.sources.filter((s) => s.status !== 'paused').map((s) => s.next_check || S.now)));
  $('status').textContent = nsrc ? `watching ${nsrc} source${nsrc > 1 ? 's' : ''} · next check ${isFinite(next) ? ago(next) : 'soon'}`
    + (S.summary.running ? ' · clipping now' : '') + ` · YouTube API used today ${S.summary.quota_today}/${S.summary.quota_cap}`
    : 'not watching anything yet';
  $('campaigns').innerHTML = camps.map((c) => {
    const runs = c.runs.filter((r) => ['queued', 'running', 'needs_ok', 'waiting_rules'].includes(r.status)).length;
    const attn = c.runs.filter((r) => ['needs_ok', 'waiting_rules'].includes(r.status)).length + (c.rules_pending ? 1 : 0);
    return `<div class="card camp ${c.id === sel ? 'on' : ''}" data-id="${c.id}"><div class="top"><span class="name">${esc(c.name)}</span>
      ${c.demo ? '<span class="chip dry">demo</span>' : ''}${c.paused ? '<span class="chip">paused</span>' : ''}
      ${attn ? `<span class="chip bad">${attn} for you</span>` : ''}</div>
      <div class="sub">${c.sources.length} source${c.sources.length === 1 ? '' : 's'} · ${c.mode === 'auto' ? 'clips right away' : 'asks first'}
      ${runs ? ` · ${runs} in line` : ''}${c.brief ? ` · ${esc(c.brief)}` : ''}</div></div>`;
  }).join('') || '<p class="hint">No campaigns yet.</p>';
  document.querySelectorAll('.camp').forEach((el) => el.onclick = () => { sel = el.dataset.id; localStorage.setItem('sniperSel', sel); render(); });
  $('demoBtn').classList.toggle('hidden', camps.some((c) => c.demo));
  $('keyState').textContent = S.key_set ? (S.key_from_env ? 'Key set from CLIPENGINE_GOOGLE_API_KEY.' : 'Key saved.') : 'No key yet.';
  fillSelect($('nBrief'), ['', ...S.briefs], (b) => b || '(no brief)');
  const c = camps.find((x) => x.id === sel);
  $('empty').classList.toggle('hidden', !!c);
  $('detail').classList.toggle('hidden', !c);
  renderEvents(c);
  if (!c) { $('runs').innerHTML = '<p class="hint">Nothing yet.</p>'; return; }
  $('cName').textContent = c.name;
  $('cChips').innerHTML = c.paused ? '<span class="chip">paused</span>' : '';
  $('demoBar').classList.toggle('hidden', !c.demo);
  renderRules(c);
  renderSources(c);
  renderRuns(c);
  if (settingsFor !== c.id) fillSettings(c);
}

function fillSelect(el, vals, label) {
  const cur = el.value;
  const html = vals.map((v) => `<option value="${esc(v)}">${esc(label ? label(v) : v)}</option>`).join('');
  if (el.dataset.h !== html) { el.innerHTML = html; el.dataset.h = html; el.value = cur; }
}

function renderRules(c) {
  const pend = c.rule_changes.filter((r) => !r.acked);
  const b = $('rulesBanner');
  b.classList.toggle('hidden', !pend.length);
  if (!pend.length) return;
  const held = c.runs.filter((r) => r.status === 'waiting_rules').length;
  b.innerHTML = `<b>The campaign's rules changed</b> (${esc(pend[0].label)}, ${ago(pend[0].at)}).
    ${c.hold_on_rules ? `${held} new run${held === 1 ? ' is' : 's are'} held until you've looked.` : ''}
    Check whether your brief still matches.
    ${pend.map((r) => `<pre class="mono diff">${r.diff.split('\n').map((l) => `<span class="${l.startsWith('+') ? 'add' : l.startsWith('-') ? 'del' : ''}">${esc(l)}</span>`).join('\n')}</pre>`).join('')}
    <div class="row gap"><button id="ackBtn" type="button" class="primary">I've looked${held ? ' — start the held runs' : ''}</button></div>`;
  $('ackBtn').onclick = () => act(() => api('/api/sniper/rules/ack', {campaign: c.id}));
}

function renderSources(c) {
  $('srcRows').innerHTML = c.sources.map((s) => `<tr>
    <td><b>${esc(s.label)}</b>${s.feed ? ' (feed)' : ''} ${esc(s.title)}<div class="u">${esc(s.url)}</div>
      ${s.last_error ? `<div class="err">${esc(s.last_error)}</div>` : ''}</td>
    <td class="nw"><span class="st ${s.status}">${SRC_LABEL[s.status] || s.status}</span><div class="hint">${s.items_seen} video${s.items_seen === 1 ? '' : 's'} seen</div></td>
    <td class="hint nw">every ${Math.round(s.interval_s / 60)} min<br>${s.last_check ? 'last ' + ago(s.last_check) : 'not yet'}${s.status !== 'paused' && s.next_check ? '<br>next ' + ago(s.next_check) : ''}</td>
    <td class="nw"><button type="button" data-chk="${s.id}">Check now</button> <button type="button" class="danger" data-rm="${s.id}" title="Stop watching">✕</button></td></tr>`).join('')
    || '<tr><td colspan="4" class="hint">No sources yet.</td></tr>';
  document.querySelectorAll('[data-chk]').forEach((b) => b.onclick = () => act(() => api('/api/sniper/source/check', {id: b.dataset.chk})));
  document.querySelectorAll('[data-rm]').forEach((b) => b.onclick = () => act(() => api('/api/sniper/source/remove', {id: b.dataset.rm})));
  $('sugg').innerHTML = c.suggestions.map((g, i) => `<div class="sugg">${esc(g.label)}: <span class="mono">${esc(g.url)}</span>
    <div class="row gap"><button type="button" data-sadd="${i}">Watch this too</button><button type="button" data-sdis="${i}">Not needed</button></div></div>`).join('');
  document.querySelectorAll('[data-sadd]').forEach((b) => b.onclick = () => act(() => api('/api/sniper/source/add', {campaign: c.id, url: c.suggestions[+b.dataset.sadd].url})));
  document.querySelectorAll('[data-sdis]').forEach((b) => b.onclick = () => act(() => api('/api/sniper/suggestion/dismiss', {campaign: c.id, url: c.suggestions[+b.dataset.sdis].url})));
}

function renderRuns(c) {
  $('runs').innerHTML = c.runs.map((r) => {
    const btn = [];
    if (['needs_ok', 'waiting_rules'].includes(r.status)) btn.push(['approve', r.status === 'waiting_rules' ? 'Start anyway' : 'Clip it', 'primary']);
    if (['queued', 'needs_ok', 'waiting_rules'].includes(r.status)) btn.push(['skip', 'Skip', '']);
    if (r.status === 'running') btn.push(['cancel', 'Stop', 'danger']);
    if (['failed', 'canceled', 'skipped', 'dry_run', 'done'].includes(r.status)) btn.push(['retry', r.status === 'done' ? 'Clip again' : 'Retry', '']);
    const found = r.found_after_s != null ? `found ${dur(r.found_after_s)} after it went up` : `found ${ago(r.created)}`;
    const took = r.status === 'done' && r.finished ? ` · clips ready ${dur(r.finished - r.created)} after that` : '';
    return `<div class="run"><div class="row"><span class="t grow">${esc(r.title || r.url)}</span><span class="st ${r.status}">${RUN_LABEL[r.status] || r.status}</span></div>
      <div class="meta">${found}${took}${r.reason ? ' · ' + esc(r.reason) : ''}</div>
      <div class="btns">${r.review ? `<a href="${esc(r.review)}" target="_blank">Open the clips</a>` : ''}
      ${btn.map(([a, l, k]) => `<button type="button" class="${k}" data-act="${a}" data-run="${r.id}">${l}</button>`).join('')}</div>
      ${r.cmd || r.log_tail ? `<details><summary class="hint">Details</summary>${r.cmd ? `<div class="mono">${esc(r.cmd)}</div>` : ''}${r.log_tail ? `<pre class="mono">${esc(r.log_tail)}</pre>` : ''}</details>` : ''}</div>`;
  }).join('') || '<p class="hint">No new videos yet. The first check of each source only notes what is already there.</p>';
  document.querySelectorAll('[data-act]').forEach((b) => b.onclick = () => act(() => api('/api/sniper/run/act', {id: b.dataset.run, action: b.dataset.act})));
}

function renderEvents(c) {
  const ev = S.events.filter((e) => !c || !e.campaign_id || e.campaign_id === c.id).slice(0, 40);
  $('events').innerHTML = ev.map((e) => `<li class="k-${e.kind}"><span class="when">${ago(e.at)}</span>${esc(e.text)}</li>`).join('')
    || '<li class="hint">Nothing yet.</li>';
}

function fillSettings(c) {
  settingsFor = c.id;
  fillSelect($('sBrief'), ['', ...S.briefs], (b) => b || '(no brief)');
  fillSelect($('sCaption'), S.captions);
  $('sBrief').value = c.brief || '';
  $('sMode').value = c.mode; $('sN').value = c.n || ''; $('sCaption').value = c.caption || 'hormozi';
  $('sAge').value = c.max_age_h ?? ''; $('sBack').value = c.backfill ?? 0;
  $('sInc').value = c.include || ''; $('sExc').value = c.exclude || '';
  $('sMin').value = c.min_minutes ?? ''; $('sMax').value = c.max_minutes ?? '';
  $('sHold').checked = !!c.hold_on_rules;
  $('sFlags').innerHTML = S.flags.map((f) => `<label class="block"><input type="checkbox" value="${f}" ${c.flags.includes(f) ? 'checked' : ''}> ${f}</label>`).join('');
  $('pauseBtn').textContent = c.paused ? 'Resume watching' : 'Pause watching';
}

async function act(fn, errEl) {
  try { await fn(); if (errEl) errEl.textContent = ''; } catch (e) { (errEl || $('srcErr')).textContent = e.message; }
  await load();
}

async function load() {
  try { S = await api('/api/sniper/state'); render(); } catch (e) { $('status').textContent = 'ClipEngine app not reachable: ' + e.message; }
}

$('newBtn').onclick = () => $('newForm').classList.remove('hidden');
$('cancelNew').onclick = () => $('newForm').classList.add('hidden');
$('createBtn').onclick = () => act(async () => {
  const d = await api('/api/sniper/campaign/add', {name: $('nName').value, brief: $('nBrief').value,
    sources: $('nSources').value.split('\n'), mode: document.querySelector('input[name=nMode]:checked').value, n: +$('nN').value || null});
  sel = d.campaign; localStorage.setItem('sniperSel', sel);
  $('newForm').classList.add('hidden'); $('nName').value = ''; $('nSources').value = '';
}, $('newErr'));
$('demoBtn').onclick = () => act(async () => { const d = await api('/api/sniper/demo/add', {}); sel = d.campaign; });
$('dropBtn').onclick = () => act(async () => { const d = await api('/api/sniper/demo/drop', {}); $('dropMsg').textContent = 'Dropped ' + d.dropped.join('; '); });
$('checkAll').onclick = () => act(() => api('/api/sniper/check-all', {}));
$('srcAdd').onclick = () => act(async () => { await api('/api/sniper/source/add', {campaign: sel, url: $('srcIn').value}); $('srcIn').value = ''; }, $('srcErr'));
$('onceBtn').onclick = () => act(async () => { await api('/api/sniper/clip-once', {campaign: sel, url: $('onceIn').value}); $('onceIn').value = ''; }, $('onceErr'));
$('keySave').onclick = () => act(async () => { await api('/api/sniper/key', {key: $('keyIn').value}); $('keyIn').value = ''; }, $('keyErr'));
$('keyClear').onclick = () => act(() => api('/api/sniper/key', {key: ''}), $('keyErr'));
$('saveSettings').onclick = () => act(async () => {
  await api('/api/sniper/campaign/update', {id: sel, brief: $('sBrief').value, mode: $('sMode').value, n: $('sN').value,
    caption: $('sCaption').value, max_age_h: $('sAge').value, backfill: $('sBack').value, include: $('sInc').value,
    exclude: $('sExc').value, min_minutes: $('sMin').value, max_minutes: $('sMax').value, hold_on_rules: $('sHold').checked,
    flags: [...document.querySelectorAll('#sFlags input:checked')].map((x) => x.value)});
  settingsFor = null;
}, $('setErr'));
$('pauseBtn').onclick = () => act(async () => {
  const c = S.campaigns.find((x) => x.id === sel); await api('/api/sniper/campaign/update', {id: sel, paused: !c.paused}); settingsFor = null;
}, $('setErr'));
$('removeBtn').onclick = () => {
  const c = S.campaigns.find((x) => x.id === sel);
  if (c && confirm(`Stop watching “${c.name}” and forget its history? Clips already made stay where they are.`)) {
    act(() => api('/api/sniper/campaign/remove', {id: sel}), $('setErr'));
  }
};
load();
setInterval(load, 4000);
