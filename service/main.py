from __future__ import annotations

import os
import numpy as np
import time
import json
from pathlib import Path
from typing import Dict, Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

np.random.seed(42)

LOG_DIR = Path(os.getenv("SERVICE_LOG_DIR", "/var/log/service"))
LOG_DIR.mkdir(parents=True, exist_ok=True)
ACCESS_LOG = LOG_DIR / "access.json.log"

ACTIVE_STATE = LOG_DIR / "active.json"

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

app = FastAPI()


def get_active_state() -> Dict[str, Any]:
    if ACTIVE_STATE.exists():
        try:
            return json.loads(ACTIVE_STATE.read_text())
        except Exception:
            pass
    # default to good release
    return {"release": "good"}


def set_active_state(name: str) -> None:
    # only persist the chosen release; delay becomes per-request
    ACTIVE_STATE.write_text(json.dumps({"release": name}))


def read_file_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""


def log_access(request: Request, status: int, req_time: float, msg: str = "") -> None:
    try:
        data: Dict[str, Any] = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.gmtime()),
            "remote": request.client.host if request.client else "",
            "method": request.method,
            "uri": request.url.path,
            "status": status,
            "bytes": 0,
            "referer": request.headers.get("referer", ""),
            "ua": request.headers.get("user-agent", ""),
            "req_time": round(req_time, 3),
            "up_time": None,
            "msg": msg,
        }
        with ACCESS_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(data) + "\n")
    except Exception:
        pass


@app.middleware("http")
async def access_logger(request: Request, call_next):
    start = time.perf_counter()
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception:
        status = 500
        raise
    finally:
        elapsed = time.perf_counter() - start
        log_access(request, status, elapsed)
    return response


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    state = get_active_state()
    release = state.get("release", "good")
    # Per-request delay based on current release
    delay_ms = int(np.random.randint(0, 240)) if release == "good" else int(np.random.randint(120, 800))
    # Occasionally emit synthetic 500s for bad release (after applying delay once)
    if release == "bad" and (np.random.rand() < 0.65):
        start = time.perf_counter()
        time.sleep(delay_ms / 1000.0)
        elapsed = time.perf_counter() - start
        log_access(request, 500, elapsed, msg="synthetic error: bad release")
        return JSONResponse({"error": "synthetic"}, status_code=500)
    if delay_ms > 0:
        time.sleep(delay_ms / 1000.0)
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "active": release,
            "delay_ms": delay_ms,
        },
    )


@app.post("/admin/release/{name}")
async def admin_release(name: str):
    set_active_state(name)
    return {"ok": True, "active": name}


@app.get("/admin/state")
async def admin_state():
    state = get_active_state()
    return {"release": state.get("release", "good")}


@app.get("/500")
async def five_hundred():
    return JSONResponse({"error": "simulated"}, status_code=500)


