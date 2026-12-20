#!/usr/bin/env python3
"""Homelab status collector (Python standard library only).

Every INTERVAL seconds it samples the host (CPU, RAM, disk, network card) and each
container (through a read-only Docker socket proxy), then writes two public JSON files:

  live.json     current values plus the last few minutes of host traffic
  history.json  24 hours in 10-minute buckets, for the host and every container

It also listens for request lines from edge-proxy (syslog over UDP) and counts unique
visitors per site per day (IP + browser, hashed with a salt that changes daily and is never
stored). Only the daily counts are kept, in SQLite (/state/visitors.db).

Only allow-listed fields are published: no environment, mounts, images, IDs or IPs.
"""

import datetime as dt
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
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
SYSLOG_PORT = int(os.environ.get("SYSLOG_PORT", "5514"))  # 0 turns visitor counting off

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



# ---------------------------------------------------------------- unique visitors

BOT_UA = re.compile(
    r"bot|crawl|spider|slurp|scan|preview|fetch|monitor|uptime|headless|lighthouse|"
    r"curl|wget|python|go-http|java/|okhttp|axios|node-fetch|libwww|httpclient|facebookexternalhit",
    re.I,
)


def visitor_ip(raw):
    """The visitor's address; IPv6 cut to its /64, since one device rotates through it."""
    try:
        ip = ipaddress.ip_address(str(raw).strip())
    except ValueError:
        return None
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False).network_address)
    return str(ip)


class VisitorCounter:
    """Unique visitors per site per day.

    edge-proxy sends one line per request with the visitor's IP and user agent. Only page
    loads count (200 or 304, HTML or a browser navigation; no bots). Each is reduced to a keyed hash with a random
    salt that lives in memory only and is replaced at midnight (UK time), so a visitor can't
    be linked across days and no IP or user agent is ever stored. The day's hashes stay in
    memory; only the counts go to SQLite (/state/visitors.db, table daily, kept forever).

    A restart loses the hashes, so someone who comes back later that day counts again.
    """

    ALL = "*"  # every site together: one person on two sites counts once here

    def __init__(self, hosts, path):
        self.hosts = set(hosts)
        self.lock = threading.Lock()
        self.day = None
        self.salt = b""
        self.seen = {}  # host -> set of hashes, today only
        self.base = {}  # host -> count already stored today before a restart
        self.dirty = False
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS daily (day TEXT NOT NULL, host TEXT NOT NULL, "
            "visitors INTEGER NOT NULL, PRIMARY KEY (day, host))"
        )
        self.db.commit()
        self.roll(time.time())

    def roll(self, now):
        """Start a new day: fresh salt, no hashes. Call with the lock held (or before threads)."""
        day = dt.datetime.fromtimestamp(now, TZ).date().isoformat()
        if day == self.day:
            return
        if self.dirty:
            self.write()  # the last few seconds of the day that just ended
        self.day = day
        self.salt = os.urandom(32)
        self.seen = {}
        self.base = dict(self.db.execute("SELECT host, visitors FROM daily WHERE day = ?", (day,)).fetchall())
        self.dirty = False

    def host_of(self, raw):
        host = str(raw).lower().split(":", 1)[0]
        return host if host in self.hosts else None  # never store made-up Host headers

    def listen(self, port):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("0.0.0.0", port))
        log(f"counting unique visitors from edge-proxy on udp/{port}")
        while True:
            data, _ = sock.recvfrom(8192)
            try:
                line = data.decode("utf-8", "replace")
                self.add(json.loads(line[line.index("{"):]))
            except (ValueError, KeyError, TypeError):
                continue

    def add(self, rec):
        # 304 = a cached page checked again; it has no content type, so browsers' Sec-Fetch-Dest decides
        page = str(rec.get("ct", "")).startswith("text/html") or rec.get("d") == "document"
        if int(rec["s"]) not in (200, 304) or not page:
            return
        host = self.host_of(rec.get("h", ""))
        ip = visitor_ip(rec.get("ip", ""))
        ua = str(rec.get("ua", ""))
        if not host or not ip or not ua or BOT_UA.search(ua):
            return
        with self.lock:
            self.roll(float(rec["t"]))
            person = hmac.digest(self.salt, f"{ip}\n{ua}".encode(), "sha256")
            for key in (host, self.ALL):
                tag = hashlib.blake2b(person + key.encode(), digest_size=8).digest()
                bucket = self.seen.setdefault(key, set())
                if tag not in bucket:
                    bucket.add(tag)
                    self.dirty = True

    def write(self):
        """Store today's counts. Call with the lock held."""
        self.db.executemany(
            "INSERT INTO daily (day, host, visitors) VALUES (?, ?, ?) "
            "ON CONFLICT (day, host) DO UPDATE SET visitors = excluded.visitors",
            [(self.day, h, self.base.get(h, 0) + len(s)) for h, s in self.seen.items()],
        )
        self.db.commit()
        self.dirty = False

    def flush(self, now):
        with self.lock:
            self.roll(now)
            if self.dirty:
                self.write()

    def today(self):
        with self.lock:
            keys = set(self.seen) | set(self.base)
            per = {h: self.base.get(h, 0) + len(self.seen.get(h, ())) for h in keys}
        return per.pop(self.ALL, 0), per

    def last_days(self, now, days=30):
        """Visitors per host for each of the last `days` days (oldest first, today last)."""
        end = dt.datetime.fromtimestamp(now, TZ).date()
        first = end - dt.timedelta(days=days - 1)
        out = {}
        with self.lock:
            rows = self.db.execute(
                "SELECT day, host, visitors FROM daily WHERE day >= ?", (first.isoformat(),)
            ).fetchall()
        for day, host, n in rows:
            i = (dt.date.fromisoformat(day) - first).days
            if 0 <= i < days:
                out.setdefault("all" if host == self.ALL else host, [0] * days)[i] = n
        return {"firstDay": first.isoformat(), "days": days, "hosts": out}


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
        self.visitors = None
        if SYSLOG_PORT:
            self.visitors = VisitorCounter(self.sites.values(), os.path.join(STATE, "visitors.db"))
            threading.Thread(target=self.visitors.listen, args=(SYSLOG_PORT,), daemon=True).start()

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

        visitors = None
        if self.visitors:
            self.visitors.flush(now)
            total, per_host = self.visitors.today()
            visitors = {"today": total, "hosts": per_host}
            for c in containers:
                if c["url"]:
                    c["visitors"] = per_host.get(c["url"], 0)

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
            "visitors": visitors,  # None when visitor counting is off
            "containers": containers,
        }
        write_json(os.path.join(PUBLIC, "live.json"), live)

        if now - self.last_history_write >= 60:
            hist = self.history.public(now)
            hist["visitors"] = self.visitors.last_days(now) if self.visitors else None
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
        if self.visitors:
            self.visitors.flush(time.time())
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
