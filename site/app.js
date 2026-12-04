"use strict";
const $ = (s, r = document) => r.querySelector(s);
const el = (tag, cls, html) => { const e = document.createElement(tag); if (cls) e.className = cls; if (html != null) e.innerHTML = html; return e; };
const pct = (x, d = 0) => (x * 100).toFixed(d) + "%";
const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;

/* ---------- protocol parameters (nyx/params.py) ---------- */
const D = 0.9862, REP_MIN = 0.05, MAX_SHARE = 0.3, MAX_BOOST = 2, MISSED_SAMPLES = 5;

/* Voting cap: port of state.cap_weights (water-filling, then boost limit). */
function levelFor(ws, target) {
  const n = ws.length; let rest = ws.reduce((a, b) => a + b, 0);
  for (let k = 1; k <= n; k++) {
    rest -= ws[k - 1];
    const c = (target - rest) / k, lower = k < n ? ws[k] : 0;
    if (lower <= c && c <= ws[k - 1]) return c;
  }
  return ws[0];
}
function capWeights(raw) {
  const n = raw.length; if (n * MAX_SHARE <= 1 + 1e-9) return raw.slice();
  const total = raw.reduce((a, b) => a + b, 0); if (!total) return raw.slice();
  if (Math.max(...raw) <= total * MAX_SHARE) return raw.slice();
  const ws = raw.slice().sort((a, b) => b - a); let rest = total, cap = null;
  for (let k = 1; k < n; k++) {
    if (1 - k * MAX_SHARE <= 0) break;
    rest -= ws[k - 1];
    const c = rest * MAX_SHARE / (1 - k * MAX_SHARE);
    if (ws[k] <= c && c <= ws[k - 1]) { cap = c; break; }
  }
  if (cap == null) return raw.slice();
  cap = Math.max(cap, levelFor(ws, total / MAX_BOOST));
  return raw.map((w) => Math.min(w, cap));
}

