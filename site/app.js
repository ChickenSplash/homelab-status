// Homelab status page. Reads /api/live.json every few seconds and /api/history.json every minute.
// Everything is built with the DOM or SVG attributes: no inline styles or scripts (strict CSP).
'use strict';

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch]);
const KiB = 1024, MiB = KiB * 1024, GiB = MiB * 1024;

// ---------------------------------------------------------------- formatting
const rate = (b) => (b < MiB ? `${Math.round(b / KiB)} KiB/s` : `${(b / MiB).toFixed(1)} MiB/s`);
const rateShort = (b) => (b < 512 ? '0' : b < MiB ? `${Math.round(b / KiB)}K` : `${(b / MiB).toFixed(1)}M`);
const gib = (b, d = 1) => (b / GiB).toFixed(d);
const mib = (b) => `${Math.round(b / MiB)}M`;
function duration(sec) {
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
}
// Log scale for network: 1 KiB/s .. 100 MiB/s
const segFrac = (b) => Math.max(0, Math.min(1, Math.log10(Math.max(b / KiB, 1)) / 5));
const num = (v) => (v == null ? 0 : v);

// ---------------------------------------------------------------- gauges
const pt = (deg, r) => [100 + r * Math.cos((deg * Math.PI) / 180), 100 + r * Math.sin((deg * Math.PI) / 180)];
const arc = (from, to, r) => {
  const [x1, y1] = pt(180 + from * 1.8, r), [x2, y2] = pt(180 + to * 1.8, r);
  return `M${x1},${y1}A${r},${r} 0 0 1 ${x2},${y2}`;
};
// Usage gauges run green to red. The disk gauge is a fuel gauge for free space: E (red) to F (green).
function gaugeSvg(id, fuel = false) {
  const zones = fuel
    ? [[0, 15, '#e5484d'], [15, 40, '#e8b020'], [40, 100, '#2fbf5b']]
    : [[0, 60, '#2fbf5b'], [60, 85, '#e8b020'], [85, 100, '#e5484d']];
  const [lo, hi] = fuel ? [['E', 'red'], ['F', 'green']] : [['0', ''], ['100', '']];
  let ticks = '';
  for (let v = 0; v <= 100; v += 10) {
    const major = v % 50 === 0, d = 180 + v * 1.8, [x1, y1] = pt(d, 72), [x2, y2] = pt(d, major ? 62 : 66);
    ticks += `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="${major ? '#e3e7ec' : '#8d96a1'}" stroke-width="${major ? 2 : 1}" stroke-linecap="round"/>`;
  }
  return `<svg viewBox="0 0 200 124" aria-hidden="true">
    <defs>
      <radialGradient id="face-${id}" cx="50%" cy="100%" r="100%"><stop offset="0" stop-color="#22262c"/><stop offset="1" stop-color="#121519"/></radialGradient>
      <linearGradient id="glass-${id}" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#fff" stop-opacity=".09"/><stop offset=".6" stop-color="#fff" stop-opacity="0"/></linearGradient>
      <radialGradient id="hub-${id}" cx="35%" cy="30%" r="70%"><stop offset="0" stop-color="#9aa2ad"/><stop offset="1" stop-color="#3b4149"/></radialGradient>
      <filter id="shadow-${id}" x="-50%" y="-50%" width="200%" height="200%"><feDropShadow dx="1.5" dy="2" stdDeviation="1.2" flood-color="#000" flood-opacity=".6"/></filter>
    </defs>
    <path d="M4,100 A96,96 0 0 1 196,100 Z" fill="url(#face-${id})" stroke="#4a5059" stroke-width="1.5"/>
    <path d="${arc(0, 100, 84)}" stroke="#0b0d10" stroke-width="14" fill="none"/>
    ${zones.map(([a, b, col]) => `<path d="${arc(a, b, 84)}" stroke="${col}" stroke-width="9" fill="none"/>`).join('')}
    ${ticks}
    <g class="needle" id="${id}" filter="url(#shadow-${id})" transform="rotate(-90 100 100)">
      <path d="M97.4,104 L100,28 L102.6,104 Z" fill="#ff4d3a"/>
      <path d="M98,100 L100,114 L102,100 Z" fill="#7a2219"/>
    </g>
    <circle cx="100" cy="100" r="7.5" fill="url(#hub-${id})" stroke="#15181c" stroke-width="1.5"/>
    <circle cx="100" cy="100" r="2" fill="#15181c"/>
    <path d="M4,100 A96,96 0 0 1 196,100 Z" fill="url(#glass-${id})"/>
    <text x="16" y="118" class="end ${lo[1]}">${lo[0]}</text>
    <text x="184" y="118" class="end ${hi[1]}">${hi[0]}</text>
  </svg>`;
}
$('panel').innerHTML = [['cpu', 'CPU'], ['ram', 'RAM'], ['disk', 'DISK FREE']].map(([k, cap]) => `
  <div class="gauge">${gaugeSvg('n-' + k, k === 'disk')}<div class="cap">${cap}</div><div class="readout" id="r-${k}">…</div></div>`).join('');
