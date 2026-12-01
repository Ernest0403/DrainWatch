{
/* ========================================================================
   1. Config and shared state
   ======================================================================== */
const CONFIG = Object.assign({ live: false, dev: 'dw-node-01', site: 'Drain A, USM Penang', depthCm: 120 }, window.DW_CONFIG || {});
const NAMES = ['Normal', 'Watch', 'Danger'];
const STATE_IDX = { NORMAL: 0, WATCH: 1, DANGER: 2 };
const cfg = { watchPct: 50, dangerPct: 80, watchRise: 1.0, watchRiseWet: 0.5, dangerRise: 3.0, soilSat: 80 };
const $ = id => document.getElementById(id);
const fmtT = new Intl.DateTimeFormat('en-MY', { hour: '2-digit', minute: '2-digit', hour12: false });
const fmtTs = new Intl.DateTimeFormat('en-MY', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
const fmtD = new Intl.DateTimeFormat('en-MY', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false });
const RANGE_MS = { '1h': 3600e3, '6h': 21600e3, '24h': 86400e3, '7d': 604800e3 };

const S = [];                 // full-resolution reading buffer: state evaluation, banner, KPIs
let hist = [];                 // chart data for the currently selected range
const E = [];                  // event log, newest first
let range = '1h';
let curState = 0, stateSince = 0, clearSince = 0;
let silenced = false, barrierMode = 'auto';
let online = true;
let pending = null;             // { cmd, label, els, mode, timer } for the control awaiting a cmd_ack
let bufTimer = null;            // debounce for replayed (buf) readings
let rangeTimer = null;          // periodic reload for ranges longer than 1 h
let everConnected = false;      // so the first stream open doesn't trigger a reload

const sign = v => (v >= 0 ? '+' : '−') + Math.abs(v).toFixed(1);
const say = (id, msg) => { $(id).textContent = msg; };
const dispState = s => typeof s === 'number' ? NAMES[s] : (NAMES[STATE_IDX[s]] ?? s);
function toStateIndex(r) {
  if (typeof r.state === 'number') return r.state;
  if (typeof r.state_i === 'number') return r.state_i;
  if (typeof r.state === 'string') return STATE_IDX[r.state] ?? 0;
  return 0;
}

/* colours resolved from CSS so the canvas follows the theme */
const probe = $('probe');
const css = v => { probe.style.color = `var(${v})`; return getComputedStyle(probe).color; };
let C = {};
const readColours = () => { C = { water: css('--water'), ok: css('--ok'), watch: css('--watch'), danger: css('--danger'), ink: css('--ink'), muted: css('--muted'), line: css('--line'), bg: css('--bg') }; };
readColours();

/* ========================================================================
   2. State rules: riseAt() and evaluate(), unchanged. Demo uses them;
      live takes state from the node.
   ======================================================================== */
function riseAt(ts) {
  const w = []; for (let i = S.length - 1; i >= 0 && ts - S[i].ts <= 60000; i--) w.push(S[i]);
  if (w.length < 3) return 0;
  const tm = w.reduce((a, r) => a + r.ts / 60000, 0) / w.length, hm = w.reduce((a, r) => a + r.lvl_cm, 0) / w.length;
  let num = 0, den = 0; for (const r of w) { const dt = r.ts / 60000 - tm; num += dt * (r.lvl_cm - hm); den += dt * dt; }
  return den > 0 ? num / den : 0;
}
function nextState(prevState, prevClearSince, r, ts) {       // pure rule, shared by evaluate() and the demo's historical backfill
  const wr = r.soil >= cfg.soilSat ? cfg.watchRiseWet : cfg.watchRise;
  const danger = r.lvl_pct >= cfg.dangerPct || r.rise >= cfg.dangerRise;
  const watch = r.lvl_pct >= cfg.watchPct || (r.rain > 0 && r.rise >= wr);
  const tgt = danger ? 2 : watch ? 1 : 0;
  if (tgt > prevState) return { state: tgt, clearSince: 0 };
  if (tgt < prevState) {
    const since = prevClearSince || ts;
    return ts - since >= 60000 ? { state: tgt, clearSince: 0 } : { state: prevState, clearSince: since };
  }
  return { state: prevState, clearSince: 0 };
}
function evaluate(r, ts) {      // same rules and 60 s hold as the firmware
  const { state, clearSince: cs } = nextState(curState, clearSince, r, ts);
  clearSince = cs;
  return state;
}

/* ========================================================================
   3. Demo source
   ======================================================================== */
function demoSource(devCfg) {
  let on, timer = null, seed = 7, simM = -360;
  const rnd = () => { seed |= 0; seed = seed + 0x6D2B79F5 | 0; let t = Math.imul(seed ^ seed >>> 15, 1 | seed); t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t; return ((t ^ t >>> 14) >>> 0) / 4294967296; };
  const T0 = Date.now();
  const levelAt = m => m < -40 ? 26 : m <= 0 ? 26 + 72 * ((m + 40) / 40) ** 2 : m <= 6 ? 98 + 3.6 * m - 0.3 * m * m : Math.max(30, 108.8 - 1.2 * (m - 6));
  const rainAt = m => m >= -55 && m <= 10 ? (m > -30 && m < 5 ? 2 : 1) : 0;
  const soilAt = m => m < -55 ? 55 : m <= 30 ? Math.min(88, 55 + (m + 55) * 0.6) : Math.max(60, 88 - (m - 30) * 0.2);
  const tempAt = m => m < -55 ? 29.4 : Math.max(26.2, 29.4 - (m + 55) * 0.08);
  const rhAt = m => m < -55 ? 78 : Math.min(96, 78 + (m + 55) * 0.4);

  function sample(m, buf) {          // one jittered reading at storm-minute m, state via the shared rule
    const ts = T0 + m * 60000, lvl = Math.max(0, levelAt(m) + (rnd() - 0.5) * 0.15);
    const r = { ts, lvl_cm: lvl, lvl_pct: lvl / devCfg.depthCm * 100, rain: rainAt(m), soil: soilAt(m), temp: tempAt(m), rh: rhAt(m), rssi: -58 - Math.round(rnd() * 8), buf: !!buf };
    r.rise = 0; S.push(r); r.rise = riseAt(ts); S.pop();     // slope includes this reading, without double-storing it
    r.state = evaluate(r, ts);
    return r;
  }
  function seedPast() {              // the last 6 h, offline gap included, ending with curState set
    let prev = 0;
    for (; simM <= 0; simM += 1 / 6) {
      const off = simM > -140 && simM < -126;
      if (Math.abs(simM + 140) < 0.09) on.event({ ts: T0 + simM * 60000, type: 'offline' });
      const r = sample(simM, off);
      S.push(r);
      if (r.state !== prev) { on.event({ ts: r.ts, type: 'state', from: NAMES[prev], to: NAMES[r.state], lvl_pct: r.lvl_pct, rise: r.rise }); prev = r.state; }
    }
    curState = prev;
  }
  function tick() {
    const speed = +($('speed').value) || 1;
    for (let i = 0; i < speed; i++) {
      simM += 2 / 60;
      const prev = curState, r = sample(simM, false);
      curState = r.state;
      if (r.state !== prev) on.event({ ts: r.ts, type: 'state', from: NAMES[prev], to: NAMES[r.state], lvl_pct: r.lvl_pct, rise: r.rise });
      on.reading(r);
    }
  }
  function calmBefore(fromM, toM, step) {     // deterministic, no jitter: covers 24 h / 7 d ranges the dense buffer hasn't reached
    const rows = []; let st = 0, since = 0;
    for (let m = fromM; m < toM; m += step) {
      const ts = T0 + m * 60000, lvl = levelAt(m);
      const r = { ts, lvl_cm: lvl, lvl_pct: lvl / devCfg.depthCm * 100, rain: rainAt(m), soil: soilAt(m), temp: tempAt(m), rh: rhAt(m), rssi: null, buf: false };
      r.rise = (levelAt(m) - levelAt(m - step)) / 100 * devCfg.depthCm / step;
      const n = nextState(st, since, r, ts); st = n.state; since = n.clearSince;
      r.state = st;
      rows.push(r);
    }
    return rows;
  }
  function thin(rows, step) {        // keep about one point every `step` minutes
    if (rows.length < 3) return rows.slice();
    const out = [rows[0]]; let last = rows[0].ts;
    for (let i = 1; i < rows.length - 1; i++) if (rows[i].ts - last >= step * 60000) { out.push(rows[i]); last = rows[i].ts; }
    out.push(rows[rows.length - 1]);
    return out;
  }
  return {
    start(h) { on = h; seedPast(); on.status(true); timer = setInterval(tick, 2000); },
    stop() { clearInterval(timer); timer = null; },             // demo-only: used by the "load your own readings" box
    async history(r) {
      const lookback = { '1h': 60, '6h': 360, '24h': 1440, '7d': 10080 }[r];
      const step = { '1h': 1 / 6, '6h': 1, '24h': 5, '7d': 30 }[r];
      const from = simM - lookback;
      const recent = thin(S.filter(p => p.ts >= T0 + Math.max(from, -360) * 60000), step);
      return from >= -360 ? recent : calmBefore(from, -360, step).concat(recent);
    },
    events: async () => [],
    device: async () => null,
    async command(cmd) {                                        // pretend to be the node, so the ack path runs in demo
      setTimeout(() => on.event({ type: 'cmd_ack', cmd: cmd.cmd, mode: cmd.mode, ok: true, ts: Date.now() }), 600);
      return { ok: true };
    },
  };
}

/* ========================================================================
   4. Live source
   ======================================================================== */
function liveSource(devCfg) {
  const q = `dev=${encodeURIComponent(devCfg.dev)}`;
  const ms = o => ({ ...o, ts: o.ts * 1000 });                  // API and stream send seconds
  return {
    start(on) {
      const es = new EventSource('/api/stream');
      const mine = f => e => { const o = JSON.parse(e.data); if (o.dev === devCfg.dev) f(o); };
      es.addEventListener('telemetry', mine(o => on.reading(ms(o))));
      es.addEventListener('event', mine(o => on.event(ms(o))));
      es.addEventListener('status', mine(o => on.status(o.online)));
      es.onerror = () => on.status(null);
      es.onopen = () => on.reconnected?.();
    },
    history: r => fetch(`/api/history?${q}&range=${r}`).then(r2 => r2.json()).then(a => a.map(ms)),
    events: n => fetch(`/api/events?${q}&limit=${n}`).then(r => r.json()).then(a => a.map(ms)),
    async device() {                                              // this node's row from /api/devices, or null
      const d = (await fetch('/api/devices').then(r => r.json())).find(x => x.dev === devCfg.dev);
      if (!d) return null;
      return { ...d, last_seen: d.last_seen && d.last_seen * 1000, latest: d.latest && ms(d.latest) };
    },
    async command(cmd) {
      try {
        const r = await fetch('/api/cmd', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                            body: JSON.stringify({ dev: devCfg.dev, ...cmd }) });
        if (r.status === 503) return { ok: false, error: "Dashboard can't reach the broker" };
        return r.ok ? { ok: true } : { ok: false, error: (await r.json()).error || `HTTP ${r.status}` };
      } catch { return { ok: false, error: "Can't reach the server" }; }
    },
  };
}

