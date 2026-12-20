// Fake data for the style mock-ups. Nothing in here is read from the homelab.
// The real collector will publish the same shape as JSON.
(() => {
  let seed = 7;
  const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const POINTS = 144; // 24 h, one point every 10 min

  function walk(start, drift, lo, hi, n = POINTS) {
    const out = [];
    let v = start;
    for (let i = 0; i < n; i++) {
      v = clamp(v + (rnd() - 0.5) * drift, lo, hi);
      out.push(+v.toFixed(1));
    }
    return out;
  }

  const cpu = walk(12, 8, 2, 45).map((v, i) => (i % 37 === 5 ? clamp(v + 38, 0, 100) : v));
  const ram = walk(58, 2.2, 50, 68);
  const disk = Array.from({ length: POINTS }, (_, i) => +(60.1 + i * 0.004).toFixed(2));

  const c = (name, project, extra = {}) => ({
    name,
    project,
    state: 'running',
    uptime: '3d 2h',
    cpu: +(rnd() * 1.5).toFixed(1),
    mem: Math.round(6 + rnd() * 60),
    url: null,
    ...extra,
  });

  const containers = [
    c('edge-cloudflared-1', 'edge', { uptime: '12d 4h', mem: 31 }),
    c('hms', 'hms', { cpu: 2.4, mem: 214, url: 'chickensplash.dpdns.org' }),
    c('hms-reverb', 'hms', { mem: 96 }),
    c('hms-queue', 'hms', { mem: 88 }),
    c('hms-scheduler', 'hms', { mem: 74 }),
    c('chat-ui', 'chat-ui', { url: 'chat.chickensplash.dpdns.org' }),
    c('music-ui', 'music-ui', { url: 'music.chickensplash.dpdns.org' }),
    c('daily-ui', 'daily', { url: 'daily.chickensplash.dpdns.org' }),
    c('files-ui', 'files', { url: 'files.chickensplash.dpdns.org' }),
    c('copyparty', 'files', { cpu: 1.8, mem: 142 }),
    c('files-converter', 'files', { state: 'exited', uptime: 'stopped 2h ago', cpu: 0, mem: 0 }),
    c('mc-stats', 'mc-stats', { url: 'eeg.chickensplash.dpdns.org' }),
    c('mc-stats-mirror', 'mc-stats', { mem: 181 }),
    c('mc-stats-creative', 'mc-stats', { url: 'creative-eeg.chickensplash.dpdns.org' }),
    c('mc-stats-creative-mirror', 'mc-stats', { mem: 163 }),
    c('minecraft-mods', 'minecraft-mods', { url: 'minecraft-mods.chickensplash.dpdns.org' }),
    c('counter', 'counter', { mem: 2, url: 'counter.chickensplash.dpdns.org' }),
    c('since', 'since', { url: 'since.chickensplash.dpdns.org' }),
    c('cloudflare-ddns', 'ddns', { mem: 9 }),
    c('github-runner-bookrooms', 'github-runner', { state: 'restarting', uptime: 'restarting', cpu: 0, mem: 0 }),
  ];
  containers.forEach((k) => {
    k.hist = k.state === 'running' ? walk(k.cpu * 10, 6, 0, 40, 40) : Array(40).fill(0);
  });

  // ---- Network. Rates are KiB/s; "in" and "out" are from the homelab's point of view. ----
  const LIVE = 60; // 2 min of live samples at 2 s
  const burst = (base, chance, size) => () =>
    +(base * (0.5 + rnd()) + (rnd() < chance ? size * (0.4 + rnd()) : 0)).toFixed(1);
  const zeros = (n) => Array(n).fill(0);

  // Share of public traffic per site (the logging proxy would give the real split).
  const weights = { hms: 0.3, 'chat-ui': 0.12, 'music-ui': 0.16, 'daily-ui': 0.06, 'files-ui': 0.18,
    'mc-stats': 0.08, 'mc-stats-creative': 0.03, 'minecraft-mods': 0.04, counter: 0.02, since: 0.01 };
  containers.forEach((k) => {
    const on = k.state === 'running';
    const w = weights[k.name] ?? 0.01;
    const base = on ? 4 + w * 400 : 0;
    k.inGen = on ? burst(base * 0.3, 0.04, base * 3) : () => 0;
    k.outGen = on ? burst(base, 0.05, base * 8) : () => 0;
    k.netIn = k.inGen();
    k.netOut = k.outGen();
    k.inHist = on ? Array.from({ length: POINTS }, k.inGen) : zeros(POINTS);
    k.outHist = on ? Array.from({ length: POINTS }, k.outGen) : zeros(POINTS);
    k.cpuHist = on ? walk(k.cpu * 10, 6, 0, 60) : zeros(POINTS);
    if (k.url) {
      k.reqToday = Math.round(w * 14000 * (0.8 + rnd() * 0.4));
      k.reqHours = Array.from({ length: 24 }, (_, h) => Math.round(w * 600 * (0.3 + Math.sin(((h - 6) / 24) * Math.PI * 2) * 0.3 + 0.4 + rnd() * 0.5)));
    }
  });
  // The tunnel carries every public byte, so cloudflared's traffic is roughly the sum of the sites'.
  const tunnel = containers.find((k) => k.name === 'edge-cloudflared-1');
  const sites = containers.filter((k) => k.url);
  tunnel.inGen = () => sites.reduce((s, k) => s + k.netIn, 0);
  tunnel.outGen = () => sites.reduce((s, k) => s + k.netOut, 0);
  tunnel.netIn = tunnel.inGen();
  tunnel.netOut = tunnel.outGen();
  tunnel.inHist =Array.from({ length: POINTS }, (_, i) => sites.reduce((s, k) => s + k.inHist[i], 0));
  tunnel.outHist = Array.from({ length: POINTS }, (_, i) => sites.reduce((s, k) => s + k.outHist[i], 0));

  const hostIn = burst(160, 0.05, 6000); // includes YouTube downloads, image pulls, backups from the PC
  const hostOut = burst(120, 0.06, 2500);
  const net = {
    in: Array.from({ length: POINTS }, hostIn),
    out: Array.from({ length: POINTS }, hostOut),
    liveIn: Array.from({ length: LIVE }, hostIn),
    liveOut: Array.from({ length: LIVE }, hostOut),
    todayInGiB: 3.42,
    todayOutGiB: 1.18,
    reqPerMin: Array.from({ length: LIVE }, () => Math.round(8 + rnd() * 30)),
    reqToday: () => sites.reduce((s, k) => s + k.reqToday, 0),
  };

  const listeners = [];
  const MOCK = {
    host: {
      name: 'homelab',
      model: 'Dell OptiPlex 3060 Micro',
      cpuModel: 'Intel i5-8500T',
      cores: 6,
      os: 'CachyOS',
      uptime: '12d 4h',
      ramTotalGiB: 7.6,
      diskTotalGiB: 232.9, // 250 GB SSD = 232.9 GiB
    },
    load: [0.42, 0.51, 0.48],
    cpu,
    ram,
    disk,
    containers,
    net,
    now: () => ({ cpu: cpu.at(-1), ram: ram.at(-1), disk: disk.at(-1) }),
    running: () => containers.filter((k) => k.state === 'running').length,
    subscribe: (fn) => {
      listeners.push(fn);
      fn(MOCK);
    },

    // SVG helpers shared by the mock-ups
    linePath(values, w, h, max = 100, pad = 2) {
      const step = w / (values.length - 1);
      return values
        .map((v, i) => `${i ? 'L' : 'M'}${(i * step).toFixed(1)},${(h - pad - (v / max) * (h - pad * 2)).toFixed(1)}`)
        .join('');
    },
    areaPath(values, w, h, max = 100) {
      return `${MOCK.linePath(values, w, h, max)}L${w},${h}L0,${h}Z`;
    },
    gib: (pct) => ((pct / 100) * MOCK.host.ramTotalGiB).toFixed(1),
    diskGiB: (pct) => Math.round((pct / 100) * MOCK.host.diskTotalGiB),
    // 820 KiB/s, 1.4 MiB/s; short form for small displays: 820K, 1.4M
    rate: (kib) => (kib < 1024 ? `${Math.round(kib)} KiB/s` : `${(kib / 1024).toFixed(1)} MiB/s`),
    rateShort: (kib) => (kib < 1 ? '0' : kib < 1024 ? `${Math.round(kib)}K` : `${(kib / 1024).toFixed(1)}M`),
  };

  // Pretend to be live: new sample every 2 s.
  setInterval(() => {
    const spike = rnd() < 0.08 ? 30 : 0;
    cpu.push(+clamp(cpu.at(-1) * 0.6 + (5 + rnd() * 20) * 0.4 + spike, 1, 100).toFixed(1));
    cpu.shift();
    ram.push(+clamp(ram.at(-1) + (rnd() - 0.5) * 1.5, 50, 70).toFixed(1));
    ram.shift();
    containers.forEach((k) => {
      if (k.state !== 'running') return;
      k.cpu = +clamp(k.cpu + (rnd() - 0.5) * 0.6, 0, 6).toFixed(1);
      k.hist.push(k.cpu * 10);
      k.hist.shift();
    });
    sites.forEach((k) => {
      k.netIn = k.inGen();
      k.netOut = k.outGen();
      if (k.state === 'running') k.reqToday += Math.round(rnd() * 12 * (weights[k.name] ?? 0.01) * 10);
    });
    containers.filter((k) => !k.url).forEach((k) => {
      k.netIn = k.inGen();
      k.netOut = k.outGen();
    });
    net.liveIn.push(hostIn() + tunnel.netIn);
    net.liveIn.shift();
    net.liveOut.push(hostOut() + tunnel.netOut);
    net.liveOut.shift();
    net.reqPerMin.push(Math.round(8 + rnd() * 30 + (rnd() < 0.1 ? 60 : 0)));
    net.reqPerMin.shift();
    net.todayInGiB += net.liveIn.at(-1) * 2 / 1048576;
    net.todayOutGiB += net.liveOut.at(-1) * 2 / 1048576;
    listeners.forEach((fn) => fn(MOCK));
  }, 2000);

  window.MOCK = MOCK;
})();