/* ======================= live network model ======================= */
const Sim = (() => {
  const COLORS = ["var(--v1)", "var(--v2)", "var(--v3)", "var(--v4)", "var(--v5)"];
  const BW = 96, GAP = 26;
  let S, timer, slotNo, paused = false, haltTimer = null;
  const chainEl = $("#chain"), logEl = $("#log"), valsEl = $("#vals");

  function fresh() {
    return {
      vals: [1, 2, 3, 4].map((i) => ({ name: "node" + i, color: COLORS[i - 1], stake: 500, rep: 0.5, online: true, slashed: false, votes: true })),
      blocks: [], height: 0, finalized: 0, capOn: true, gasOn: true, equivocator: null, spinQueue: 0, attackerPaid: 0, halted: false,
    };
  }

  function weights() {
    const act = S.vals.filter((v) => !v.slashed);
    const raw = act.map((v) => v.stake * v.rep);
    const w = S.capOn ? capWeights(raw) : raw;
    const total = w.reduce((a, b) => a + b, 0);
    const map = new Map(); act.forEach((v, i) => map.set(v, w[i] / total));
    return map;
  }

  function log(text, cls = "") {
    const li = el("li", cls, `<span class="t">#${String(slotNo).padStart(3, "0")}</span>${text}`);
    logEl.prepend(li);
    while (logEl.children.length > 14) logEl.lastChild.remove();
  }

  function sample(v, x, times = 1) { for (let i = 0; i < times; i++) v.rep = Math.max(REP_MIN, D * v.rep + (1 - D) * x); }

  function pickProposer(w) {
    let r = Math.random(), last;
    for (const [v, s] of w) { last = v; if ((r -= s) <= 0) return v; }
    return last;
  }

  function tick() {
    if (paused || S.halted) return;
    slotNo++;
    const w = weights();

    // finality for the previous block: its votes are now on chain
    const prev = S.blocks.filter((b) => !b.missed && !b.fork).at(-1);
    let onlineShare = 0;
    for (const [v, s] of w) if (v.online) onlineShare += s;
    if (prev && !prev.final && onlineShare >= 2 / 3 - 1e-9) {
      const newly = S.blocks.filter((b) => !b.final && !b.missed && !b.fork);
      newly.forEach((b) => (b.final = true));
      S.finalized = prev.h;
      log(newly.length > 1 ? `finality caught up: ${newly[0].h}–${prev.h} final` : `block ${prev.h} final (${pct(onlineShare)} of weight voted)`, "final");
    }
    if (prev) prev.voters = [...w.keys()].filter((v) => v.online).map((v) => v.color);

    let proposer = pickProposer(w);
    if (S.equivocator && !S.equivocator.slashed && S.equivocator.online) proposer = S.equivocator;

    if (!proposer.online) {
      S.blocks.push({ missed: true, h: S.height + 1, color: proposer.color, who: proposer.name });
      sample(proposer, 0, MISSED_SAMPLES);
      log(`slot missed: ${proposer.name} is offline`, "bad");
    } else {
      const b = { h: ++S.height, color: proposer.color, who: proposer.name, final: false, voters: [], oog: 0 };
      // contract calls: block gas limit 200k, each spin call budgets 50k
      if (S.spinQueue > 0) {
        if (!S.gasOn) { S.blocks.push(b); return haltChain(b); }
        const n = Math.min(4, S.spinQueue); S.spinQueue -= n; b.oog = n; S.attackerPaid += n * 500;
        log(`${n} × spin() out_of_gas, rolled back; attacker paid ${(S.attackerPaid).toLocaleString()} NYX`, "bad");
        if (!S.spinQueue) log("attack over: every call stopped by gas, no slot lost", "ok");
      }
      // evidence from a double-sign in the previous slot
      const pend = S.blocks.find((x) => x.fork && !x.handled);
      if (pend) {
        pend.handled = true;
        const v = S.equivocator; const before = v.stake; v.stake = before / 2; v.slashed = true; S.equivocator = null;
        log(`block ${b.h} carries evidence: ${v.name} slashed ${before} → ${v.stake}, removed`, "bad");
        $("#c-equiv").disabled = true;
      }
      S.blocks.push(b);
      if (S.equivocator === proposer) {
        S.blocks.push({ fork: true, h: b.h, color: proposer.color, who: proposer.name });
        log(`${proposer.name} signed two blocks for height ${b.h}`, "bad");
      }
      for (const v of S.vals) if (!v.slashed && v !== proposer) sample(v, v.online ? 1 : 0);
      sample(proposer, 1);
    }
    if (S.blocks.length > 40) S.blocks.splice(0, S.blocks.length - 40);
    render(w);
  }

  function haltChain(b) {
    S.halted = true; render(weights());
    log(`block ${b.h} contains spin(): validators cannot finish executing it`, "bad");
    const halt = $("#halt"); halt.hidden = false;
    let steps = 0; const t0 = performance.now();
    haltTimer = setInterval(() => { steps = Math.round((performance.now() - t0) * 3600); $("#halt-steps").textContent = steps.toLocaleString(); }, 80);
    $("#st-state").textContent = "halted"; $("#st-state").className = "v bad";
  }

  function render(w = weights()) {
    // chain strip, newest on the right
    const width = chainEl.clientWidth, perRow = Math.max(3, Math.floor((width - 24) / (BW + GAP)) + 1);
    const main = S.blocks.filter((b) => !b.fork), shown = main.slice(-perRow);
    const right = width - 24 - BW;
    const keep = new Set();
    shown.forEach((b, i) => {
      const x = right - (shown.length - 1 - i) * (BW + GAP);
      b.x = x; keep.add(b);
      let node = b.node;
      if (!node) {
        node = b.node = el("div", "blk new");
        node.style.left = (x + (reduced ? 0 : BW)) + "px";
        chainEl.append(node);
        requestAnimationFrame(() => node.classList.remove("new"));
      }
      node.className = "blk" + (b.missed ? " missed" : "") + (b.final ? " final" : "");
      node.style.left = x + "px";
      node.innerHTML = b.missed
        ? `<div class="h">skip</div><div class="p"><i style="background:${b.color}"></i>${b.who} missed</div>`
        : `<div class="h">${b.h}</div><div class="p"><i style="background:${b.color}"></i>${b.who}</div>${b.final ? '<span class="tag">final</span>' : ""}${b.oog ? `<span class="oog">${b.oog}× out of gas</span>` : ""}<div class="vt">${S.vals.map((v) => `<b style="${b.voters.includes(v.color) ? "background:" + v.color : ""}"></b>`).join("")}</div>`;
    });
    S.blocks.filter((b) => b.fork).forEach((b) => {
      const parent = main.find((m) => m.h === b.h && !m.missed);
      if (!parent || !keep.has(parent)) { if (b.node) b.node.remove(); b.node = null; return; }
      keep.add(b);
      if (!b.node) { b.node = el("div", "blk fork"); chainEl.append(b.node); }
      b.node.style.left = parent.x + "px";
      b.node.innerHTML = `<div class="h">${b.h}′</div><span class="bad">${b.handled ? "evidence" : "conflict"}</span>`;
    });
    [...chainEl.querySelectorAll(".blk")].forEach((n) => { if (![...keep].some((b) => b.node === n)) n.remove(); });

    // stats
    let online = 0; for (const [v, s] of w) if (v.online) online += s;
    $("#st-height").textContent = S.height;
    $("#st-final").textContent = S.finalized;
    $("#st-online").textContent = pct(online);
    if (!S.halted) {
      const ok = online >= 2 / 3 - 1e-9;
      $("#st-state").textContent = ok ? "running" : "stalled";
      $("#st-state").className = "v" + (ok ? "" : " bad");
    }

    // validators
    valsEl.innerHTML = "";
    for (const v of S.vals) {
      const share = w.get(v) || 0;
      const tr = el("tr", v.slashed ? "out" : v.online ? "" : "off-row");
      const status = v.slashed ? '<span class="chip slashed">slashed</span>' : v.online ? '<span class="chip">online</span>' : '<span class="chip off">offline</span>';
      tr.innerHTML = `<td class="n"><i style="background:${v.color}"></i>${v.name}</td><td>${Math.round(v.stake).toLocaleString()}</td>
        <td><span class="bar"><span><b style="width:${pct(v.rep, 1)}"></b></span>${pct(v.rep)}</span></td>
        <td><span class="bar share"><span><b style="width:${pct(share, 1)}"></b></span>${pct(share, 1)}</span></td><td>${status}</td>`;
      valsEl.append(tr);
    }
  }

  function reset() {
    clearInterval(timer); clearInterval(haltTimer); $("#halt").hidden = true;
    chainEl.innerHTML = ""; logEl.innerHTML = "";
    S = fresh(); slotNo = 0;
    S.capOn = $("#t-cap").checked; S.gasOn = $("#t-gas").checked;
    ["#c-crash", "#c-whale", "#c-equiv", "#c-loop"].forEach((id) => { $(id).disabled = false; });
    $("#c-crash").setAttribute("aria-pressed", "false"); $("#c-crash").textContent = "Take node3 offline";
    log("genesis: 4 validators, 500 stake each, 50% reputation");
    render();
    timer = setInterval(tick, 1000);
    setTimeout(tick, 250);
  }

  // controls
  $("#c-crash").addEventListener("click", (e) => {
    const v = S.vals[2]; v.online = !v.online;
    e.currentTarget.setAttribute("aria-pressed", String(!v.online));
    e.currentTarget.textContent = v.online ? "Take node3 offline" : "Bring node3 back";
    log(v.online ? "node3 restarted, catching up from disk" : "node3 crashed", v.online ? "ok" : "bad"); render();
  });
  $("#c-whale").addEventListener("click", (e) => {
    // A newcomer (10% reputation) with so much stake that, even after its reputation decays to the
    // 5% floor, it still holds 41% of the raw weight: without the cap, finality cannot recover.
    const others = S.vals.filter((v) => !v.slashed).reduce((t, v) => t + v.stake * v.rep, 0);
    const stake = Math.round(((0.41 / 0.59) * others) / REP_MIN);
    S.vals.push({ name: "whale", color: COLORS[4], stake, rep: 0.1, online: false, slashed: false });
    e.currentTarget.disabled = true;
    const share = (stake * 0.1) / (stake * 0.1 + others);
    log(`whale stakes ${stake.toLocaleString()} (${pct(share)} of raw weight) and goes offline${S.capOn ? "; the cap holds it to 30%" : ""}`, "bad"); render();
  });
  $("#c-equiv").addEventListener("click", (e) => {
    S.equivocator = S.vals[3]; e.currentTarget.disabled = true;
    log("node4 will sign two blocks when it next proposes", "bad");
  });
  $("#c-loop").addEventListener("click", (e) => {
    S.spinQueue += 30; e.currentTarget.disabled = true;
    log(`attacker deploys spin() and sends 30 calls at fee 500${S.gasOn ? "" : " — gas metering is OFF"}`, "bad");
  });
  $("#t-cap").addEventListener("change", (e) => { S.capOn = e.target.checked; log(`voting cap ${S.capOn ? "on" : "off"}`); render(); });
  $("#t-gas").addEventListener("change", (e) => { S.gasOn = e.target.checked; log(`gas metering ${S.gasOn ? "on" : "off"}`); });
  $("#c-reset").addEventListener("click", reset);
  $("#halt-restart").addEventListener("click", () => { $("#t-gas").checked = true; reset(); });
  $("#sim-pause").addEventListener("click", (e) => {
    paused = !paused; e.currentTarget.textContent = paused ? "Resume" : "Pause"; e.currentTarget.setAttribute("aria-pressed", String(paused));
  });
  document.addEventListener("visibilitychange", () => { if (document.hidden) paused = true; else if ($("#sim-pause").getAttribute("aria-pressed") !== "true") paused = false; });
  addEventListener("resize", () => render());
  if (reduced) { paused = true; $("#sim-pause").textContent = "Resume"; $("#sim-pause").setAttribute("aria-pressed", "true"); }
  return { reset };
})();
Sim.reset();