const source = CONFIG.live ? liveSource(CONFIG) : demoSource(CONFIG);
async function loadHistory(r) {          // normalise state/state_i to a numeric state on every row
  const rows = await source.history(r);
  for (const row of rows) row.state = toStateIndex(row);
  return rows;
}

/* ========================================================================
   5. Charts: shading plugin, both charts, recolour() for dark mode
   ======================================================================== */
const bands = {
  id: 'bands',
  beforeDatasetsDraw(chart, args, opts) {
    const { ctx, chartArea: a, scales: { x } } = chart; if (!hist.length) return;
    ctx.save(); ctx.globalAlpha = opts.kind === 'rain' ? 0.10 : 0.16;
    let start = null, val = 0;
    const flush = endTs => {
      if (start === null || !val) return;
      const x0 = Math.max(a.left, x.getPixelForValue(start)), x1 = Math.min(a.right, x.getPixelForValue(endTs));
      if (x1 > x0) { ctx.fillStyle = opts.kind === 'rain' ? C.water : (val === 2 ? C.danger : C.watch); ctx.fillRect(x0, a.top, x1 - x0, a.bottom - a.top); }
    };
    for (const r of hist) {
      const v = opts.kind === 'rain' ? (r.rain > 0 ? 1 : 0) : r.state;
      if (v !== val) { flush(r.ts); start = r.ts; val = v; }
    }
    flush(hist[hist.length - 1].ts);
    ctx.restore();
  }
};
const xAxis = () => {
  const long = range === '24h' || range === '7d';
  const stepSize = { '1h': 600000, '6h': 3600000, '24h': 10800000, '7d': 86400000 }[range];
  return { type: 'linear', grid: { color: C.line }, border: { color: C.line },
    ticks: { color: C.muted, maxRotation: 0, includeBounds: false, autoSkip: true, maxTicksLimit: 8, stepSize, callback: v => (long ? fmtD : fmtT).format(v) } };
};
const base = (yOpts, kind) => ({ animation: false, responsive: true, maintainAspectRatio: false, parsing: false, normalized: true,
  interaction: { mode: 'nearest', axis: 'x', intersect: false },
  plugins: { legend: { display: false }, bands: { kind },
    tooltip: { filter: i => i.datasetIndex === 0, callbacks: { title: it => fmtTs.format(it[0].parsed.x), label: it => kind === 'rain' ? `${it.parsed.y.toFixed(2)} cm/min` : `${it.parsed.y.toFixed(1)}% of depth${it.raw.buf ? ' (back-filled)' : ''}` } } },
  scales: { x: xAxis(), y: Object.assign({ grid: { color: C.line }, border: { color: C.line }, ticks: { color: C.muted } }, yOpts) } });
