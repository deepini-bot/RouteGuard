from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from gateway.api.deps import require_admin
from gateway.database.connection import get_db
from gateway.database.models import Client, utcnow
from gateway.services import analytics_service, audit_service as audit, usage_service

router = APIRouter(prefix="/admin/analytics", tags=["analytics"], dependencies=[Depends(require_admin)])


@router.get("/overview")
def overview(minutes: int = Query(default=15, ge=1, le=1440), db: Session = Depends(get_db)):
    return analytics_service.overview(db, minutes)


@router.get("/clients/{client_id}")
def client_usage(client_id: int, db: Session = Depends(get_db)):
    if db.get(Client, client_id) is None:
        raise HTTPException(404, "Client not found")
    return analytics_service.client_usage(db, client_id)


@router.get("/routes")
def route_usage(db: Session = Depends(get_db)):
    return analytics_service.route_usage(db)


@router.get("/daily")
def daily_usage(
    days: int = Query(default=7, ge=1, le=366),
    client_id: int | None = None,
    route_id: int | None = None,
    db: Session = Depends(get_db),
):
    """Per-day totals from the usage_daily table (fast, and still there after old logs are pruned)."""
    return usage_service.daily_series(db, days, client_id, route_id)


@router.post("/rollup")
def run_rollup(request: Request, day: date | None = None, db: Session = Depends(get_db)):
    """Rebuilds usage_daily for one day (default: today) right now. Safe to repeat."""
    target = day or utcnow().date()
    rows = usage_service.rollup_day(db, target)
    audit.record(db, request, "usage.rollup", "usage_daily", None, {"day": target.isoformat(), "rows": rows})
    db.commit()
    return {"day": target.isoformat(), "rows_written": rows}