// CSSOM, not a style attribute, so the CSP allows it
const setNeedle = (k, pct) => { $('n-' + k).style.transform = `rotate(${-90 + Math.max(0, Math.min(100, pct)) * 1.8}deg)`; };
['cpu', 'ram', 'disk'].forEach((k) => { $('n-' + k).removeAttribute('transform'); setNeedle(k, 0); });

// ---------------------------------------------------------------- network unit
const SEGS = 32;
['in', 'out'].forEach((d) => { $('seg-' + d).innerHTML = '<span class="seg"></span>'.repeat(SEGS); });
const peaks = { in: 0, out: 0 };
function meter(d, bytes) {
  const lit = Math.round(segFrac(bytes) * SEGS);
  peaks[d] = Math.max(lit, peaks[d] - 1);
  $('seg-' + d).querySelectorAll('.seg').forEach((el, i) => {
    el.classList.toggle('on', i < lit);
    el.classList.toggle('peak', i === peaks[d] - 1 && peaks[d] > lit);
  });
  $('r-' + d).textContent = rate(bytes);
}
function scope(inv, outv) {
  const step = 300 / (inv.length - 1), h = (b) => segFrac(b) * 46;
  const path = (vals, dir) => vals.map((v, i) => `${i ? 'L' : 'M'}${(i * step).toFixed(1)},${(50 - dir * h(v)).toFixed(1)}`).join('');
  const top = path(inv, 1), bot = path(outv, -1);
  let grid = '';
  for (let x = 0; x <= 300; x += 30) grid += `<line x1="${x}" y1="0" x2="${x}" y2="100" stroke="#0f2a0f"/>`;
  for (let y = 10; y < 100; y += 20) grid += `<line x1="0" y1="${y}" x2="300" y2="${y}" stroke="#0f2a0f"/>`;
  $('scope').innerHTML = `${grid}<line x1="0" y1="50" x2="300" y2="50" stroke="#1f4a1f"/>
    <path d="${top}L300,50L0,50Z" fill="#4aa8ff" fill-opacity=".18"/>
    <path d="${bot}L300,50L0,50Z" fill="#ffb020" fill-opacity=".16"/>
    <path d="${top}" fill="none" stroke="#6cbcff" stroke-width="1.5" vector-effect="non-scaling-stroke"/>
    <path d="${bot}" fill="none" stroke="#ffc04d" stroke-width="1.5" vector-effect="non-scaling-stroke"/>`;
}

// ---------------------------------------------------------------- rack
let live = null, history = null, rackKey = '';
const rack = $('rack');
const LIGHT = { running: 'green', restarting: 'amber blink', paused: 'amber', created: 'amber', exited: 'red', dead: 'red', removing: 'amber blink' };
function light(c) {
  if (c.state === 'running' && c.health === 'unhealthy') return 'amber';
  if (c.state === 'running' && c.health === 'starting') return 'amber blink';
  return LIGHT[c.state] || 'amber';
}