const line = (color, dash) => ({ data: [], borderColor: color, borderWidth: dash ? 1.5 : 2, borderDash: dash ? [6, 4] : [], pointRadius: 0, tension: 0 });
const lvlChart = new Chart($('lvl'), { type: 'line', plugins: [bands],
  data: { datasets: [Object.assign(line(C.water), { pointRadius: c => c.raw && c.raw.buf ? 2.5 : 0, pointBackgroundColor: C.bg, pointBorderColor: C.water }), line(C.watch, true), line(C.danger, true)] },
  options: base({ min: 0, max: 100, ticks: { color: C.muted, callback: v => v + '%' } }, 'state') });
const riseChart = new Chart($('rise'), { type: 'line', plugins: [bands],
  data: { datasets: [line(C.water), line(C.danger, true)] },
  options: base({ suggestedMin: -1, suggestedMax: 4 }, 'rain') });

function recolour() {
  readColours();
  for (const ch of [lvlChart, riseChart]) {
    ch.options.scales.x = xAxis();
    for (const k of ['grid', 'border']) ch.options.scales.y[k].color = C.line;
    ch.options.scales.y.ticks.color = C.muted;
  }
  const d = lvlChart.data.datasets; d[0].borderColor = C.water; d[0].pointBorderColor = C.water; d[0].pointBackgroundColor = C.bg; d[1].borderColor = C.watch; d[2].borderColor = C.danger;
  const e = riseChart.data.datasets; e[0].borderColor = C.water; e[1].borderColor = C.danger;
  render();
}
new MutationObserver(recolour).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', recolour);

