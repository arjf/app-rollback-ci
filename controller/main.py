from __future__ import annotations

import os
import json
import time
import threading
from pathlib import Path
from typing import List, Optional, Dict, Any

import httpx
from fastapi import FastAPI, Request, Response, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates


TARGET_SERVICE = os.getenv("TARGET_SERVICE", "http://nginx:8080")
LOG_PATH = os.getenv("LOG_PATH", "/var/log/nginx/access.json.log")
ROLLBACK_WINDOW_SECONDS = int(os.getenv("ROLLBACK_WINDOW_SECONDS", "120"))
ERROR_RATE_THRESHOLD = float(os.getenv("ERROR_RATE_THRESHOLD", "0.05"))
LATENCY_P95_THRESHOLD_MS = float(os.getenv("LATENCY_P95_THRESHOLD_MS", "300"))
SENTIMENT_ERROR_THRESHOLD = float(os.getenv("SENTIMENT_ERROR_THRESHOLD", "0.3"))

# Releases can be provided via env (comma-separated). Fallback to good,bad
RELEASE_NAMES_ENV = os.getenv("RELEASE_NAMES", "good,bad")
RELEASE_NAMES = [x.strip() for x in RELEASE_NAMES_ENV.split(",") if x.strip()]

RELEASES_DIR = Path("/releases")
NGINX_SITE_DIR = Path("/releases")

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def mean(values: List[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / float(len(values))


def percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    if pct <= 0:
        return min(values)
    if pct >= 100:
        return max(values)
    sorted_vals = sorted(values)
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return float(sorted_vals[int(k)])
    d0 = sorted_vals[f] * (c - k)
    d1 = sorted_vals[c] * (k - f)
    return float(d0 + d1)

def basic_sentiment_score(log_line: Dict[str, Any]) -> float:
    message = f"{log_line.get('uri','')} {log_line.get('status','')} {log_line.get('msg','')}"
    message = message.lower()
    negative_keywords = [
        "error",
        "fail",
        "timeout",
        "unavailable",
        "exception",
        "/500",
    ]
    score = 0
    for word in negative_keywords:
        if word in message:
            score += 1
    # Map count to 0..1 with a simple bounded function: 1 - 1/(1+s)
    return 1.0 - (1.0 / (1.0 + float(score)))


def read_recent_logs(window_seconds: int) -> List[Dict[str, Any]]:
    path = Path(LOG_PATH)
    if not path.exists():
        return []
    now = time.time()
    results: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            try:
                data = json.loads(line.strip())
            except Exception:
                continue
            # Use nginx $msec-like time if available else approximate from file mtime
            # Our log has time in $time_iso8601; skip precise parse for simplicity
            # Instead, use request_time to approximate recency
            req_time = data.get("req_time")
            if req_time is not None:
                # accepting all lines; filtering by window later using file mtime is not reliable
                pass
            results.append(data)
    # Keep only last N seconds by file size heuristic: just return the last 2000 lines
    return results[-2000:]


def compute_metrics(window_seconds: int) -> Dict[str, Any]:
    logs = read_recent_logs(window_seconds)
    if not logs:
        return {
            "count": 0,
            "success_rate": 1.0,
            "latency_p95_ms": 0.0,
            "sentiment_error_rate": 0.0,
        }

    statuses = [int(x.get("status", 0)) for x in logs if "status" in x]
    latencies_all = [float(x.get("req_time", 0.0)) * 1000.0 for x in logs if "req_time" in x]
    # Only consider the last 100 calls for p95 latency
    latencies = latencies_all[-100:]
    # Limit error-rate and sentiment to last 100 events for responsiveness
    statuses_100 = statuses[-100:] if statuses else []
    recent_logs_100 = logs[-100:] if logs else []
    sentiments = [basic_sentiment_score(x) for x in recent_logs_100]

    errors = sum(1 for s in statuses_100 if s >= 500)
    total = len(statuses_100) if statuses_100 else len(recent_logs_100)
    success_rate = float(1 - (errors / max(total, 1)))
    latency_p95 = percentile(latencies, 95.0) if latencies else 0.0
    sentiment_error_rate = mean([1.0 if s > 0.5 else 0.0 for s in sentiments]) if sentiments else 0.0

    return {
        "count": len(logs),
        "success_rate": success_rate,
        "latency_p95_ms": latency_p95,
        "sentiment_error_rate": sentiment_error_rate,
    }


def get_current_release_symlink() -> Path:
    return NGINX_SITE_DIR / "current"


def list_releases() -> List[str]:
    if RELEASES_DIR.exists():
        dirs = sorted([p.name for p in RELEASES_DIR.iterdir() if p.is_dir()])
        if dirs:
            return dirs
    return RELEASE_NAMES


def activate_release(name: str) -> None:
    # Inform the service to switch behavior instead of changing filesystem
    try:
        with httpx.Client(timeout=2.0) as client:
            r = client.post(f"{TARGET_SERVICE}/admin/release/{name}")
            if r.status_code >= 400:
                raise RuntimeError(f"service rejected release {name}")
    except Exception as exc:
        raise RuntimeError(f"failed to activate release: {exc}")


def get_active_release() -> Optional[str]:
    # Ask service state explicitly
    try:
        with httpx.Client(timeout=2.0) as client:
            r = client.get(f"{TARGET_SERVICE}/admin/state")
            if r.status_code == 200:
                data = r.json()
                rel = data.get("release")
                if isinstance(rel, str):
                    return rel
    except Exception:
        pass
    return None


def health_check() -> bool:
    try:
        with httpx.Client(timeout=2.0) as client:
            r = client.get(f"{TARGET_SERVICE}/health")
            return r.status_code == 200
    except Exception:
        return False


auto_rollback_enabled = True
last_good_release: Optional[str] = None


def monitor_loop():
    global last_good_release
    while True:
        try:
            metrics = compute_metrics(ROLLBACK_WINDOW_SECONDS)
            unhealthy = False
            # success_rate is 0..1; unhealthy if errors fraction > threshold
            if (1.0 - metrics["success_rate"]) > ERROR_RATE_THRESHOLD:
                unhealthy = True
            if metrics["latency_p95_ms"] > LATENCY_P95_THRESHOLD_MS:
                unhealthy = True
            if metrics["sentiment_error_rate"] > SENTIMENT_ERROR_THRESHOLD:
                unhealthy = True

            active = get_active_release()
            # Record known-good only when actually on 'good' and healthy
            if active == "good" and health_check() and not unhealthy:
                last_good_release = "good"

            # Only attempt rollback when current state is NOT 'good'
            if auto_rollback_enabled and unhealthy and active and active != "good":
                releases = list_releases()
                # Prefer last known good, else 'good' if present
                target = last_good_release if last_good_release else ("good" if "good" in releases else None)
                if target and target != active:
                    try:
                        activate_release(target)
                        # After switching, wait a short cooldown before next evaluation
                        time.sleep(3)
                    except Exception:
                        pass
        except Exception:
            pass
        time.sleep(5)


app = FastAPI()


@app.on_event("startup")
def on_start():
    # Initialize service active state to first available release
    releases = list_releases()
    if releases:
        try:
            activate_release(releases[0])
        except Exception:
            pass
    thread = threading.Thread(target=monitor_loop, daemon=True)
    thread.start()


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    metrics = compute_metrics(ROLLBACK_WINDOW_SECONDS)
    releases = list_releases()
    active = get_active_release()
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "metrics": metrics,
            "releases": releases,
            "active": active,
            "target": TARGET_SERVICE,
            "auto": auto_rollback_enabled,
        },
    )


