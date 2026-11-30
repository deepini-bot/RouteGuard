import logging
from datetime import date, datetime, time, timedelta

from sqlalchemy import case, delete, func, select
from sqlalchemy.orm import Session

from gateway.database.models import RequestLog, UsageDaily, utcnow

log = logging.getLogger("gateway.usage")


def rollup_day(db: Session, day: date) -> int:
    """Rebuilds usage_daily for one UTC day from request_logs. Safe to run again and again:
    it replaces the day's rows, so there is no double counting. Returns the number of rows written.
    """
    start = datetime.combine(day, time.min)
    end = start + timedelta(days=1)

    client = func.coalesce(RequestLog.client_id, 0)
    route = func.coalesce(RequestLog.route_id, 0)
    rows = db.execute(
        select(
            client.label("client_id"),
            route.label("route_id"),
            func.count(RequestLog.id),
            func.sum(case((RequestLog.blocked.is_(True), 1), else_=0)),
            func.sum(case((RequestLog.status_code >= 500, 1), else_=0)),
            func.sum(case((RequestLog.blocked.is_(False), 1), else_=0)),
            func.sum(case((RequestLog.blocked.is_(False), RequestLog.latency_ms), else_=0.0)),
        )
        .where(RequestLog.created_at >= start, RequestLog.created_at < end)
        .group_by(client, route)
    ).all()

    db.execute(delete(UsageDaily).where(UsageDaily.day == day))
    db.add_all(
        UsageDaily(
            day=day, client_id=int(c), route_id=int(r), total_requests=int(total),
            blocked_requests=int(blocked or 0), error_requests=int(errors or 0),
            forwarded_requests=int(forwarded or 0), total_latency_ms=float(latency or 0.0),
        )
        for c, r, total, blocked, errors, forwarded, latency in rows
    )
    db.commit()
    return len(rows)


def prune_logs(db: Session, retention_days: int) -> int:
    """Deletes request_logs older than `retention_days`, after making sure those days are rolled up.

    Rolling up first means nothing is lost: the daily totals stay, only the raw rows go.
    Returns the number of log rows deleted.
    """
    if retention_days <= 0:
        return 0
    cutoff_day = utcnow().date() - timedelta(days=retention_days)
    cutoff = datetime.combine(cutoff_day, time.min)

    oldest = db.scalar(select(func.min(RequestLog.created_at)))
    if oldest is None or oldest >= cutoff:
        return 0

    day = oldest.date()
    while day < cutoff_day:
        rollup_day(db, day)
        day += timedelta(days=1)

    result = db.execute(delete(RequestLog).where(RequestLog.created_at < cutoff))
    db.commit()
    return result.rowcount or 0


def run_usage_job(db: Session, retention_days: int) -> None:
    """The periodic job: refresh yesterday (late rows) and today (partial), then prune old logs."""
    today = utcnow().date()
    rollup_day(db, today - timedelta(days=1))
    rollup_day(db, today)
    deleted = prune_logs(db, retention_days)
    if deleted:
        log.info("Pruned %s old request log rows", deleted)


def daily_series(db: Session, days: int, client_id: int | None = None, route_id: int | None = None) -> list[dict]:
    """Totals per day from usage_daily, optionally for one client and/or route."""
    since = utcnow().date() - timedelta(days=days - 1)
    stmt = (
        select(
            UsageDaily.day,
            func.sum(UsageDaily.total_requests),
            func.sum(UsageDaily.blocked_requests),
            func.sum(UsageDaily.error_requests),
            func.sum(UsageDaily.forwarded_requests),
            func.sum(UsageDaily.total_latency_ms),
        )
        .where(UsageDaily.day >= since)
        .group_by(UsageDaily.day)
        .order_by(UsageDaily.day)
    )
    if client_id is not None:
        stmt = stmt.where(UsageDaily.client_id == client_id)
    if route_id is not None:
        stmt = stmt.where(UsageDaily.route_id == route_id)

    return [
        {
            "day": d.isoformat() if hasattr(d, "isoformat") else str(d),
            "total_requests": int(total),
            "blocked_requests": int(blocked or 0),
            "error_requests": int(errors or 0),
            "avg_response_time_ms": round(float(latency) / forwarded, 2) if forwarded else None,
        }
        for d, total, blocked, errors, forwarded, latency in db.execute(stmt).all()
    ]