function buildRack(containers) {
  const open = new Set([...rack.querySelectorAll('.unit.open')].map((u) => u.dataset.name));
  let last = null, html = '';
  containers.forEach((c, i) => {
    if (last !== null && last !== c.project) html += '<div class="unit blank"></div>';
    last = c.project;
    html += `<div class="unit" id="u-${i}" data-i="${i}" data-name="${esc(c.name)}" tabindex="0" role="button" aria-expanded="false">
      <span class="leds"><span class="led pwr"></span><span class="led act"></span></span>
      <span class="tape">${esc(c.name)}</span>
      <span class="proj">${c.url ? `<a href="https://${esc(c.url)}" rel="noopener">${esc(c.url)}</a>` : esc(c.project)}</span>
      <span class="lcd net"></span>
      <span class="lcd vis${c.url ? '' : ' none'}"></span>
      <span class="lcd cpu"></span>
    </div>
    <div class="drawer" id="d-${i}"><div class="tray"></div></div>`;
  });
  rack.innerHTML = html;
  // A slightly crooked label-maker strip on each unit, stable per name
  rack.querySelectorAll('.unit[data-i]').forEach((u) => {
    let h = 0;
    for (const ch of u.dataset.name) h = (h * 31 + ch.charCodeAt(0)) | 0;
    u.querySelector('.tape').style.setProperty('--tilt', `${((Math.abs(h) % 25) / 10 - 1.2).toFixed(2)}deg`);
    if (open.has(u.dataset.name)) toggle(u, true);
  });
}

function updateRack(containers, hasVisitors) {
  const key = containers.map((c) => `${c.name}|${c.project}|${c.url}`).join(',');
  if (key !== rackKey) { buildRack(containers); rackKey = key; }
  $('rackwrap').classList.toggle('novis', !hasVisitors);
  containers.forEach((c, i) => {
    const u = $('u-' + i);
    const running = c.state === 'running';
    const lightCls = light(c);
    u.className = `unit ${lightCls.split(' ')[0]}${u.classList.contains('open') ? ' open' : ''}`;
    u.querySelector('.led.pwr').className = `led pwr ${lightCls}`;
    const act = u.querySelector('.led.act');
    const traffic = c.netIn + c.netOut;
    act.classList.toggle('off', !running || traffic < 64);
    act.style.setProperty('--rate', `${Math.max(0.1, 1.4 - segFrac(traffic) * 0.3).toFixed(2)}s`);
    u.querySelector('.lcd.net').innerHTML = running
      ? `<span class="i">↓${rateShort(c.netIn)}</span> <span class="o">↑${rateShort(c.netOut)}</span>` : '—';
    if (hasVisitors && c.url) u.querySelector('.lcd.vis').textContent = visitorsText(c.visitors ?? 0);
    u.querySelector('.lcd.cpu').textContent = running
      ? `${c.cpu.toFixed(1)}% ${mib(c.mem)}`
      : c.state.toUpperCase();
    u.title = `${c.name} · ${c.status}${c.health ? ` · ${c.health}` : ''}`;
    if (u.classList.contains('open')) refreshDrawer(u);
  });
}

