import asyncio
import logging
import time
from datetime import datetime, timezone

import httpx
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select

from gateway.config import settings
from gateway.database.connection import SessionLocal
from gateway.database.models import Service

log = logging.getLogger("gateway.health")


def _load_services() -> list[tuple[str, str, str]]:
    with SessionLocal() as db:
        rows = db.scalars(select(Service).where(Service.status == "active")).all()
        return [(s.name, s.base_url, s.health_path or "/health") for s in rows]


async def _check_one(http: httpx.AsyncClient, name: str, base_url: str, path: str) -> tuple[str, dict]:
    started = time.perf_counter()
    error = None
    try:
        response = await http.get(base_url.rstrip("/") + path, timeout=settings.health_check_timeout)
        ok = response.status_code < 500
        if not ok:
            error = f"HTTP {response.status_code}"
    except httpx.HTTPError as exc:
        ok = False
        error = type(exc).__name__
    return name, {
        "status": "up" if ok else "down",
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        "error": error,
    }


async def check_services(app) -> dict:
    """Calls every active service's health URL and updates app.state.backend_health.

    The result also feeds the circuit breakers: a failed check counts as a failure, and a good
    check closes a breaker that is open (so we recover without waiting for real traffic to try).
    """
    services = await run_in_threadpool(_load_services)
    results = await asyncio.gather(*[_check_one(app.state.http, n, u, p) for n, u, p in services])

    health = {name: result for name, result in results}
    for name, result in health.items():
        breaker = app.state.breakers.get(name)
        if result["status"] == "down":
            breaker.record_failure()
        elif breaker.state != "closed":
            breaker.record_success()

    app.state.backend_health = health  # services that were removed or disabled drop out here
    return health
