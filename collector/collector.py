#!/usr/bin/env python3
"""Homelab status collector (Python standard library only).

Every INTERVAL seconds it samples the host (CPU, RAM, disk, network card) and each
container (through a read-only Docker socket proxy), then writes two public JSON files:

  live.json     current values plus the last few minutes of host traffic
  history.json  24 hours in 10-minute buckets, for the host and every container

It also listens for count lines from edge-proxy (syslog over UDP) and keeps request totals
per site per hour in SQLite (/state/requests.db), kept forever. The lines carry no IP
address and no path, so nothing personal is stored.

Only allow-listed fields are published: no environment, mounts, images, IDs or IPs.
"""

import datetime as dt
import http.client
import json
import os
import signal
import socket
import sqlite3
import sys
import threading
import time
import zoneinfo
from collections import deque

INTERVAL = float(os.environ.get("INTERVAL", "3"))
DOCKER_HOST = os.environ.get("DOCKER_PROXY", "status-socket-proxy:2375")
NETSTATS = os.environ.get("NETSTATS", "/host/netstats")  # /sys/class/net/<nic>/statistics, read-only
NIC = os.environ.get("NIC", "enp1s0")
PUBLIC = os.environ.get("PUBLIC_DIR", "/public")
STATE = os.environ.get("STATE_DIR", "/state")
SITES_FILE = os.environ.get("SITES_FILE", "/config/sites.json")
TZ = zoneinfo.ZoneInfo(os.environ.get("TZ", "Europe/London"))
SYSLOG_PORT = int(os.environ.get("SYSLOG_PORT", "5514"))  # 0 turns request counting off

BUCKET = 600  # seconds in one history point
BUCKETS = 144  # 24 h
LIVE_POINTS = 60  # 3 min at 3 s


def log(*args):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *args, flush=True)


# ---------------------------------------------------------------- host readers

def read_cpu_times():
    with open("/proc/stat") as f:
        parts = [int(x) for x in f.readline().split()[1:9]]
    idle = parts[3] + parts[4]  # idle + iowait
    return sum(parts), idle


def read_mem():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, val = line.split(":", 1)
            info[key] = int(val.split()[0]) * 1024
    return info["MemTotal"] - info["MemAvailable"], info["MemTotal"]


def read_disk():
    st = os.statvfs(STATE)  # any path on the root filesystem gives its totals
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return total - st.f_bfree * st.f_frsize, total, free


def read_nic():
    def one(name):
        with open(os.path.join(NETSTATS, name)) as f:
            return int(f.read())

    return one("rx_bytes"), one("tx_bytes")


def read_uptime_load():
    with open("/proc/uptime") as f:
        uptime = float(f.read().split()[0])
    with open("/proc/loadavg") as f:
        load = [float(x) for x in f.read().split()[:3]]
    return uptime, load


# ---------------------------------------------------------------- docker

class Docker:
    def __init__(self, hostport):
        host, port = hostport.rsplit(":", 1)
        self.host, self.port = host, int(port)

    def get(self, path):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                raise RuntimeError(f"{path}: HTTP {resp.status}")
            return json.loads(body)
        finally:
            conn.close()


def short_status(status, state):
    """'Up 3 days (healthy)' -> ('3 days', 'healthy'); keeps Docker's own wording otherwise."""
    health = None
    for h in ("unhealthy", "healthy", "health: starting"):
        if f"({h})" in status:
            health = "starting" if h == "health: starting" else h
            status = status.replace(f"({h})", "").strip()
    if state == "running" and status.startswith("Up "):
        status = status[3:]
    return status, health


# ---------------------------------------------------------------- history

class Series:
    """Running average for the current 10-minute bucket plus the finished buckets."""

    def __init__(self, points=None):
        self.points = deque(points or [], maxlen=BUCKETS)
        self.total = 0.0
        self.count = 0

    def add(self, value):
        self.total += value
        self.count += 1

    def close(self, missed=0):
        for _ in range(min(missed, BUCKETS)):
            self.points.append(None)
        self.points.append(round(self.total / self.count, 2) if self.count else None)
        self.total, self.count = 0.0, 0

    def out(self):
        current = round(self.total / self.count, 2) if self.count else None
        return list(self.points) + [current]