/* ========================================================================
   6. Render: render() and the event log
   ======================================================================== */
function renderBanner(r) {
  document.body.dataset.state = r.state;
  const pct = r.lvl_pct.toFixed(0), rise = r.rise;
  $('stateWord').textContent = NAMES[r.state];
  $('stateLine').textContent = r.state === 2
    ? `Water at ${pct}% of drain depth and ${rise >= 0 ? 'rising' : 'falling'} ${Math.abs(rise).toFixed(1)} cm/min. Avoid the underpass.`
    : r.state === 1 ? `Water at ${pct}% and ${rise >= 0 ? 'rising' : 'falling'} ${Math.abs(rise).toFixed(1)} cm/min${r.rain ? ' while raining' : ''}. Be ready to move vehicles.`
    : `Water at ${pct}% of drain depth. No flood risk.`;
  const closed = barrierMode === 'close' || (barrierMode === 'auto' && r.state === 2);
  $('barrierTxt').textContent = `Barrier: ${closed ? 'closed' : 'open'}${barrierMode === 'auto' ? ' (auto)' : ' (manual)'}`;
  $('alarmTxt').textContent = r.state === 0 ? 'Local alarm: off' : silenced ? 'Local alarm: silenced' : r.state === 2 ? 'Local alarm: sounding' : 'Local alarm: beep every 10 s';
  $('sinceTxt').textContent = `${NAMES[r.state]} since ${fmtT.format(stateSince || r.ts)}`;
  $('seen').textContent = `${online === false ? 'Last seen' : 'Last reading'} ${fmtTs.format(r.ts)}`;
  $('rssi').textContent = r.rssi ? `Wi-Fi ${r.rssi} dBm` : 'Wi-Fi –';

  $('kLvl').textContent = r.lvl_cm != null ? `${r.lvl_cm.toFixed(0)} cm` : `${pct}%`;
  $('kLvlS').textContent = `${pct}% of ${CONFIG.depthCm} cm depth`;
  $('kLvlM').style.width = Math.min(100, r.lvl_pct) + '%';
  $('kLvlM').style.background = r.state === 2 ? C.danger : r.state === 1 ? C.watch : C.water;
  $('kRise').textContent = `${sign(rise)} cm/min`;
  $('kRiseS').textContent = rise >= cfg.dangerRise ? 'At Danger rate' : rise >= cfg.watchRise ? 'Rising fast' : rise > 0.2 ? 'Rising slowly' : rise < -0.2 ? 'Falling' : 'Steady';
  $('kRain').textContent = r.rain ? 'Raining' : 'Dry';
  $('kRainS').textContent = r.rain === 2 ? 'Heavy' : r.rain === 1 ? 'Light' : 'No rain on sensor';
  $('kSoil').textContent = r.soil != null ? `${r.soil.toFixed(0)}%` : '–';
  $('kSoilS').textContent = r.soil == null ? 'No reading' : r.soil >= cfg.soilSat ? 'Saturated: earlier Watch' : 'Absorbing rain';
  $('kAir').textContent = r.temp != null ? `${r.temp.toFixed(1)} °C` : '–';
  $('kAirS').textContent = r.rh != null ? `${r.rh.toFixed(0)}% humidity` : '';
}
function renderCharts() {
  if (!hist.length) return;
  const xmax = hist[hist.length - 1].ts, xmin = xmax - RANGE_MS[range];
  for (const ch of [lvlChart, riseChart]) { ch.options.scales.x = xAxis(); ch.options.scales.x.min = xmin; ch.options.scales.x.max = xmax; }
  lvlChart.data.datasets[0].data = hist.map(p => ({ x: p.ts, y: p.lvl_pct, buf: p.buf }));
  lvlChart.data.datasets[1].data = [{ x: xmin, y: cfg.watchPct }, { x: xmax, y: cfg.watchPct }];
  lvlChart.data.datasets[2].data = [{ x: xmin, y: cfg.dangerPct }, { x: xmax, y: cfg.dangerPct }];
  riseChart.data.datasets[0].data = hist.map(p => ({ x: p.ts, y: p.rise }));
  riseChart.data.datasets[1].data = [{ x: xmin, y: cfg.dangerRise }, { x: xmax, y: cfg.dangerRise }];
  lvlChart.update('none'); riseChart.update('none');
}
function logLabel(ev) {
  if (ev.type === 'state') {
    const idx = typeof ev.to === 'number' ? ev.to : STATE_IDX[ev.to];
    return { kind: idx, tagText: NAMES[idx] ?? 'State', text: `${dispState(ev.from)} → ${dispState(ev.to)}`, lvl: ev.lvl_pct, rise: ev.rise };
  }
  if (ev.type === 'offline') return { kind: 'x', tagText: 'Node', text: 'Node offline', lvl: null, rise: null };
  if (ev.type === 'online') return { kind: 'x', tagText: 'Node', text: 'Node online', lvl: null, rise: null };
  if (ev.type === 'cmd') return { kind: 'x', tagText: 'Command', text: `Command: ${ev.cmd}`, lvl: null, rise: null };
  if (ev.type === 'cmd_ack') return ev.ok
    ? { kind: 'x', tagText: 'Node', text: `Node confirmed: ${ev.cmd}`, lvl: null, rise: null }
    : { kind: 'x', tagText: 'Node', text: `Node refused: ${ev.cmd}${ev.detail ? ', ' + ev.detail : ''}`, lvl: null, rise: null };
  return { kind: 'x', tagText: 'Event', text: ev.type, lvl: null, rise: null };
}
function renderLog() {
  const body = $('log'); body.textContent = '';
  for (const ev of E.slice(0, 50)) {
    const tr = document.createElement('tr');
    const td = (txt, cls) => { const c = document.createElement('td'); if (cls) c.className = cls; c.textContent = txt; tr.appendChild(c); return c; };
    td(fmtT.format(ev.ts), 't');
    const c = td('', '');
    const info = logLabel(ev);
    const tag = document.createElement('span');
    tag.className = 'tag ' + (info.kind === 2 ? 'd' : info.kind === 1 ? 'w' : info.kind === 0 ? '' : 'x');
    tag.textContent = info.tagText;
    c.appendChild(tag); c.append(' ' + info.text);
    td(info.lvl != null ? info.lvl.toFixed(0) + '%' : '–', 'n hide-sm');
    td(info.rise != null ? sign(info.rise) : '–', 'n hide-sm');
    body.appendChild(tr);
  }
}
function render() {
  if (S.length) renderBanner(S[S.length - 1]);
  renderCharts();
  renderLog();
}

