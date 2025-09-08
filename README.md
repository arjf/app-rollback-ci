## Minimal Auto-Rollback + CD Demo (Nginx target)

Small demo with:
- deployments between static Nginx releases
- auto-rollback on error rate, p95 latency, and log sentiment
- live log tailing
- optional Uptime Kuma for uptime checks

### Stack
- Nginx with JSON access logs
- FastAPI controller (dashboard + monitor)
- Docker Compose

### Run
```bash
cd /mnt/winstor/clones/autoroller
docker compose up -d --build
```

Open:
- Dashboard: `http://localhost:8080`
- Target Nginx: `http://localhost:8081`
- Uptime Kuma: `http://localhost:3001`

Releases live under `./releases/` and are swapped via `/releases/current` symlink.
Two examples are provided: `good/` and `bad/`.

### Auto-rollback
Triggered if any within last 120s:
- error rate > 10%
- p95 latency > 400ms
- sentiment error rate > 30%

Toggle auto-rollback in the dashboard.

### Notes
- Configure Uptime Kuma to monitor `http://localhost:8081/health`.
- Logs: `/var/log/nginx/access.json.log` shared to controller.

### Stop
```bash
docker compose down -v
```