@app.post("/deploy/{name}")
async def deploy(name: str):
    activate_release(name)
    return {"ok": True, "active": get_active_release()}


@app.post("/rollback")
async def rollback():
    active = get_active_release()
    # Prefer last known good, else explicit 'good'
    target = last_good_release if last_good_release else ("good" if "good" in list_releases() else None)
    if not target or target == active:
        raise HTTPException(400, "No rollback candidate")
    activate_release(target)
    return {"ok": True, "active": get_active_release()}


@app.get("/logs", response_class=PlainTextResponse)
async def logs():
    path = Path(LOG_PATH)
    if not path.exists():
        return ""
    # Tail last 200 lines
    lines: List[str] = []
    with path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            lines.append(line.rstrip())
    return "\n".join(lines[-200:])


@app.get("/metrics")
async def get_metrics():
    return JSONResponse(compute_metrics(ROLLBACK_WINDOW_SECONDS))


@app.post("/auto/{enabled}")
async def set_auto(enabled: bool):
    global auto_rollback_enabled
    auto_rollback_enabled = enabled
    return {"auto": auto_rollback_enabled}


@app.get("/slow")
async def slow():
    # Simulate slow handler for latency spike testing
    time.sleep(1.2)
    return {"ok": True, "delay_ms": 1200}


@app.get("/active")
async def active_release():
    return {"active": get_active_release()}