/* ========================================================================
   7. Controls
   ======================================================================== */
function setControlsEnabled(enabled) {
  for (const el of document.querySelectorAll('#silence,#test,[data-b],#thForm button[type=submit]'))
    el.disabled = !enabled || (pending ? pending.els.includes(el) : false);
  if (!enabled) say('ctlStatus', online === false ? 'The node is offline.' : 'Reconnecting to server…');
}
function setOnline(isOnline) {
  online = isOnline;
  document.querySelector('.kpis').style.opacity = isOnline === false ? '.5' : '';
  $('onDot').style.background = isOnline === false ? C.danger : isOnline === null ? C.watch : C.ok;
  $('onTxt').textContent = isOnline === false ? `${CONFIG.dev} offline` : isOnline === null ? 'Reconnecting to server…' : `${CONFIG.dev} online`;
  setControlsEnabled(isOnline === true);
}
async function runCommand(cmd, label, els, extra) {
  if (!online) { say('ctlStatus', `${label}: the node is offline.`); return; }
  if (pending) { say('ctlStatus', 'Wait for the previous command to finish.'); return; }
  for (const el of els) el.disabled = true;
  say('ctlStatus', `${label}: sent, waiting for the node.`);
  const mine = pending = { cmd: cmd.cmd, label, els, extra };    // set before sending: the ack can beat the HTTP response
  const res = await source.command(cmd);
  if (pending !== mine) return;                                  // the ack already arrived and settled it
  if (!res.ok) { pending = null; for (const el of els) el.disabled = false; say('ctlStatus', `${label}: ${res.error}`); return; }
  mine.timer = setTimeout(() => {
    if (pending === mine) { for (const el of els) el.disabled = false; say('ctlStatus', `${label}: no reply from the node.`); pending = null; }
  }, 10000);
}
function settleCommand(ev) {
  const matched = !!(pending && pending.cmd === ev.cmd);
  if (matched) clearTimeout(pending.timer);
  if (ev.ok && ev.cmd === 'silence') silenced = true;
  if (ev.ok && ev.cmd === 'barrier' && matched) {
    barrierMode = pending.extra;
    for (const o of document.querySelectorAll('[data-b]')) o.setAttribute('aria-pressed', o.dataset.b === barrierMode ? 'true' : 'false');
  }
  if (ev.ok && ev.cmd === 'set_thresholds' && matched) applyThr(pending.extra);
  if (matched) {
    for (const el of pending.els) el.disabled = false;
    say('ctlStatus', ev.ok ? `${pending.label}: done.` : `${pending.label}: node refused: ${ev.cmd}${ev.detail ? ', ' + ev.detail : ''}.`);
    pending = null;
  }
}
$('silence').addEventListener('click', () => runCommand({ cmd: 'silence' }, 'Silence buzzer', [$('silence')]));
$('test').addEventListener('click', () => runCommand({ cmd: 'test_alarm' }, 'Test alarm', [$('test')]));
for (const b of document.querySelectorAll('[data-b]')) b.addEventListener('click', () =>
  runCommand({ cmd: 'barrier', mode: b.dataset.b }, `Barrier: ${b.dataset.b}`, [...document.querySelectorAll('[data-b]')], b.dataset.b));
