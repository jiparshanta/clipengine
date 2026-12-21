'use strict';
// Posting hub page. Talks only to the local ClipEngine server; the server talks to the platforms.
const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
let S = null, RUNS = [], TT = {};

async function api(path, body) {
  const opt = body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json', 'X-ClipEngine-Hub': '1'},
    body: JSON.stringify(body)};
  const r = await fetch(path, opt);
  let j = {};
  try { j = await r.json(); } catch (e) { j = {ok: false, error: `HTTP ${r.status}`}; }
  return j;
}

const PNAME = {instagram: 'Instagram', facebook: 'Facebook Page', tiktok: 'TikTok', youtube: 'YouTube'};
const fmtTime = t => new Date(t * 1000).toLocaleString([], {weekday: 'short', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'});

async function load(force) {
  S = await api('/api/hub/state');
  if (!S.ok) return;
  $('#dryAll').checked = S.dry_run;
  const w = S.encryption && S.encryption.warning;
  $('#enc').textContent = w || '';
  $('#enc').classList.toggle('hidden', !w);
  // don't wipe a form the user is typing in when the page refreshes itself
  const busy = sel => { const el = $(sel); return el.contains(document.activeElement) || el.querySelector('details[open]'); };
  if (force || !busy('#apps')) renderApps();
  if (force || !busy('#accounts')) renderAccounts();
  renderTargets(); renderQueue();
}

// ---------------------------------------------------------------- platforms (developer apps)
const APP_HELP = {
  meta: 'One Meta app covers Instagram and Facebook Pages. Instagram must be a professional (Business or Creator) account linked to a Facebook Page.',
  tiktok: 'Needs the Content Posting API product. Until TikTok audits your app, direct posts can only be private; draft mode sends videos to your TikTok inbox to post from the app.',
  google: 'Create an OAuth client of type "Desktop app" in a Google Cloud project with the YouTube Data API v3 turned on.'
};
function renderApps() {
  const box = $('#apps');
  box.innerHTML = Object.entries(S.apps).map(([k, a]) => `
    <div class="card" data-app="${k}">
      <div class="top"><span class="name">${esc(a.label)}</span>
        ${a.configured ? `<button class="primary" data-act="connect">Connect account</button>` : '<span class="chip">not set up</span>'}</div>
      <p class="hint">${esc(APP_HELP[k])}</p>
      <details ${a.configured ? '' : 'open'}><summary class="hint">${a.configured ? 'App credentials (saved)' : 'Add your app credentials'}</summary>
        <div class="field"><label>${esc(a.id_label)}</label><input type="text" data-f="id" value="${esc(a.client_id || '')}" autocomplete="off"></div>
        <div class="field"><label>${esc(a.secret_label)}</label><input type="password" data-f="secret" placeholder="${a.configured ? 'saved; type to replace' : ''}" autocomplete="off"></div>
        <p class="hint">Redirect URI to add in the app's settings: <span class="copy mono" title="click to copy">${esc(a.redirect_uri)}</span></p>
        <div class="row gap"><button data-act="save">Save</button>${a.configured ? '<button class="danger" data-act="forget">Forget</button>' : ''}
          <a href="${esc(a.console)}" target="_blank" rel="noopener">Open developer console</a></div>
      </details>
    </div>`).join('');
}
$('#apps').addEventListener('click', async e => {
  const card = e.target.closest('[data-app]');
  if (!card) return;
  if (e.target.classList.contains('copy')) { navigator.clipboard && navigator.clipboard.writeText(e.target.textContent); return; }
  const app = card.dataset.app, act = e.target.dataset.act;
  if (act === 'save') {
    const r = await api('/api/hub/app', {app, client_id: card.querySelector('[data-f=id]').value,
      client_secret: card.querySelector('[data-f=secret]').value});
    if (!r.ok) return alert(r.error);
    load(true);
  } else if (act === 'forget') {
    if (confirm('Forget this app\'s credentials? Connected accounts stay, but can\'t refresh their sign-in.')) { await api('/api/hub/app', {app, remove: true}); load(true); }
  } else if (act === 'connect') {
    const r = await api('/api/hub/connect?app=' + encodeURIComponent(app));
    if (!r.ok) return alert(r.error);
    window.open(r.url, '_blank', 'noopener');
  }
});
$('#pasteBtn').onclick = async () => {
  const r = await api('/api/hub/callback', {url: $('#pasteUrl').value.trim()});
  if (!r.ok) return alert(r.error);
  $('#pasteUrl').value = '';
  alert('Connected: ' + r.connected.map(x => `${x.name} (${x.platform})`).join(', '));
  load(true);
};
$('#demoBtn').onclick = async () => { await api('/api/hub/demo', {}); load(true); };
$('#dryAll').onchange = async e => { await api('/api/hub/dry_run', {on: e.target.checked}); load(true); };

// ---------------------------------------------------------------- accounts
function renderAccounts() {
  const el = $('#accounts');
  if (!S.accounts.length) { el.innerHTML = '<p class="hint">No accounts yet. Set up a platform below and press Connect, or add demo accounts.</p>'; return; }
  el.innerHTML = S.accounts.map(a => {
    const st = a.settings, lim = a.limits;
    const dry = S.dry_run || st.dry_run;
    const yt = a.platform === 'youtube', tt = a.platform === 'tiktok', ig = a.platform === 'instagram';
    const kids = st.made_for_kids;
    return `<div class="card" data-acc="${esc(a.id)}">
      <div class="top"><span class="pf ${a.platform}">${esc(PNAME[a.platform])}</span><span class="name" title="${esc(a.name)}">${esc(a.name)}</span>
        ${a.demo ? '<span class="chip">demo</span>' : ''}${dry ? '<span class="chip dry">dry run</span>' : ''}
        ${!st.enabled ? '<span class="chip bad">paused</span>' : ''}${a.needs_reconnect ? '<span class="chip bad">reconnect</span>' : ''}
        ${yt && kids === null ? '<span class="chip bad">set made for kids</span>' : ''}</div>
      <div class="hint">brand <b>${esc(a.brand)}</b> · up to ${st.per_day} posts a day, ${st.gap_h} h apart
        <span title="The platform's own limit is ${lim.official} a day; the hub never goes above ${lim.ceiling}.">(limit here ${lim.ceiling}/day)</span></div>
      <details class="settings"><summary class="hint">Settings</summary>
        <div class="grid">
          <label>Brand</label><input type="text" data-k="brand" value="${esc(a.brand)}" title="Accounts with the same brand may share a file; different brands need different cuts.">
          <label>Posts a day</label><input type="number" min="1" max="${lim.ceiling}" data-k="per_day" value="${st.per_day}">
          <label>Hours between</label><input type="number" min="1" step="0.5" data-k="gap_h" value="${st.gap_h}">
          <label>Caption</label><textarea data-k="caption_template">${esc(st.caption_template)}</textarea>
          <label>${yt ? 'Title' : 'Title'}</label><input type="text" data-k="title_template" value="${esc(st.title_template)}">
          <label>Hashtags</label><input type="text" data-k="hashtags" value="${esc(st.hashtags)}" placeholder="#clips #podcast">
          ${yt ? `<label>Visibility</label><select data-k="youtube_privacy">${['public', 'unlisted', 'private'].map(v => `<option ${st.youtube_privacy === v ? 'selected' : ''}>${v}</option>`).join('')}</select>
          <label>Made for kids?</label><select data-k="made_for_kids"><option value="" ${kids === null ? 'selected' : ''} disabled>Choose&hellip;</option>
            <option value="no" ${kids === false ? 'selected' : ''}>No, it's not made for kids</option><option value="yes" ${kids === true ? 'selected' : ''}>Yes, it's made for kids</option></select>
          <label>Altered or synthetic</label><input type="checkbox" data-k="synthetic_media" ${st.synthetic_media ? 'checked' : ''} title="YouTube's disclosure for realistic altered or AI-made content">` : ''}
          ${tt ? `<label>TikTok mode</label><select data-k="tiktok_mode"><option value="draft" ${st.tiktok_mode === 'draft' ? 'selected' : ''}>Draft: send to my TikTok inbox</option>
            <option value="direct" ${st.tiktok_mode === 'direct' ? 'selected' : ''}>Direct post</option></select>` : ''}
          ${ig ? `<label>Also show in feed</label><input type="checkbox" data-k="share_to_feed" ${st.share_to_feed ? 'checked' : ''}>` : ''}
          <label>Dry run</label><input type="checkbox" data-k="dry_run" ${st.dry_run ? 'checked' : ''}>
          <label>Active</label><input type="checkbox" data-k="enabled" ${st.enabled ? 'checked' : ''}>
        </div>
        <p class="hint">Caption fields: {caption} {title} {hashtags} {campaign} {brand} {account}</p>
        <div class="row gap"><button class="primary" data-act="save">Save</button><button class="danger" data-act="remove">Remove</button></div>
      </details></div>`;
  }).join('');
}
$('#accounts').addEventListener('click', async e => {
  const card = e.target.closest('[data-acc]');
  if (!card) return;
  const id = card.dataset.acc, act = e.target.dataset.act;
  if (act === 'remove') {
    if (!confirm('Remove this account and its saved sign-in from ClipEngine? (It stays connected on the platform side until you revoke the app there.)')) return;
    await api('/api/hub/account', {id, remove: true}); return load(true);
  }
  if (act !== 'save') return;
  const settings = {}; let brand;
  card.querySelectorAll('[data-k]').forEach(i => {
    const k = i.dataset.k;
    if (k === 'brand') { brand = i.value; return; }
    if (i.type === 'checkbox') settings[k] = i.checked;
    else if (k === 'made_for_kids') { if (i.value) settings[k] = i.value === 'yes'; }
    else if (i.type === 'number') settings[k] = Number(i.value);
    else settings[k] = i.value;
  });
  const r = await api('/api/hub/account', {id, settings, brand});
  if (!r.ok) return alert(r.error);
  load(true);
});

// ---------------------------------------------------------------- schedule
async function loadRuns() {
  const r = await api('/api/hub/runs');
  RUNS = r.runs || [];
  $('#run').innerHTML = RUNS.length ? RUNS.map(x => `<option value="${esc(x.run)}">${esc(x.title)}${x.campaign ? ' · ' + esc(x.campaign) : ''}</option>`).join('')
    : '<option value="">No runs yet: make clips first</option>';
  fillClips();
}
const curRun = () => RUNS.find(x => x.run === $('#run').value);
const curClip = () => { const r = curRun(); return r && r.clips.find(c => c.clip === $('#clip').value); };
function fillClips() {
  const r = curRun();
  $('#clip').innerHTML = r ? r.clips.map(c => `<option value="${esc(c.clip)}">#${esc(c.rank ?? '')} ${esc(c.title || c.clip)}${c.compliance === 'FAIL' ? ' (fails compliance)' : ''}</option>`).join('') : '';
  $('#planBtn').classList.toggle('hidden', !(r && r.plan));
  fillVersions();
}
function fillVersions() {
  const c = curClip();
  $('#ver').innerHTML = c ? c.versions.map(v => `<option value="${v.v}" ${v.v === c.current ? 'selected' : ''}>v${v.v} · ${esc(v.message || v.file)}${v.v === c.current ? ' (current)' : ''}</option>`).join('') : '';
  showPreview();
}
function showPreview() {
  const c = curClip(), r = curRun();
  const v = c && c.versions.find(x => String(x.v) === $('#ver').value);
  const vid = $('#preview');
  if (v) { vid.src = `/runs/${encodeURIComponent(r.run)}/clips/${encodeURIComponent(v.file)}`; vid.classList.remove('hidden'); }
  else vid.classList.add('hidden');
}
$('#run').onchange = fillClips; $('#clip').onchange = fillVersions; $('#ver').onchange = showPreview;
$('#when').onchange = () => $('#whenAt').classList.toggle('hidden', $('#when').value !== 'at');

function renderTargets() {
  const prev = new Set([...document.querySelectorAll('#targets input:checked')].map(i => i.value));
  const by = {};
  S.accounts.forEach(a => (by[a.brand] = by[a.brand] || []).push(a));
  $('#targets').innerHTML = Object.keys(by).length ? Object.entries(by).map(([b, list]) => `<div class="brand">${esc(b)}</div>` +
    list.map(a => `<label><input type="checkbox" value="${esc(a.id)}" ${prev.has(a.id) ? 'checked' : ''} ${a.settings.enabled ? '' : 'disabled'}>
      <span class="pf ${a.platform}">${esc(PNAME[a.platform])}</span> ${esc(a.name)}
      ${a.platform === 'tiktok' ? `<span class="chip">${a.settings.tiktok_mode === 'direct' ? 'direct post' : 'draft'}</span>` : ''}</label>`).join('')).join('')
    : '<p class="hint">Connect an account first.</p>';
  updateTikTok();
}
$('#targets').addEventListener('change', updateTikTok);

function directTikTok() {
  return [...document.querySelectorAll('#targets input:checked')].map(i => S.accounts.find(a => a.id === i.value))
    .filter(a => a && a.platform === 'tiktok' && a.settings.tiktok_mode === 'direct');
}
async function updateTikTok() {
  const list = directTikTok();
  $('#tiktokBox').classList.toggle('hidden', !list.length);
  if (!list.length) return;
  // TikTok asks apps to show the creator's current settings on the posting screen
  const infos = [];
  for (const a of list) {
    if (!TT[a.id]) { const r = await api('/api/hub/tiktok_info?account=' + encodeURIComponent(a.id)); TT[a.id] = r.ok ? r.info : {error: r.error}; }
    infos.push([a, TT[a.id]]);
  }
  const bad = infos.filter(([, i]) => i.error);
  $('#ttWho').innerHTML = infos.map(([a, i]) => i.error ? `<span class="err">${esc(a.name)}: ${esc(i.error)}</span>`
    : `Posting as <b>${esc(i.creator_nickname || a.name)}</b>`).join('<br>');
  const ok = infos.filter(([, i]) => !i.error).map(([, i]) => i);
  // only privacy options every selected TikTok account allows
  let opts = ok.length ? ok[0].privacy_level_options || [] : [];
  ok.forEach(i => { opts = opts.filter(o => (i.privacy_level_options || []).includes(o)); });
  const label = {PUBLIC_TO_EVERYONE: 'Everyone', MUTUAL_FOLLOW_FRIENDS: 'Friends', FOLLOWER_OF_CREATOR: 'Followers', SELF_ONLY: 'Only me'};
  const cur = $('#ttPrivacy').value;
  $('#ttPrivacy').innerHTML = '<option value="" disabled>Choose&hellip;</option>' + opts.map(o => `<option value="${o}">${label[o] || o}</option>`).join('');
  $('#ttPrivacy').value = opts.includes(cur) ? cur : '';
  const any = k => ok.some(i => i[k]);
  [['#ttComment', 'comment_disabled'], ['#ttDuet', 'duet_disabled'], ['#ttStitch', 'stitch_disabled']].forEach(([sel, k]) => {
    const dis = any(k); $(sel).disabled = dis; if (dis) $(sel).checked = false;
    $(sel).parentElement.title = dis ? 'Turned off in this creator\'s TikTok settings' : '';
  });
  if (bad.length) $('#ttPrivacy').disabled = !ok.length; else $('#ttPrivacy').disabled = false;
  updateCommercial();
}
function updateCommercial() {
  const on = $('#ttCommercial').checked;
  $('#ttCommercialOpts').classList.toggle('hidden', !on);
  const branded = on && $('#ttBranded').checked, organic = on && $('#ttOrganic').checked;
  const priv = $('#ttPrivacy');
  [...priv.options].forEach(o => { if (o.value === 'SELF_ONLY') o.disabled = branded; });
  if (branded && priv.value === 'SELF_ONLY') { priv.value = ''; }
  $('#ttCommercialNote').textContent = !on ? '' : (branded ? 'Your video will be labeled "Paid partnership". Branded content can\'t be private.'
    : organic ? 'Your video will be labeled "Promotional content".' : 'Pick at least one.');
  const music = '<a href="https://www.tiktok.com/legal/page/global/music-usage-confirmation/en" target="_blank" rel="noopener">Music Usage Confirmation</a>';
  const bc = '<a href="https://www.tiktok.com/legal/page/global/bc-policy/en" target="_blank" rel="noopener">Branded Content Policy</a>';
  $('#ttConsentText').innerHTML = branded ? `By posting, you agree to TikTok's ${bc} and ${music}.` : `By posting, you agree to TikTok's ${music}.`;
}
['#ttCommercial', '#ttBranded', '#ttOrganic'].forEach(s => $(s).addEventListener('change', updateCommercial));

function tiktokChoice() {
  if (!directTikTok().length) return null;
  const com = $('#ttCommercial').checked;
  return {privacy_level: $('#ttPrivacy').value || null, allow_comment: $('#ttComment').checked, allow_duet: $('#ttDuet').checked,
    allow_stitch: $('#ttStitch').checked, brand_content: com && $('#ttBranded').checked, brand_organic: com && $('#ttOrganic').checked,
    consent: $('#ttConsent').checked};
}

$('#scheduleBtn').onclick = async () => {
  const accounts = [...document.querySelectorAll('#targets input:checked')].map(i => i.value);
  const tt = tiktokChoice();
  if (tt) {
    if (!tt.privacy_level) return alert('Choose who can see the TikTok post.');
    if ($('#ttCommercial').checked && !tt.brand_content && !tt.brand_organic) return alert('Pick "Your brand", "Branded content" or both, or turn off the promotion switch.');
    if (!tt.consent) return alert('Tick the TikTok declaration to post directly.');
  }
  let when = $('#when').value;
  if (when === 'at') { if (!$('#whenAt').value) return alert('Pick a time.'); when = $('#whenAt').value; }
  $('#scheduleBtn').disabled = true;
  const r = await api('/api/hub/schedule', {run: $('#run').value, clip: $('#clip').value, version: Number($('#ver').value), accounts, when, tiktok: tt});
  $('#scheduleBtn').disabled = false;
  showResult(r);
  load(true);
};
$('#planBtn').onclick = async () => {
  const r = await api('/api/hub/import_plan', {run: $('#run').value, tiktok: tiktokChoice()});
  showResult(r); load(true);
};
function showResult(r) {
  if (!r.ok) { $('#schedResult').innerHTML = `<p class="err">${esc(r.error)}</p>`; return; }
  const name = id => (S.accounts.find(a => a.id === id) || {}).name || id;
  $('#schedResult').innerHTML = '<ul class="res">' +
    r.jobs.map(j => `<li><span class="st ${j.status}">${j.status}</span> ${esc(name(j.account_id))} · ${fmtTime(j.post_at)}${j.dry_run ? ' <span class="chip dry">dry run</span>' : ''}</li>`).join('') +
    r.skipped.map(s => `<li><span class="st failed">skipped</span> ${esc(s.account)}: ${esc(s.why)}</li>`).join('') + '</ul>';
}

// ---------------------------------------------------------------- queue
const STATUS = {queued: 'queued', posting: 'posting', posted: 'posted', sent_to_inbox: 'in TikTok inbox', dry_run_ok: 'dry run passed',
  failed: 'failed', cancelled: 'cancelled', blocked: 'needs a choice'};
function renderQueue() {
  const name = id => { const a = S.accounts.find(x => x.id === id); return a ? a.name : '(removed account)'; };
  if (!S.jobs.length) { $('#queue').innerHTML = '<p class="hint">Nothing scheduled yet.</p>'; return; }
  $('#queue').innerHTML = `<table><thead><tr><th>When</th><th>Where</th><th>Clip</th><th>Status</th><th></th></tr></thead><tbody>` +
    S.jobs.map(j => `<tr data-job="${esc(j.id)}">
      <td>${fmtTime(j.post_at)}</td>
      <td><span class="pf ${j.platform}">${esc(PNAME[j.platform])}</span><br>${esc(name(j.account_id))}</td>
      <td>${j.preview ? `<a href="${esc(j.preview)}" target="_blank" rel="noopener">${esc(j.clip)}</a>` : esc(j.clip)} v${j.version}
        <details><summary class="hint">caption</summary><div class="mono">${esc(j.caption)}</div></details></td>
      <td><span class="st ${j.status}">${esc(STATUS[j.status] || j.status)}</span>${j.dry_run ? ' <span class="chip dry">dry</span>' : ''}
        ${j.url ? `<br><a href="${esc(j.url)}" target="_blank" rel="noopener">open post</a>` : ''}
        ${j.note ? `<div class="hint">${esc(j.note)}</div>` : ''}${j.last_error ? `<div class="err">${esc(j.last_error)}</div>` : ''}
        ${j.log && j.log.length ? `<details><summary class="hint">${j.log.length} API calls</summary><div class="mono">${j.log.map(c => esc(`${c.method} ${c.url}${c.bytes ? ` (${c.bytes} bytes)` : ''}`)).join('\n')}</div></details>` : ''}</td>
      <td>${['queued', 'blocked', 'failed', 'dry_run_ok', 'cancelled'].includes(j.status) ? `<button data-act="now">${j.status === 'dry_run_ok' ? 'Run again' : 'Post now'}</button>` : ''}
        ${['failed', 'blocked'].includes(j.status) ? '<button data-act="retry">Retry</button>' : ''}
        ${['queued', 'blocked', 'failed'].includes(j.status) ? '<button class="danger" data-act="cancel">Cancel</button>' : ''}</td></tr>`).join('') + '</tbody></table>';
}
$('#queue').addEventListener('click', async e => {
  const act = e.target.dataset.act, row = e.target.closest('[data-job]');
  if (!act || !row) return;
  const r = await api('/api/hub/job', {id: row.dataset.job, action: act});
  if (!r.ok) return alert(r.error);
  if (act === 'now') { await api('/api/hub/tick', {}); for (const ms of [800, 2000, 4000]) setTimeout(() => load(false), ms); }
  load(true);
});
$('#tickBtn').onclick = async () => {
  $('#tickBtn').disabled = true; await api('/api/hub/tick', {});
  // posting runs in the background; refresh a few times so the statuses move without a page reload
  for (const ms of [800, 2000, 4000]) setTimeout(() => load(false), ms);
  setTimeout(() => { $('#tickBtn').disabled = false; }, 2000);
};

load(true).then(loadRuns);
setInterval(() => { if (!document.hidden) load(false); }, 10000);
