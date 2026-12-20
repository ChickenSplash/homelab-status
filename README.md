# homelab-status

Public status page for the homelab, in a server-rack style: <https://status.chickensplash.dpdns.org>

- `socket-proxy` (`tecnativa/docker-socket-proxy`): the only container with the Docker socket. Allows `GET /containers/...` only, everything else is 403. Internal network, no internet.
- `collector` (Python standard library): every 3 s samples host CPU, RAM, disk and the `enp1s0` counters, plus each container's CPU, memory and network through the proxy. Writes allow-listed JSON (`live.json`, `history.json`: 24 h in 10-minute buckets) to the `status_public` volume, and its history to `status_state` every 5 minutes and on stop.
- `web` (`nginx:alpine`, container `status` on `edge`): serves `site/` and the JSON read-only. Strict CSP: no inline scripts or styles.

`sites.json` maps container names to their public hostnames (from the tunnel ingress).

## Request counts (edge-proxy)

Every tunnel hostname points at `http://edge-proxy:80` (`edge-proxy/`, its own stack at `~/homelab/edge-proxy`). It routes by `Host` to each site's container, passing headers through unchanged (sites keep reading `CF-Connecting-IP`), with WebSocket upgrades, 1 h timeouts and no buffering for SSE, streams and uploads. Unknown hostnames get 404 and count as `other`.

For each request it sends one syslog line over UDP to the collector at the fixed address `172.31.250.2:5514` on the internal `status_logs` network: time, host, status, bytes and content type only. **No IP and no path are logged**, and the image's default access log (which would write `X-Forwarded-For` to docker logs) is replaced. Every request counts, the status page's own 3-second polling included (user's choice, 2026-12-19).

The collector adds them up per site per hour in SQLite (`/state/requests.db`, table `hourly`, kept forever): requests, page views (200 + `text/html`), bytes in and out, 2xx to 5xx.

Adding a site: a `server` block in `edge-proxy/nginx.conf`, a tunnel rule with service `http://edge-proxy:80` plus its DNS record, and a line in `sites.json`.

## Deploy

```
rsync -a --delete --exclude .git --exclude mockups --exclude dev --exclude edge-proxy ./ ecorreia@192.168.1.90:homelab/status/
rsync -a --delete edge-proxy/ ecorreia@192.168.1.90:homelab/edge-proxy/
ssh ecorreia@192.168.1.90 'cd ~/homelab/status; and docker compose up -d --build --wait; and cd ~/homelab/edge-proxy; and docker compose up -d --wait'
```

The status stack goes first: it creates the `status_logs` network. edge-proxy config changes: `docker exec edge-proxy nginx -t`, then `docker compose up -d --force-recreate` (its files are single-file bind mounts). If edge-proxy is down, **every site is down**.

`site/`, `nginx.conf` and `headers.conf` are bind-mounted: site edits need only the rsync; config edits need `docker compose up -d --force-recreate web`.

## Local test

`docker compose -f dev/docker-compose.yml up -d --build` → <http://localhost:8099> (host traffic reads 0: `dev/netstats` is a static stand-in). `down -v` when done.

`mockups/` holds the four original style mock-ups with fake data.