// ---------------------------------------------------------------- drawers (24 h)
const W = 300, H = 84;
const peakOf = (arr) => Math.max(...arr.map(num), 0);
function line(vals, max, pad = 2) {
  const step = W / Math.max(1, vals.length - 1);
  return vals.map((v, i) => `${i ? 'L' : 'M'}${(i * step).toFixed(1)},${(H - pad - (num(v) / max) * (H - pad * 2)).toFixed(1)}`).join('');
}
function cpuChart(vals) {
  const max = Math.max(1, peakOf(vals) * 1.15);
  const d = line(vals, max);
  return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"><path d="${d}L${W},${H}L0,${H}Z" fill="#6dff7f" fill-opacity=".15"/>
    <path d="${d}" fill="none" stroke="#6dff7f" stroke-width="1.5" vector-effect="non-scaling-stroke"/></svg>`;
}
function netChart(inv, outv) {
  const max = Math.max(1, peakOf(inv), peakOf(outv)), half = H / 2, step = W / Math.max(1, inv.length - 1);
  // square-root scale keeps quiet hours visible next to bursts
  const p = (vals, dir) => vals.map((v, i) => `${i ? 'L' : 'M'}${(i * step).toFixed(1)},${(half - dir * Math.sqrt(num(v) / max) * (half - 2)).toFixed(1)}`).join('');
  return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
    <line x1="0" y1="${half}" x2="${W}" y2="${half}" stroke="#1f4a1f" vector-effect="non-scaling-stroke"/>
    <path d="${p(inv, 1)}L${W},${half}L0,${half}Z" fill="#4aa8ff" fill-opacity=".25"/>
    <path d="${p(outv, -1)}L${W},${half}L0,${half}Z" fill="#ffb020" fill-opacity=".25"/>
    <path d="${p(inv, 1)}" fill="none" stroke="#6cbcff" stroke-width="1.2" vector-effect="non-scaling-stroke"/>
    <path d="${p(outv, -1)}" fill="none" stroke="#ffc04d" stroke-width="1.2" vector-effect="non-scaling-stroke"/></svg>`;
}
const visitorsText = (n) => `${n.toLocaleString('en-GB')} visitor${n === 1 ? '' : 's'}`;
function barChart(vals) {
  const max = Math.max(1, peakOf(vals)), bw = W / vals.length;
  return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">${vals.map((v, i) => {
    const h = (num(v) / max) * (H - 6);
    return `<rect x="${(i * bw + 1.5).toFixed(1)}" y="${(H - h).toFixed(1)}" width="${Math.max(0.5, bw - 3).toFixed(1)}" height="${h.toFixed(1)}" fill="#ffb020" fill-opacity=".8"/>`;
  }).join('')}</svg>`;
}
function axisFor(points) {
  const hours = Math.round((points * (history?.bucketSeconds ?? 600)) / 3600);
  const ago = hours >= 1 ? `${hours} h ago` : `${Math.round((points * (history?.bucketSeconds ?? 600)) / 60)} min ago`;
  return `<div class="axis"><span>${ago}</span>${hours >= 4 ? `<span>${Math.round(hours / 2)} h</span>` : ''}<span>now</span></div>`;
}
function drawerHtml(c) {
  const h = history?.containers?.[c.name];
  if (!h || h.cpu.filter((v) => v != null).length < 3) {
    return '<div class="chart"><div class="note">history is still being collected<br>charts fill in over the first half hour, one point every 10 minutes</div></div>';
  }
  const bucket = history.bucketSeconds;
  const total = (a) => gib(a.reduce((s, v) => s + num(v), 0) * bucket, 2);
  const axis = axisFor(h.cpu.length);
  let vis;
  const vh = history?.visitors;
  if (!c.url) vis = '<h4>VISITORS</h4><div class="note">not public<br>reached only from inside the homelab</div>';
  else if (!vh) vis = '<h4>VISITORS</h4><div class="note">visitor counting<br>not set up yet</div>';
  else {
    const bars = (vh.hosts[c.url] || new Array(vh.days).fill(0)).slice();
    bars[bars.length - 1] = c.visitors ?? bars[bars.length - 1]; // today, live
    vis = `<h4>VISITORS / DAY<span>${(c.visitors ?? 0).toLocaleString('en-GB')} today</span></h4>${barChart(bars)}<div class="axis"><span>${vh.days} days ago</span><span>${Math.round(vh.days / 2)} d</span><span>today</span></div>`;
  }
  return `
    <div class="chart"><h4>CPU<span>peak ${peakOf(h.cpu).toFixed(1)}%</span></h4>${cpuChart(h.cpu)}${axis}</div>
    <div class="chart"><h4>NETWORK<span><span class="i">↓${total(h.in)}</span> <span class="o">↑${total(h.out)}</span> GiB</span></h4>${netChart(h.in, h.out)}${axis}</div>
    <div class="chart">${vis}</div>`;
}
function refreshDrawer(u) {
  const c = live?.containers?.[u.dataset.i];
  if (c) $('d-' + u.dataset.i).firstElementChild.innerHTML = drawerHtml(c);
}
function toggle(u, force) {
  const d = $('d-' + u.dataset.i);
  const open = force ?? !d.classList.contains('open');
  if (open) refreshDrawer(u);
  d.classList.toggle('open', open);
  u.classList.toggle('open', open);
  u.setAttribute('aria-expanded', String(open));
}
rack.addEventListener('click', (e) => {
  if (e.target.closest('a')) return;
  const u = e.target.closest('.unit[data-i]');
  if (u) toggle(u);
});
rack.addEventListener('keydown', (e) => {
  const u = e.target.closest('.unit[data-i]');
  if (u && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); toggle(u); }
});

// ---------------------------------------------------------------- render + polling
function render() {
  if (!live) return;
  const h = live.host;
  setNeedle('cpu', h.cpu);
  setNeedle('ram', (h.ram.used / h.ram.total) * 100);
  setNeedle('disk', (h.disk.free / h.disk.total) * 100);
  $('r-cpu').textContent = `${h.cpu.toFixed(0)}%`;
  $('r-ram').textContent = `${gib(h.ram.used)} / ${gib(h.ram.total)} GiB`;
  $('r-disk').textContent = `${Math.round(h.disk.free / GiB)} GiB free`;

  meter('in', h.net.in);
  meter('out', h.net.out);
  scope(live.live.in, live.live.out);
  $('today').innerHTML = `today <span class="i">↓</span><b>${gib(live.today.in, 2)}</b> <span class="o">↑</span><b>${gib(live.today.out, 2)}</b> GiB`;
  const vis = live.visitors;
  if (vis) {
    const sites = Object.values(vis.hosts).filter((n) => n > 0).length;
    $('vis').textContent = vis.today.toLocaleString('en-GB');
    $('vis').classList.remove('dim');
    $('vismeta').innerHTML = `across <b>${sites}</b> site${sites === 1 ? '' : 's'} · IP + browser`;
  } else {
    $('vis').textContent = '----';
    $('vis').classList.add('dim');
    $('vismeta').innerHTML = '<span class="note">visitor counting not set up yet</span>';
  }

  const running = live.containers.filter((c) => c.state === 'running').length;
  const sub = $('sub');
  const age = Date.now() / 1000 - live.generated;
  const stale = age > Math.max(15, live.interval * 5);
  sub.classList.toggle('stale', stale);
  sub.innerHTML = stale
    ? `no fresh data for <b>${duration(age)}</b> · the collector may be down`
    : `<b>${running}/${live.containers.length}</b> running · up <b>${duration(h.uptime)}</b> · load <b>${h.load.map((v) => v.toFixed(2)).join(' ')}</b>${live.dockerOk ? '' : ' · <b>docker unreachable</b>'}`;
  updateRack(live.containers, !!vis);
}

async function getJson(url) {
  const r = await fetch(url, { cache: 'no-store' });
  if (!r.ok) throw new Error(`${url}: ${r.status}`);
  return r.json();
}
async function pollLive() {
  try { live = await getJson('/api/live.json'); } catch { /* keep the last data; the stale line says so */ }
  render();
  setTimeout(pollLive, (live?.interval ?? 3) * 1000);
}
async function pollHistory() {
  try { history = await getJson('/api/history.json'); } catch { /* not written yet */ }
  setTimeout(pollHistory, 60000);
}
pollHistory();
pollLive();