/* ======================= reputation chart ======================= */
(function repChart() {
  const svg = $("#rep-chart"), W = 560, H = 320, L = 44, R = 92, T = 18, B = 36, N = 350;
  const series = [
    { name: "Founder", color: "var(--v1)", r0: 0.5, x: () => 1 },
    { name: "Newcomer", color: "var(--v2)", r0: 0.1, x: () => 1 },
    { name: "Crash + return", color: "var(--v4)", r0: 0.5, x: (t) => (t >= 90 && t < 130 ? -1 : 1) },
    { name: "Quitter", color: "var(--rose)", r0: 0.5, x: (t) => (t < 150 ? 1 : 0) },
  ];
  const X = (t) => L + (t / N) * (W - L - R), Y = (r) => T + (1 - r) * (H - T - B);
  let g = "";
  [0, 0.25, 0.5, 0.75, 1].forEach((r) => {
    g += `<line x1="${L}" x2="${W - R}" y1="${Y(r)}" y2="${Y(r)}" stroke="#1d1d28"/>`;
    g += `<text x="${L - 8}" y="${Y(r) + 4}" text-anchor="end" font-size="11" fill="var(--dim)" font-family="var(--mono)">${r * 100}%</text>`;
  });
  [0, 100, 200, 300].forEach((t) => (g += `<text x="${X(t)}" y="${H - 12}" text-anchor="middle" font-size="11" fill="var(--dim)" font-family="var(--mono)">${t}</text>`));
  g += `<rect x="${X(90)}" y="${T}" width="${X(130) - X(90)}" height="${H - T - B}" fill="rgba(125,207,255,.06)"/>`;
  g += `<text x="${X(110)}" y="${T + 14}" text-anchor="middle" font-size="10.5" fill="var(--dim)">offline</text>`;
  const ends = [];
  series.forEach((s) => {
    let r = s.r0, d = `M${X(0)},${Y(r)}`;
    for (let t = 1; t <= N; t++) {
      const x = s.x(t);
      if (x === -1) { r = Math.max(REP_MIN, r); for (let i = 0; i < 1; i++) r = Math.max(REP_MIN, D * r); }
      else r = Math.max(REP_MIN, D * r + (1 - D) * x);
      d += `L${X(t).toFixed(1)},${Y(r).toFixed(1)}`;
    }
    g += `<path d="${d}" fill="none" stroke="${s.color}" stroke-width="2" stroke-linejoin="round"/>`;
    ends.push({ y: Y(r), s, r });
  });
  ends.sort((a, b) => a.y - b.y);
  for (let i = 1; i < ends.length; i++) if (ends[i].y - ends[i - 1].y < 15) ends[i].y = ends[i - 1].y + 15;
  ends.forEach((e) => (g += `<text x="${W - R + 8}" y="${e.y + 4}" font-size="11.5" fill="${e.s.color}">${e.s.name}</text>`));
  g += `<text x="${(L + W - R) / 2}" y="${H - 0}" text-anchor="middle" font-size="11" fill="var(--dim)">block</text>`;
  svg.insertAdjacentHTML("beforeend", g);
})();