for (const b of document.querySelectorAll('[data-r]')) b.addEventListener('click', () => {
  for (const o of document.querySelectorAll('[data-r]')) o.setAttribute('aria-pressed', o === b ? 'true' : 'false');
  setRange(b.dataset.r);
});
const fillTh = () => { $('tWp').value = cfg.watchPct; $('tDp').value = cfg.dangerPct; $('tWr').value = cfg.watchRise; $('tDr').value = cfg.dangerRise; };
function applyThr(t) {            // t uses the API's keys: watch_pct, danger_pct, watch_rise, danger_rise
  cfg.watchPct = t.watch_pct; cfg.dangerPct = t.danger_pct; cfg.watchRise = t.watch_rise; cfg.dangerRise = t.danger_rise;
  cfg.watchRiseWet = +(t.watch_rise / 2).toFixed(2);
  fillTh(); render();
}
$('thForm').addEventListener('submit', e => {
  e.preventDefault();
  const n = { watch_pct: +$('tWp').value, danger_pct: +$('tDp').value, watch_rise: +$('tWr').value, danger_rise: +$('tDr').value };
  if (Object.values(n).some(v => !isFinite(v) || v <= 0)) { say('ctlStatus', 'Thresholds must be positive numbers.'); return; }
  if (n.watch_pct >= n.danger_pct) { say('ctlStatus', 'Watch level must be below Danger level.'); return; }
  if (n.watch_rise >= n.danger_rise) { say('ctlStatus', 'Watch rise must be below Danger rise.'); return; }
  runCommand({ cmd: 'set_thresholds', ...n }, 'Thresholds saved', [$('thForm').querySelector('button[type=submit]')], n);
});
$('speed').addEventListener('change', () => say('ctlStatus', `Demo speed ${$('speed').value}×: each 2 s shows ${2 * $('speed').value} s of the storm.`));
$('loadBtn').addEventListener('click', () => {
  let arr;
  try { arr = JSON.parse($('paste').value); } catch { say('pasteStatus', 'That is not valid JSON.'); return; }
  if (!Array.isArray(arr) || !arr.length) { say('pasteStatus', 'Expected a non-empty JSON array.'); return; }
  const rows = [];
  for (const o of arr) {
    const ts = typeof o.ts === 'number' ? (o.ts < 1e12 ? o.ts * 1000 : o.ts) : Date.parse(o.ts);
    const lp = Number(o.lvl_pct);
    if (!isFinite(ts) || !isFinite(lp)) continue;
    rows.push({ ts, lvl_pct: lp, lvl_cm: isFinite(+o.lvl_cm) ? +o.lvl_cm : lp / 100 * CONFIG.depthCm, rise: isFinite(+o.rise) ? +o.rise : 0, rain: +o.rain || 0,
      soil: isFinite(+o.soil) ? +o.soil : null, temp: isFinite(+o.temp) ? +o.temp : null, rh: isFinite(+o.rh) ? +o.rh : null, rssi: null, buf: !!o.buf });
  }
  if (!rows.length) { say('pasteStatus', 'No rows had a valid ts and lvl_pct.'); return; }
  source.stop?.();
  rows.sort((a, b) => a.ts - b.ts);
  S.length = 0; E.length = 0; curState = 0; clearSince = 0; stateSince = 0;
  for (const r of rows) { r.state = evaluate(r, r.ts); curState = r.state; S.push(r); }
  hist = S.slice();
  range = (rows[rows.length - 1].ts - rows[0].ts) > RANGE_MS['6h'] ? '24h' : '6h';
  for (const o of document.querySelectorAll('[data-r]')) o.setAttribute('aria-pressed', o.dataset.r === range ? 'true' : 'false');
  say('pasteStatus', `Loaded ${rows.length} readings. The demo has stopped.`);
  render();
});

