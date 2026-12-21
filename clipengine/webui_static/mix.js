// Smarter mix panel in the Learning tab: what earns the most (length, lane, voice take), per account and campaign,
// and what the next run will do with it. Reads /api/mix only; nothing here changes the ledger.
(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (x) => String(x ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
  const css = `
  #mix .mixhead { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin: 22px 0 8px; }
  #mix .mixhead h2 { margin: 0 !important; }
  #mix select { width: auto; background: var(--bg); color: var(--text); border: 1px solid var(--line); border-radius: 8px; padding: 5px 8px; }
  #mix .mixgrid { display: grid; grid-template-columns: repeat(auto-fill, minmax(330px, 1fr)); gap: 10px; }
  #mix .arm { display: grid; grid-template-columns: 1fr 64px 46px 54px 52px; gap: 6px; align-items: center; font-size: 12px; padding: 3px 0; }
  #mix .arm.top { font-weight: 650; }
  #mix .arm .lab { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  #mix .arm .num { text-align: right; color: var(--muted); }
  #mix .arm.hdr { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: .04em; }
  #mix .pb { position: relative; height: 8px; background: var(--panel-2); border-radius: 4px; margin-top: 3px; }
  #mix .pb i { position: absolute; left: 0; top: 0; bottom: 0; background: var(--accent); border-radius: 4px; }
  #mix .up { color: #4ade80; } #mix .down { color: #f87171; }
  #mix .next { background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 10px 14px; margin-top: 10px; font-size: 13px; }
  #mix .chips span { display: inline-block; border: 1px solid var(--line); border-radius: 999px; padding: 2px 9px; margin: 2px 4px 2px 0; font-size: 12px; }`;
  const st = document.createElement("style");
  st.textContent = css;
  document.head.appendChild(st);

  const lift = (x) => `<span class="${x >= 1.05 ? "up" : x <= 0.95 ? "down" : ""}">x${x.toFixed(2)}</span>`;
  const money = (x) => x == null ? "–" : "$" + x.toFixed(2);
  const views = (x) => x == null ? "–" : x >= 1000 ? (x / 1000).toFixed(1) + "k" : String(x);
  const LEN = {short: "short", mid: "mid", long: "long"};

  function dimCard(d) {
    const rows = d.arms.map((a, i) => `<div class="arm${i === 0 && a.n ? " top" : ""}">
        <div><div class="lab" title="${esc(a.label)}">${esc(a.label)}</div><div class="pb"><i style="width:${Math.round(a.p_best * 100)}%"></i></div></div>
        <span class="num">${views(a.avg_views)}</span><span class="num">${money(a.avg_payout)}</span>
        <span class="num">${lift(a.lift)}</span><span class="num">${a.n}</span></div>`).join("");
    return `<div class="card"><div style="font-weight:650;margin-bottom:6px">${esc(d.label)}</div>
      <div class="arm hdr"><span>chance it earns most</span><span class="num">avg views</span><span class="num">avg $</span><span class="num">vs usual</span><span class="num">clips</span></div>${rows}</div>`;
  }

  function nextLine(nx, scope) {
    if (!nx.active) return `<div class="next">Next run: unchanged. ${esc(nx.reason)}.</div>`;
    const counts = {};
    nx.lengths.forEach(b => counts[b] = (counts[b] || 0) + 1);
    const chips = Object.entries(counts).map(([b, n]) => `<span>${n} ${esc(LEN[b] || b)}</span>`).join("");
    const lanes = nx.sprint_max == null ? "" : `<span>${nx.sprint_max} sprint</span><span>${nx.lengths.length - nx.sprint_max} deep</span>`;
    const take = nx.take_mode ? `<span>record takes: ${esc(nx.take_mode)}</span>` : "";
    const who = scope.account ? ` for ${esc(scope.account)}` : "";
    return `<div class="next"><b>A run of ${nx.lengths.length} clips${who} will look about like this</b> <span class="chips">${chips}${lanes}${take}</span>
      <div class="hint">Each slot is drawn from what has earned most, so winners get most slots and the rest still get tried.
      Off for one run with <code>--no-mix</code>; the run log says what it chose.</div></div>`;
  }

  function perAccount(rep) {
    if (!rep.per_account.length) return `<p class="hint">Log which account each clip went out on (the posting hub does it for you) to see this per account.</p>`;
    const cell = (x) => `${esc(x.label)} <span class="hint" style="margin:0">(${Math.round(x.p_best * 100)}% · ${lift(x.lift)})</span>`;
    return `<div style="overflow:auto"><table class="t"><tr><th>account</th><th>clips</th><th>best length</th><th>best lane</th><th>best take</th></tr>`
      + rep.per_account.map(p => `<tr><td><b>${esc(p.account)}</b></td><td>${p.clips}</td><td>${cell(p.length_bucket)}</td><td>${cell(p.lane)}</td><td>${cell(p.take_mode)}</td></tr>`).join("")
      + `</table></div>`;
  }

  let scope = {account: "", campaign: ""};
  async function loadMix() {
    const box = $("mix");
    if (!box) return;
    const q = new URLSearchParams(Object.entries(scope).filter(([, v]) => v)).toString();
    const r = await fetch("/api/mix" + (q ? "?" + q : ""));
    const rep = await r.json();
    if (!rep.ok) throw new Error(rep.error || "could not load the smarter mix");
    const opt = (list, v, all) => `<option value="">${all}</option>` + list.map(x => `<option${x === v ? " selected" : ""}>${esc(x)}</option>`).join("");
    const judged = Object.entries(rep.basis).map(([k, n]) => `${k} on ${n}`).join(", ");
    box.innerHTML = `<div class="mixhead"><h2>Smarter mix: what earns the most</h2>
        <select id="mixAcct">${opt(rep.accounts, scope.account, "all accounts")}</select>
        <select id="mixCamp">${opt(rep.campaigns, scope.campaign, "all campaigns")}</select></div>
      <p class="hint">${rep.n_scored} clips with results${judged ? ", judged by " + esc(judged) : ""}.
        A clip counts as earning when its payout ranks high in its own campaign and platform (views when payouts are missing).
        "vs usual" = views against your typical views there. An account or campaign starts from what all your clips say and moves as its own results come in.</p>
      ${rep.active ? "" : `<p class="hint"><b>Learning, not steering yet:</b> runs stay as they are until ${rep.min_scored} clips have results.</p>`}
      <div class="mixgrid">${Object.values(rep.dims).map(dimCard).join("")}</div>
      ${nextLine(rep.next, rep.scope)}
      <h2 style="margin-top:16px">By account</h2>${perAccount(rep)}`;
    $("mixAcct").onchange = (e) => { scope.account = e.target.value; loadMix().catch(err => $("lerr").textContent = err.message); };
    $("mixCamp").onchange = (e) => { scope.campaign = e.target.value; loadMix().catch(err => $("lerr").textContent = err.message); };
  }
  window.loadMix = loadMix;
  // the Learning tab may already be open (#learn) before this script loaded
  if ($("learning") && $("learning").style.display === "block") loadMix().catch(() => {});
})();