/* ======================= voting cap widget ======================= */
(function capWidget() {
  const slider = $("#cap-slider"), bars = $("#cap-bars"), verdict = $("#cap-verdict");
  function draw() {
    const s = slider.value / 100; $("#cap-raw").textContent = slider.value + "%";
    const other = (1 - s) / 3, raw = [s, other, other, other], capped = capWeights(raw);
    const ct = capped.reduce((a, b) => a + b, 0), cs = capped.map((w) => w / ct);
    const row = (lbl, parts) => `<div class="row"><span class="lbl">${lbl}</span><div class="track">${parts.map((p, i) => `<div class="seg" style="width:${p * 100}%;background:${["var(--v5)", "var(--v1)", "var(--v2)", "var(--v3)"][i]};${i ? "opacity:.8;border-left:1px solid #000" : ""}"></div>`).join("")}<span class="mark" style="left:${100 / 3}%" title="one third"></span></div><span class="num">${pct(parts[0], 1)}</span></div>`;
    bars.innerHTML = row("Raw", raw) + row("With cap", cs) +
      `<div class="legend"><span><i style="background:var(--v5)"></i>largest validator</span><span><i style="background:var(--v1)"></i>three others</span><span>line at one third</span></div>`;
    const offNo = 1 - s, offCap = 1 - cs[0];
    const ok = (x) => x >= 2 / 3 - 1e-9;
    verdict.innerHTML = `If it goes offline, the rest hold ${pct(offNo)} of the vote without the cap (<b class="${ok(offNo) ? "ok" : "bad"}">${ok(offNo) ? "finality continues" : "finality stalls"}</b>) and ${pct(offCap)} with it (<b class="${ok(offCap) ? "ok" : "bad"}">${ok(offCap) ? "finality continues" : "finality stalls"}</b>).` +
      (s > 0.6 ? " Past about 65% the cap would have to more than double the others' shares, so it gives way: stake that concentrated has to be fixed socially, not by protocol." : "");
  }
  slider.addEventListener("input", draw); draw();
})();