class History:
    HOST = ("cpu", "ram", "disk", "in", "out")
    CTR = ("cpu", "mem", "in", "out")

    def __init__(self):
        self.bucket = int(time.time() // BUCKET)
        self.host = {k: Series() for k in self.HOST}
        self.ctrs = {}

    def ctr(self, name):
        if name not in self.ctrs:
            self.ctrs[name] = {k: Series() for k in self.CTR}
            # pad so a new container lines up with the others
            n = len(self.host["cpu"].points)
            for s in self.ctrs[name].values():
                s.points.extend([None] * n)
        return self.ctrs[name]

    def roll(self, now):
        b = int(now // BUCKET)
        if b == self.bucket:
            return
        missed = max(0, b - self.bucket - 1)
        for s in self.host.values():
            s.close(missed)
        for series in self.ctrs.values():
            for s in series.values():
                s.close(missed)
        self.bucket = b

    def forget(self, alive):
        for name in list(self.ctrs):
            if name not in alive and all(v is None for v in self.ctrs[name]["cpu"].out()):
                del self.ctrs[name]

    def dump(self):
        return {
            "bucket": self.bucket,
            "host": {k: list(s.points) for k, s in self.host.items()},
            "containers": {n: {k: list(s.points) for k, s in ser.items()} for n, ser in self.ctrs.items()},
        }

    def load(self, data):
        now_b = int(time.time() // BUCKET)
        gap = now_b - data["bucket"]
        if gap < 0 or gap >= BUCKETS:
            return
        self.host = {k: Series(data["host"].get(k)) for k in self.HOST}
        self.ctrs = {n: {k: Series(v.get(k)) for k in self.CTR} for n, v in data["containers"].items()}
        self.bucket = data["bucket"]
        self.roll(time.time())

    def public(self, end):
        return {
            "bucketSeconds": BUCKET,
            "end": end,
            "host": {k: s.out() for k, s in self.host.items()},
            "containers": {n: {k: s.out() for k, s in ser.items()} for n, ser in self.ctrs.items()},
        }



# ---------------------------------------------------------------- request counts

class RequestCounter:
    """Counts edge-proxy requests per site per hour.

    A UDP thread receives one JSON line per request and adds it to an in-memory batch.
    The main loop flushes the batch into SQLite with an upsert, so the current hour's
    row grows live and a restart loses only the last few seconds.
    """

    COLS = ("requests", "pages", "bytes_out", "bytes_in", "s2xx", "s3xx", "s4xx", "s5xx")

    def __init__(self, hosts, path):
        self.hosts = set(hosts)
        self.lock = threading.Lock()
        self.pending = {}  # (hour, host) -> [counts in COLS order]
        self.seconds = deque(maxlen=60)  # (second, count) for the last minute
        self.received = 0
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS hourly (hour INTEGER NOT NULL, host TEXT NOT NULL, "
            + ", ".join(f"{c} INTEGER NOT NULL DEFAULT 0" for c in self.COLS)
            + ", PRIMARY KEY (hour, host))"
        )
        self.db.commit()

    def host_of(self, raw):
        host = str(raw).lower().split(":", 1)[0]
        return host if host in self.hosts else "other"  # never store made-up Host headers

    def listen(self, port):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("0.0.0.0", port))
        log(f"counting requests from edge-proxy on udp/{port}")
        while True:
            data, _ = sock.recvfrom(8192)
            try:
                line = data.decode("utf-8", "replace")
                rec = json.loads(line[line.index("{"):])
                self.add(rec)
            except (ValueError, KeyError, TypeError):
                continue

    def add(self, rec):
        t = float(rec["t"])
        status = int(rec["s"])
        host = self.host_of(rec.get("h", ""))
        page = status == 200 and str(rec.get("ct", "")).startswith("text/html")
        row = [1, int(page), int(rec.get("o") or 0), int(rec.get("i") or 0), 0, 0, 0, 0]
        if 200 <= status < 600:
            row[4 + status // 100 - 2] = 1
        key = (int(t // 3600) * 3600, host)
        sec = int(t)
        with self.lock:
            acc = self.pending.setdefault(key, [0] * len(self.COLS))
            for i, v in enumerate(row):
                acc[i] += v
            if self.seconds and self.seconds[-1][0] == sec:
                self.seconds[-1] = (sec, self.seconds[-1][1] + 1)
            else:
                self.seconds.append((sec, 1))
            self.received += 1

    def flush(self):
        with self.lock:
            batch, self.pending = self.pending, {}
        if not batch:
            return
        cols = ", ".join(self.COLS)
        marks = ", ".join("?" * len(self.COLS))
        update = ", ".join(f"{c} = {c} + excluded.{c}" for c in self.COLS)
        self.db.executemany(
            f"INSERT INTO hourly (hour, host, {cols}) VALUES (?, ?, {marks}) "
            f"ON CONFLICT (hour, host) DO UPDATE SET {update}",
            [(h, host, *vals) for (h, host), vals in batch.items()],
        )
        self.db.commit()

    def per_minute(self, now):
        with self.lock:
            return sum(c for s, c in self.seconds if s > now - 60)

    def today(self, now):
        midnight = dt.datetime.fromtimestamp(now, TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        rows = self.db.execute(
            "SELECT host, SUM(requests) FROM hourly WHERE hour >= ? GROUP BY host",
            (int(midnight.timestamp()),),
        ).fetchall()
        return {h: n for h, n in rows}

    def last_24h(self, now):
        """Requests per host for each of the last 24 hours (oldest first, current hour last)."""
        first = int(now // 3600) * 3600 - 23 * 3600
        out = {}
        for hour, host, n in self.db.execute(
            "SELECT hour, host, requests FROM hourly WHERE hour >= ?", (first,)
        ):
            out.setdefault(host, [0] * 24)[(hour - first) // 3600] = n
        return {"firstHour": first, "hosts": out}

# ---------------------------------------------------------------- output

def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, separators=(",", ":"))
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)  # atomic: readers see the old or the new file, never half of one


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


# ---------------------------------------------------------------- main loop

class Collector:
    def __init__(self):
        self.docker = Docker(DOCKER_HOST)
        self.sites = load_json(SITES_FILE, {})
        self.cores = os.cpu_count() or 1
        self.history = History()
        self.history.load(load_json(os.path.join(STATE, "history.json"), {"bucket": -1}) or {"bucket": -1})
        saved = load_json(os.path.join(STATE, "today.json"), {})
        today = dt.datetime.now(TZ).date().isoformat()
        self.today = saved if saved.get("date") == today else {"date": today, "in": 0, "out": 0}
        self.live_in = deque([0.0] * LIVE_POINTS, maxlen=LIVE_POINTS)
        self.live_out = deque([0.0] * LIVE_POINTS, maxlen=LIVE_POINTS)
        self.prev = None  # host counters
        self.ram_total = read_mem()[1]
        self.prev_ctr = {}  # container id -> counters
        self.last_history_write = 0.0
        self.last_state_write = time.time()
        self.requests = None
        if SYSLOG_PORT:
            self.requests = RequestCounter(self.sites.values(), os.path.join(STATE, "requests.db"))
            threading.Thread(target=self.requests.listen, args=(SYSLOG_PORT,), daemon=True).start()

    # --- one sample
    def sample(self):
        now = time.time()
        cpu_total, cpu_idle = read_cpu_times()
        rx, tx = read_nic()
        ram_used, ram_total = read_mem()
        self.ram_total = ram_total
        disk_used, disk_total, disk_free = read_disk()
        uptime, load = read_uptime_load()

        cpu_pct = net_in = net_out = 0.0
        if self.prev:
            p = self.prev
            elapsed = now - p["t"]
            dt_total = cpu_total - p["cpu_total"]
            if dt_total > 0:
                cpu_pct = 100.0 * (1 - (cpu_idle - p["cpu_idle"]) / dt_total)
            net_in = max(0, rx - p["rx"]) / elapsed
            net_out = max(0, tx - p["tx"]) / elapsed
            self.count_today(max(0, rx - p["rx"]), max(0, tx - p["tx"]))
        self.prev = {"t": now, "cpu_total": cpu_total, "cpu_idle": cpu_idle, "rx": rx, "tx": tx}
        self.live_in.append(round(net_in))
        self.live_out.append(round(net_out))

        self.history.roll(now)
        h = self.history.host
        h["cpu"].add(cpu_pct)
        h["ram"].add(100.0 * ram_used / ram_total)
        h["disk"].add(100.0 * disk_used / disk_total)
        h["in"].add(net_in)
        h["out"].add(net_out)

        containers, docker_ok = self.containers(now)
        self.history.forget({c["name"] for c in containers})

        requests = None
        if self.requests:
            self.requests.flush()
            per_host = self.requests.today(now)
            requests = {
                "today": sum(per_host.values()),
                "perMinute": self.requests.per_minute(now),
                "hosts": per_host,
            }
            for c in containers:
                if c["url"]:
                    c["requests"] = per_host.get(c["url"], 0)

        live = {
            "generated": round(now, 1),
            "interval": INTERVAL,
            "dockerOk": docker_ok,
            "host": {
                "cores": self.cores,
                "uptime": round(uptime),
                "load": load,
                "cpu": round(cpu_pct, 1),
                "ram": {"used": ram_used, "total": ram_total},
                "disk": {"used": disk_used, "total": disk_total, "free": disk_free},
                "net": {"in": round(net_in), "out": round(net_out)},
            },
            "today": {"date": self.today["date"], "in": self.today["in"], "out": self.today["out"]},
            "live": {"in": list(self.live_in), "out": list(self.live_out)},
            "requests": requests,  # None when request counting is off
            "containers": containers,
        }
        write_json(os.path.join(PUBLIC, "live.json"), live)

        if now - self.last_history_write >= 60:
            hist = self.history.public(now)
            hist["requests"] = self.requests.last_24h(now) if self.requests else None
            write_json(os.path.join(PUBLIC, "history.json"), hist)
            self.last_history_write = now
        if now - self.last_state_write >= 300:
            self.save_state()

    def count_today(self, din, dout):
        today = dt.datetime.now(TZ).date().isoformat()
        if today != self.today["date"]:
            self.today = {"date": today, "in": 0, "out": 0}
        self.today["in"] += din
        self.today["out"] += dout

    def containers(self, now):
        try:
            listing = self.docker.get("/containers/json?all=1")
        except Exception as e:  # proxy down: keep the host part of the page alive
            log("docker list failed:", e)
            return [], False
        out, seen = [], set()
        for c in listing:
            name = (c.get("Names") or ["/?"])[0].lstrip("/")
            state = c.get("State", "unknown")
            status, health = short_status(c.get("Status", ""), state)
            item = {
                "name": name,
                "project": (c.get("Labels") or {}).get("com.docker.compose.project") or "other",
                "state": state,
                "status": status,
                "health": health,
                "url": self.sites.get(name),
                "cpu": 0.0,
                "mem": 0,
                "memLimit": None,
                "netIn": 0,
                "netOut": 0,
            }
            if state == "running":
                self.container_stats(c["Id"], item, now)
            seen.add(c["Id"])
            ser = self.history.ctr(name)
            ser["cpu"].add(item["cpu"])
            ser["mem"].add(item["mem"])
            ser["in"].add(item["netIn"])
            ser["out"].add(item["netOut"])
            out.append(item)
        for cid in list(self.prev_ctr):
            if cid not in seen:
                del self.prev_ctr[cid]
        out.sort(key=lambda x: (x["project"] == "other", x["project"], x["name"]))
        return out, True

    def container_stats(self, cid, item, now):
        try:
            s = self.docker.get(f"/containers/{cid}/stats?stream=false&one-shot=true")
        except Exception as e:
            log("stats failed for", item["name"], e)
            return
        mem = s.get("memory_stats") or {}
        usage = mem.get("usage", 0) - (mem.get("stats") or {}).get("inactive_file", 0)
        item["mem"] = max(0, usage)
        limit = mem.get("limit")
        if limit and limit < self.ram_total * 0.95:  # no limit set reports the machine's RAM
            item["memLimit"] = limit
        cpu_ns = ((s.get("cpu_stats") or {}).get("cpu_usage") or {}).get("total_usage", 0)
        nets = s.get("networks") or {}
        rx = sum(n.get("rx_bytes", 0) for n in nets.values())
        tx = sum(n.get("tx_bytes", 0) for n in nets.values())
        p = self.prev_ctr.get(cid)
        if p:
            elapsed = now - p["t"]
            # % of the whole machine, like the host gauge (Docker's own CLI shows % of one core)
            item["cpu"] = round(max(0, cpu_ns - p["cpu"]) / (elapsed * 1e9 * self.cores) * 100, 2)
            item["netIn"] = round(max(0, rx - p["rx"]) / elapsed)  # counters reset on restart: clamp
            item["netOut"] = round(max(0, tx - p["tx"]) / elapsed)
        self.prev_ctr[cid] = {"t": now, "cpu": cpu_ns, "rx": rx, "tx": tx}

    def save_state(self):
        write_json(os.path.join(STATE, "history.json"), self.history.dump())
        write_json(os.path.join(STATE, "today.json"), self.today)
        self.last_state_write = time.time()

    def run(self):
        log(f"collecting every {INTERVAL}s, {self.cores} cores, NIC {NIC}, {len(self.sites)} public sites")
        stop = []
        signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
        signal.signal(signal.SIGINT, lambda *_: stop.append(1))
        while not stop:
            started = time.time()
            try:
                self.sample()
            except Exception as e:
                log("sample failed:", repr(e))
            time.sleep(max(0.2, INTERVAL - (time.time() - started)))
        self.save_state()
        if self.requests:
            self.requests.flush()
        log("stopped, state saved")


def healthcheck():
    """Healthy when live.json was written in the last 30 s."""
    try:
        age = time.time() - os.path.getmtime(os.path.join(PUBLIC, "live.json"))
    except OSError:
        return 1
    return 0 if age < 30 else 1


if __name__ == "__main__":
    if sys.argv[1:] == ["healthcheck"]:
        sys.exit(healthcheck())
    Collector().run()