/* ========================================================================
   8. Start-up
   ======================================================================== */
const handlers = {
  reading(r) {
    if (r.buf) { scheduleReload(); return; }
    r.state = toStateIndex(r);
    if (r.state !== curState) { curState = r.state; stateSince = r.ts; silenced = false; }
    S.push(r);
    while (S.length > 1 && r.ts - S[0].ts > 7 * 86400000) S.shift();
    if (range === '1h') {
      hist.push(r);
      const xmin = r.ts - RANGE_MS['1h'];
      while (hist.length && hist[0].ts < xmin) hist.shift();
    }
    render();
  },
  event(ev) {
    E.unshift(ev);
    if (ev.type === 'cmd_ack') settleCommand(ev);
    render();
  },
  status(isOnline) { setOnline(isOnline); render(); },
  reconnected() { if (everConnected) reloadAll(); everConnected = true; },
};
function scheduleReload() { clearTimeout(bufTimer); bufTimer = setTimeout(() => { bufTimer = null; reloadAll(); }, 3000); }
async function loadDevice() {        // live only: the node's row from /api/devices (demo has none)
  const d = await source.device();
  if (!d) return false;
  setOnline(d.online);
  if (d.thresholds) applyThr(d.thresholds);
  if (d.latest) {
    d.latest.state = toStateIndex(d.latest);
    if (!S.length || d.latest.ts > S[S.length - 1].ts) { curState = d.latest.state; stateSince = stateSince || d.latest.ts; S.push(d.latest); }
  } else if (!S.length) {
    $('stateLine').textContent = `No readings from ${CONFIG.dev} yet.`;
  }
  return true;
}
async function reloadAll() {
  await loadDevice();
  hist = await loadHistory(range);
  const evs = await source.events(50);
  E.length = 0; E.push(...evs);
  render();
}
function setRange(r) {
  range = r;
  clearInterval(rangeTimer); rangeTimer = null;
  if (range !== '1h') rangeTimer = setInterval(async () => { hist = await loadHistory(range); render(); }, 60000);
  loadHistory(range).then(h => { hist = h; render(); });
}

function applyConfig() {
  document.body.dataset.mode = CONFIG.live ? 'live' : 'demo';
  $('siteTxt').textContent = CONFIG.site + ' · depth ' + CONFIG.depthCm + ' cm';
  $('devTxt').textContent = CONFIG.dev;
  fillTh();
}
async function demoStartup() {
  source.start(handlers);           // seeds S/E for the last 6 h, then starts ticking
  hist = await loadHistory(range);
  render();
}
async function liveStartup() {
  try {
    if (!await loadDevice()) { setOnline(false); $('stateLine').textContent = `No data from ${CONFIG.dev} yet.`; }
  } catch { setOnline(null); }
  hist = await loadHistory(range);
  E.push(...(await source.events(50)));
  render();
  source.start(handlers);
}

applyConfig();
if (CONFIG.live) liveStartup(); else demoStartup();
}