/* ======================= NyxVM playground ======================= */
(function playground() {
  const ADDR = { alice: "nyx3f9a0c1e2b7d4a65c8e91f0b2d3c4e5f60718293", bob: "nyx8b21d4f6a0c3e5b7d9f1a2c4e6b8d0f2a4c6e8b0", carol: "nyxc04e7a19b3d5f7a9c1e3b5d7f9a1c3e5b7d9f1a3", contract: "nyx5d0a7e2c4b6f8a0c2e4b6d8f0a2c4e6b8d0f2a4c" };
  const NAME = Object.fromEntries(Object.entries(ADDR).map(([k, v]) => [v, k]));
  const short = (a) => (NAME[a] ? NAME[a] : a);
  const ROLE = { alice: "alice (buyer)", bob: "bob (seller)", carol: "carol (arbiter)" };
  let prog, progName = "escrow", storage, balances, height;
  const codeEl = $("#code");

  function hl(line) {
    const esc = (t) => t.replace(/&/g, "&amp;").replace(/</g, "&lt;");
    const ci = line.indexOf(";"); const code = ci < 0 ? line : line.slice(0, ci), com = ci < 0 ? "" : line.slice(ci);
    let h = esc(code).replace(/("[^"]*")/g, '<span class="s">$1</span>');
    h = h.replace(/^(\s*)([a-z_]+:)/, '$1<span class="l">$2</span>');
    h = h.replace(/^(\s+)([A-Z]+)\b/, '$1<span class="o">$2</span>');
    h = h.replace(/\b(JUMPI?|ARG)(<\/span>)?\s+(\w+)/, (m) => m);
    h = h.replace(/(\s)(\d+)(\s*$)/, '$1<span class="n">$2</span>$3');
    return h + (com ? `<span class="c">${esc(com)}</span>` : "");
  }
  function showCode(hits, last) {
    const src = NYX_SOURCES[progName];
    codeEl.innerHTML = src.trimEnd().split("\n").map((l, i) => `<span class="ln${hits && hits.has(i) ? " hit" : ""}${i === last ? " last" : ""}" ${hits && hits.has(i) ? `title="executed ${hits.get(i).toLocaleString()}×"` : ""}>${hl(l) || " "}</span>`).join("");
    if (last != null) { const n = codeEl.children[last]; if (n) codeEl.scrollTop = n.offsetTop - codeEl.clientHeight / 2; }
  }

  function deploy() {
    progName = document.querySelector('.tabs [aria-selected="true"]').dataset.prog;
    prog = NyxVM.assemble(NYX_SOURCES[progName]);
    balances = { alice: 1000, bob: 1000, carol: 1000, contract: 0 };
    storage = {}; height = 4;
    const ctx = { address: ADDR.contract, caller: ADDR.alice, value: 0, method: "init", args: [ADDR.bob, ADDR.carol], height, balance: 0, storage: {}, sends: [], logs: [], ret: null };
    const r = NyxVM.run(prog, ctx, 1000);
    const gas = r.gas + NyxVM.deployGas(NYX_SOURCES[progName]);
    const fee = Math.max(1, Math.ceil(gas / 100));
    storage = ctx.storage; balances.alice -= fee;
    const methods = progName === "escrow" ? ["deposit", "release", "refund", "status"] : ["spin"];
    $("#f-method").innerHTML = methods.map((m) => `<option>${m}</option>`).join("");
    $("#f-caller").innerHTML = ["alice", "bob", "carol"].map((c) => `<option value="${c}">${ROLE[c]}</option>`).join("");
    $("#f-value").value = progName === "escrow" ? 500 : 0;
    $("#f-fee").value = progName === "escrow" ? 5 : 500;
    $("#vm-intro").innerHTML = progName === "escrow"
      ? `alice deployed this escrow with <code>init(bob, carol)</code> for ${gas} gas (fee ${fee} NYX). Try: alice deposits 500, then bob tries to release it to himself, then carol releases it.`
      : `The attack contract from the demo. Call <code>spin</code> at any fee: it always runs out of gas. Untick gas metering to see what an unmetered node would face.`;
    showCode(); drawState({});
    $("#receipt").innerHTML = `<p class="empty">Deployed at ${short(ADDR.contract)} in block ${height}. Send a call to see its receipt.</p>`;
  }

  function drawState(changed) {
    $("#storage").innerHTML = Object.keys(storage).length
      ? Object.entries(storage).map(([k, v]) => `<dt>${k}</dt><dd class="${changed.s && changed.s.includes(k) ? "chg" : ""}">${typeof v === "string" ? short(v) : v}</dd>`).join("")
      : `<dt>empty</dt><dd></dd>`;
    $("#balances").innerHTML = Object.entries(balances).map(([k, v]) => `<dt>${k}</dt><dd class="${changed.b && changed.b.includes(k) ? "chg" : ""}">${v.toLocaleString()}</dd>`).join("");
  }

  $("#vm-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const caller = $("#f-caller").value, method = $("#f-method").value;
    const value = Math.max(0, Math.floor(+$("#f-value").value || 0));
    const fee = Math.min(500, Math.max(1, Math.floor(+$("#f-fee").value || 1)));
    const metered = $("#f-meter").checked;
    const rec = $("#receipt");
    if (balances[caller] < value + fee) { rec.innerHTML = `<p class="st bad">rejected before execution</p><dl><dt>reason</dt><dd>${caller} has ${balances[caller]} NYX, needs ${value + fee} (value + fee)</dd></dl>`; return; }
    height++;
    const budget = fee * NyxVM.GAS_PER_NYX;
    const ctx = { address: ADDR.contract, caller: ADDR[caller], value, method, args: [], height, balance: balances.contract + value, storage: { ...storage }, sends: [], logs: [], ret: null };
    let status, gas, err = "", hits, steps, last;
    const t0 = performance.now();
    try { const r = NyxVM.run(prog, ctx, budget, metered, metered ? 2e6 : 5e6); status = "ok"; gas = r.gas; hits = r.hits; steps = r.steps; last = r.last; }
    catch (x) { status = x instanceof NyxVM.OutOfGas ? "out_of_gas" : (x.message === "step limit reached" ? "still running" : "reverted"); gas = x.gas; hits = x.hits; steps = x.steps; last = x.last; err = x.message; }
    const ms = performance.now() - t0;
    const changed = { s: [], b: [caller] };
    if (status === "ok") {
      const paid = Math.max(1, Math.ceil(gas / 100));
      balances[caller] -= value + paid; balances.contract += value;
      for (const [to, amt] of ctx.sends) { const n = NAME[to]; balances.contract -= amt; balances[n] += amt; changed.b.push(n); }
      if (value) changed.b.push("contract");
      for (const k of Object.keys(ctx.storage)) if (storage[k] !== ctx.storage[k]) changed.s.push(k);
      storage = ctx.storage;
      rec.innerHTML = `<p class="st ok">ok · block ${height}</p><dl><dt>gas used</dt><dd>${gas} of ${budget}</dd><dt>fee paid</dt><dd>${paid} NYX (unused gas refunded)</dd>${ctx.logs.length ? `<dt>logs</dt><dd>${ctx.logs.join(", ")}</dd>` : ""}${ctx.sends.length ? `<dt>sends</dt><dd>${ctx.sends.map(([t, a]) => `${a} NYX → ${short(t)}`).join(", ")}</dd>` : ""}${ctx.ret != null ? `<dt>returned</dt><dd>${ctx.ret}${method === "status" ? ` (${["created", "funded", "released", "refunded"][ctx.ret] || "?"})` : ""}</dd>` : ""}</dl>`;
    } else if (status === "still running") {
      height--;
      rec.innerHTML = `<p class="st bad">never finishes</p><dl><dt>executed</dt><dd>${steps.toLocaleString()} instructions in ${ms.toFixed(0)} ms, stopped here by the page, not by the protocol</dd><dt>on a real node</dt><dd>without gas this call would run forever, and every validator runs it while validating the block: the chain halts</dd></dl>`;
    } else {
      balances[caller] -= fee;
      rec.innerHTML = `<p class="st ${status === "out_of_gas" ? "warn" : "bad"}">${status} · block ${height}</p><dl><dt>reason</dt><dd>${err}</dd><dt>gas used</dt><dd>${(gas || 0).toLocaleString()} of ${budget.toLocaleString()}</dd><dt>fee paid</dt><dd>${fee} NYX: the whole budget is kept on failure</dd><dt>state</dt><dd>every change rolled back${value ? `; the ${value} NYX sent stays with ${caller}` : ""}</dd></dl>`;
    }
    showCode(hits, last); drawState(changed);
  });
  $("#vm-redeploy").addEventListener("click", deploy);
  document.querySelectorAll(".tabs [role=tab]").forEach((t) => t.addEventListener("click", () => {
    document.querySelectorAll(".tabs [role=tab]").forEach((x) => x.setAttribute("aria-selected", String(x === t)));
    deploy();
  }));
  deploy();
})();
