{
/* ========================================================================
   1. Config and shared state
   ======================================================================== */
const CONFIG = Object.assign({ dev: 'dw-node-01', site: 'DrainWatch', depthCm: 4 }, window.DW_CONFIG || {});
const NAMES = ['Normal', 'Watch', 'Danger'];
const STATE_IDX = { NORMAL: 0, WATCH: 1, DANGER: 2 };
// defaults match struct Config in DrainWatch.ino; rise is in cm/s everywhere (node, database, API, page)
const cfg = { watchPct: 50, dangerPct: 80, watchRise: 0.0083, dangerRise: 0.5, soilSat: 80 };
const $ = id => document.getElementById(id);
const fmtT = new Intl.DateTimeFormat('en-MY', { hour: '2-digit', minute: '2-digit', hour12: false });
const fmtTs = new Intl.DateTimeFormat('en-MY', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
const fmtD = new Intl.DateTimeFormat('en-MY', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false });
const RANGE_MS = { '1h': 3600e3, '6h': 21600e3, '24h': 86400e3, '7d': 604800e3 };

// Time to Danger is shown only above this rise: in still water the sensor's own noise is about 0.013 cm/s
const ETA_MIN_RISE = 0.03;

const S = [];                 // readings received so far: the latest one drives the banner and KPIs
let hist = [];                 // chart data for the currently selected range
const E = [];                  // event log, newest first
let range = '1h';
let summary = null;           // warning counts for the selected range, from /api/summary
let sumTimer = null;          // reloads them shortly after a state change
let curState = 0, stateSince = 0;
let silenced = false, barrierMode = 'auto';
let online = true;
let pending = null;             // { cmd, label, els, extra, timer } for the control awaiting a cmd_ack
let bufTimer = null;            // debounce for replayed (buf) readings
let rangeTimer = null;          // periodic reload for ranges longer than 1 h
let everConnected = false;      // so the first stream open doesn't trigger a reload

const sign = v => (v >= 0 ? '+' : '−') + Math.abs(v).toFixed(4);      // rise in cm/s
const say = (id, msg) => { $(id).textContent = msg; };
const dispState = s => typeof s === 'number' ? NAMES[s] : (NAMES[STATE_IDX[s]] ?? s);
function toStateIndex(r) {
  if (typeof r.state === 'number') return r.state;
  if (typeof r.state_i === 'number') return r.state_i;
  if (typeof r.state === 'string') return STATE_IDX[r.state] ?? 0;
  return 0;
}

/* Seconds until the water reaches the Danger level if it keeps rising at the present rate, or null.
   Given only in Watch: in Normal the node has decided there is no warning. */
function etaDanger(r) {
  if (r.state !== 1 || r.rise < ETA_MIN_RISE) return null;
  return Math.max(0, (cfg.dangerPct - r.lvl_pct) / 100 * CONFIG.depthCm / r.rise);
}
const fmtEta = s => s < 90 ? `${Math.max(1, Math.round(s))} s` : `${Math.round(s / 60)} min`;

/* Why the node is in Watch or Danger: its own rules (evaluateState in the firmware) applied to its reading.
   If none of them holds any more, the node is waiting 2 s before it steps down. */
function reasonFor(r) {
  if (r.state === 0) return '';
  const why = [];
  if (r.state === 2) {
    if (r.lvl_pct >= cfg.dangerPct) why.push(`water is at or above the Danger level (${cfg.dangerPct}%)`);
    if (r.rise >= cfg.dangerRise) why.push(`water is rising at ${cfg.dangerRise} cm/s or faster`);
  } else if (r.lvl_pct >= cfg.watchPct) {
    why.push(`water is at or above the Watch level (${cfg.watchPct}%)`);
  } else if (r.rain) {
    const wet = r.soil != null && r.soil >= cfg.soilSat;
    const limit = wet ? Math.round(cfg.watchRise * 5000) / 10000 : cfg.watchRise;   // halved on saturated ground
    if (r.rise >= limit) why.push(`raining and water rising at ${limit} cm/s or faster${wet ? ' (lower limit: the ground is saturated)' : ''}`);
  }
  return `Reason: ${why.length ? why.join(', and ') : 'the reading is back below the limit, waiting to confirm'}.`;
}

/* colours resolved from CSS so the canvas follows the theme */
const probe = $('probe');
const css = v => { probe.style.color = `var(${v})`; return getComputedStyle(probe).color; };
let C = {};
const readColours = () => { C = { water: css('--water'), ok: css('--ok'), watch: css('--watch'), danger: css('--danger'), ink: css('--ink'), muted: css('--muted'), line: css('--line'), bg: css('--bg') }; };
readColours();

/* ========================================================================
   2. Live source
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
      es.addEventListener('status', mine(o => on.status(o.online, o.thr)));
      es.onerror = () => on.status(null);
      es.onopen = () => on.reconnected?.();
    },
    history: r => fetch(`/api/history?${q}&range=${r}`).then(r2 => r2.json()).then(a => a.map(ms)),
    async summary(r) {
      const res = await fetch(`/api/summary?${q}&range=${r}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return res.json();
    },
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

const source = liveSource(CONFIG);
async function loadHistory(r) {          // normalise state/state_i to a numeric state on every row
  const rows = await source.history(r);
  for (const row of rows) row.state = toStateIndex(row);
  return rows;
}

/* ========================================================================
   3. Charts: shading plugin, both charts, recolour() for dark mode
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
    tooltip: { filter: i => i.datasetIndex === 0, callbacks: { title: it => fmtTs.format(it[0].parsed.x), label: it => kind === 'rain' ? `${it.parsed.y.toFixed(4)} cm/s` : `${it.parsed.y.toFixed(1)}% of depth${it.raw.buf ? ' (back-filled)' : ''}` } } },
  scales: { x: xAxis(), y: Object.assign({ grid: { color: C.line }, border: { color: C.line }, ticks: { color: C.muted } }, yOpts) } });
const line = (color, dash) => ({ data: [], borderColor: color, borderWidth: dash ? 1.5 : 2, borderDash: dash ? [6, 4] : [], pointRadius: 0, tension: 0 });
const lvlChart = new Chart($('lvl'), { type: 'line', plugins: [bands],
  data: { datasets: [Object.assign(line(C.water), { pointRadius: c => c.raw && c.raw.buf ? 2.5 : 0, pointBackgroundColor: C.bg, pointBorderColor: C.water }), line(C.watch, true), line(C.danger, true)] },
  options: base({ min: 0, max: 100, ticks: { color: C.muted, callback: v => v + '%' } }, 'state') });
// The dashed line is the Watch rise: real rises are about 0.01 cm/s, so a Danger line at 0.5 would flatten them.
// The suggested range keeps the Watch line in view and stops sensor noise from filling the chart.
const riseChart = new Chart($('rise'), { type: 'line', plugins: [bands],
  data: { datasets: [line(C.water), line(C.watch, true)] },
  options: base({ suggestedMin: -0.005, suggestedMax: 0.015 }, 'rain') });

function recolour() {
  readColours();
  for (const ch of [lvlChart, riseChart]) {
    ch.options.scales.x = xAxis();
    for (const k of ['grid', 'border']) ch.options.scales.y[k].color = C.line;
    ch.options.scales.y.ticks.color = C.muted;
  }
  const d = lvlChart.data.datasets; d[0].borderColor = C.water; d[0].pointBorderColor = C.water; d[0].pointBackgroundColor = C.bg; d[1].borderColor = C.watch; d[2].borderColor = C.danger;
  const e = riseChart.data.datasets; e[0].borderColor = C.water; e[1].borderColor = C.watch;
  render();
}
new MutationObserver(recolour).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', recolour);

/* ========================================================================
   4. Render: render() and the event log
   ======================================================================== */
function renderBanner(r) {
  document.body.dataset.state = r.state;
  const pct = r.lvl_pct.toFixed(0), rise = r.rise, eta = etaDanger(r);
  $('stateWord').textContent = NAMES[r.state];
  $('stateLine').textContent = r.state === 2
    ? `Water at ${pct}% of drain depth and ${rise >= 0 ? 'rising' : 'falling'} ${Math.abs(rise).toFixed(4)} cm/s. Avoid the underpass.`
    : r.state === 1 ? `Water at ${pct}% and ${rise >= 0 ? 'rising' : 'falling'} ${Math.abs(rise).toFixed(4)} cm/s${r.rain ? ' while raining' : ''}. ${eta !== null ? `Danger level in about ${fmtEta(eta)}. ` : ''}Be ready to move vehicles.`
    : `Water at ${pct}% of drain depth. ${$('blockBox').hidden ? 'No flood risk.' : 'It is not going down after the rain.'}`;
  const closed = barrierMode === 'close' || (barrierMode === 'auto' && r.state === 2);
  $('stateReason').textContent = reasonFor(r);
  $('stateReason').hidden = r.state === 0;
  $('barrierTxt').textContent = `Barrier: ${closed ? 'closed' : 'open'}${barrierMode === 'auto' ? ' (auto)' : ' (manual)'}`;
  $('alarmTxt').textContent = r.state === 0 ? 'Local alarm: off' : silenced ? 'Local alarm: silenced' : r.state === 2 ? 'Local alarm: beeping fast' : 'Local alarm: beeping once a second';
  $('sinceTxt').textContent = `${NAMES[r.state]} since ${fmtT.format(stateSince || r.ts)}`;
  $('seen').textContent = `${online === false ? 'Last seen' : 'Last reading'} ${fmtTs.format(r.ts)}`;
  $('rssi').textContent = r.rssi ? `Wi-Fi ${r.rssi} dBm` : 'Wi-Fi –';

  $('kLvl').textContent = r.lvl_cm != null ? `${r.lvl_cm.toFixed(1)} cm` : `${pct}%`;
  $('kLvlS').textContent = `${pct}% of ${CONFIG.depthCm} cm depth`;
  $('kLvlM').style.width = Math.min(100, r.lvl_pct) + '%';
  $('kLvlM').style.background = r.state === 2 ? C.danger : r.state === 1 ? C.watch : C.water;
  $('kRise').textContent = sign(rise);
  $('kRise').append(Object.assign(document.createElement('small'), { textContent: ' cm/s' }));
  $('kRiseS').textContent = rise >= cfg.dangerRise ? 'At Danger rate' : rise >= cfg.watchRise ? 'Rising fast' : rise > 0.001 ? 'Rising slowly' : rise < -0.001 ? 'Falling' : 'Steady';
  $('kEta').textContent = r.state === 2 ? 'Now' : eta !== null ? `~${fmtEta(eta)}` : '–';
  $('kEtaS').textContent = r.state === 2 ? 'In Danger' : eta !== null ? 'If it keeps rising like this' : r.state === 1 ? 'Not rising fast enough' : 'No warning';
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
  riseChart.data.datasets[1].data = [{ x: xmin, y: cfg.watchRise }, { x: xmax, y: cfg.watchRise }];
  lvlChart.update('none'); riseChart.update('none');
}
/* The tiles above the level chart: the two peaks come from the chart's own rows, the warnings from the server */
function peak(key) {
  let best = null;
  for (const p of hist) if (!best || key(p) > key(best)) best = p;
  return best;
}
const when = ts => `at ${(range === '7d' ? fmtD : fmtT).format(ts)}`;
function renderSummary() {
  const level = p => p.lvl_max ?? p.lvl_pct;                   // buckets carry their highest reading
  const top = peak(level), fast = peak(p => p.rise);
  $('sLvl').textContent = top ? `${level(top).toFixed(0)}%` : '–';
  $('sLvlS').textContent = top ? `${(level(top) / 100 * CONFIG.depthCm).toFixed(1)} cm, ${when(top.ts)}` : 'No readings';
  $('sRise').textContent = fast ? sign(fast.rise) : '–';
  if (fast) $('sRise').append(Object.assign(document.createElement('small'), { textContent: ' cm/s' }));
  $('sRiseS').textContent = fast ? when(fast.ts) : 'No readings';
  const s = summary;
  $('sWarn').textContent = s ? s.warnings : '–';
  $('sWarnS').textContent = !s ? '–' : !s.warnings ? 'No Watch or Danger' : s.dangers ? `${s.dangers} reached Danger` : 'None reached Danger';
  $('sLead').textContent = s && s.lead_s != null ? `${s.lead_s < 90 ? `${Math.round(s.lead_s)} s` : `${Math.round(s.lead_s / 60)} min`}` : '–';
  $('sLeadS').textContent = !s ? '–' : s.timed ? (s.timed > 1 ? `Watch to Danger, average of ${s.timed}` : 'From Watch to Danger') : s.dangers ? 'Some changes were not received' : 'No Danger in this range';
}
async function loadSummary() {
  const r = range;
  try {
    const s = await source.summary(r);
    if (r === range) { summary = s; renderSummary(); }        // the range may have changed while waiting
  } catch { /* keep the figures already shown */ }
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
  if (ev.type === 'blockage') return ev.on
    ? { kind: 1, tagText: 'Drain', text: 'Possible blockage: water not going down', lvl: ev.lvl_pct, rise: ev.rise }
    : { kind: 0, tagText: 'Drain', text: 'Water going down again', lvl: ev.lvl_pct, rise: ev.rise };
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
  renderSummary();
  renderLog();
}

/* ========================================================================
   5. Controls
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
const setBlocked = on => { $('blockBox').hidden = !on; };
function setBarrier(mode) {
  barrierMode = mode;
  for (const o of document.querySelectorAll('[data-b]')) o.setAttribute('aria-pressed', o.dataset.b === mode ? 'true' : 'false');
}
function settleCommand(ev) {
  const matched = !!(pending && pending.cmd === ev.cmd);
  if (matched) clearTimeout(pending.timer);
  if (ev.ok && ev.cmd === 'silence') silenced = true;
  if (ev.ok && ev.cmd === 'test_alarm') silenced = false;         // the node un-silences itself for the test
  if (ev.ok && ev.cmd === 'barrier' && matched) setBarrier(pending.extra);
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

/* ========================================================================
   6. Start-up
   ======================================================================== */
const handlers = {
  reading(r) {
    if (typeof r.lvl_pct !== 'number' || typeof r.rise !== 'number') return;   // failed level read; ingest rejects it too
    if (r.buf) { scheduleReload(); return; }
    r.state = toStateIndex(r);
    if (r.state !== curState) { curState = r.state; stateSince = r.ts; silenced = false; }
    syncNode(r);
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
    if (ev.type === 'blockage') setBlocked(ev.on);
    // the server may still be storing this change, so ask a moment later
    if (ev.type === 'state') { clearTimeout(sumTimer); sumTimer = setTimeout(loadSummary, 1500); }
    render();
  },
  status(isOnline, thr) { setOnline(isOnline); if (thr) applyThr(thr); else render(); },
  reconnected() { if (everConnected) reloadAll(); everConnected = true; },
};
function syncNode(r) {              // what the node says about itself, if it says anything
  if (['auto', 'open', 'close'].includes(r.bm)) setBarrier(r.bm);
  if (r.sil === 0 || r.sil === 1) silenced = r.sil === 1;
}
function scheduleReload() { clearTimeout(bufTimer); bufTimer = setTimeout(() => { bufTimer = null; reloadAll(); }, 3000); }
async function loadDevice() {        // the node's row from /api/devices; false if the node is unknown
  const d = await source.device();
  if (!d) return false;
  setOnline(d.online);
  setBlocked(d.blocked);
  if (d.thresholds) applyThr(d.thresholds);
  if (d.latest) {
    d.latest.state = toStateIndex(d.latest);
    syncNode(d.latest);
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
  loadSummary();
}
function setRange(r) {
  range = r;
  clearInterval(rangeTimer); rangeTimer = null;
  if (range !== '1h') rangeTimer = setInterval(async () => { hist = await loadHistory(range); render(); }, 60000);
  loadHistory(range).then(h => { hist = h; render(); });
  summary = null;               // don't show the last range's figures under this one
  loadSummary();
}

function applyConfig() {
  $('siteTxt').textContent = CONFIG.site + ' · depth ' + CONFIG.depthCm + ' cm';
  $('devTxt').textContent = CONFIG.dev;
  fillTh();
}
async function liveStartup() {
  try {
    if (!await loadDevice()) { setOnline(false); $('stateLine').textContent = `No data from ${CONFIG.dev} yet.`; }
  } catch { setOnline(null); }
  hist = await loadHistory(range);
  E.push(...(await source.events(50)));
  render();
  source.start(handlers);
  loadSummary();
  setInterval(loadSummary, 60000);          // the range slides even when nothing changes
}

applyConfig();
liveStartup();
}
