from collections import Counter
from datetime import timedelta

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from gateway.database.models import RequestLog, Route, utcnow

# All of these are SQL aggregations (GROUP BY / COUNT / AVG), so the database does the work.
_is_error = func.sum(case((RequestLog.status_code >= 500, 1), else_=0))
_is_blocked = func.sum(case((RequestLog.blocked.is_(True), 1), else_=0))
# Latency only makes sense for requests that actually went to a backend
_avg_latency = func.avg(case((RequestLog.blocked.is_(False), RequestLog.latency_ms)))


def _r(value, digits: int = 2):
    return round(float(value), digits) if value is not None else None


def overview(db: Session, minutes: int = 15) -> dict:
    total, blocked, avg_latency = db.execute(
        select(func.count(RequestLog.id), _is_blocked, _avg_latency)
    ).one()
    total = total or 0

    per_service = db.execute(
        select(RequestLog.service_name, func.count(RequestLog.id), _is_error, _avg_latency)
        .where(RequestLog.service_name.is_not(None), RequestLog.blocked.is_(False))
        .group_by(RequestLog.service_name)
    ).all()

    block_reasons = db.execute(
        select(RequestLog.block_reason, func.count(RequestLog.id))
        .where(RequestLog.blocked.is_(True))
        .group_by(RequestLog.block_reason)
    ).all()

    # Requests per minute over the last N minutes (bucketed in Python so it works on any database)
    since = utcnow() - timedelta(minutes=minutes)
    stamps = db.scalars(select(RequestLog.created_at).where(RequestLog.created_at >= since)).all()
    buckets = Counter(ts.replace(second=0, microsecond=0) for ts in stamps)

    return {
        "total_requests": total,
        "blocked_requests": int(blocked or 0),
        "avg_response_time_ms": _r(avg_latency),
        "block_reasons": {reason or "unknown": n for reason, n in block_reasons},
        "services": [
            {
                "service": name,
                "requests": n,
                "errors": int(errors or 0),
                "error_rate": _r((errors or 0) / n, 4),
                "avg_response_time_ms": _r(lat),
            }
            for name, n, errors, lat in per_service
        ],
        "requests_per_minute": {
            "window_minutes": minutes,
            "average": round(len(stamps) / minutes, 2),
            "series": [{"minute": m.isoformat(), "requests": n} for m, n in sorted(buckets.items())],
        },
    }


def client_usage(db: Session, client_id: int) -> dict:
    where = RequestLog.client_id == client_id
    total, blocked, avg_latency = db.execute(
        select(func.count(RequestLog.id), _is_blocked, _avg_latency).where(where)
    ).one()

    statuses = db.execute(
        select(RequestLog.status_code, func.count(RequestLog.id)).where(where).group_by(RequestLog.status_code)
    ).all()

    top = db.execute(
        select(Route.path_prefix, func.count(RequestLog.id).label("n"))
        .join(Route, Route.id == RequestLog.route_id)
        .where(where)
        .group_by(Route.path_prefix)
        .order_by(func.count(RequestLog.id).desc())
        .limit(10)
    ).all()

    return {
        "client_id": client_id,
        "total_requests": total or 0,
        "blocked_requests": int(blocked or 0),
        "avg_response_time_ms": _r(avg_latency),
        "status_codes": {str(code): n for code, n in sorted(statuses)},
        "top_endpoints": [{"route": prefix, "requests": n} for prefix, n in top],
    }


def route_usage(db: Session) -> list[dict]:
    rows = db.execute(
        select(Route.path_prefix, func.count(RequestLog.id), _is_blocked, _is_error, _avg_latency)
        .join(Route, Route.id == RequestLog.route_id)
        .group_by(Route.path_prefix)
        .order_by(func.count(RequestLog.id).desc())
    ).all()
    return [
        {
            "route": prefix,
            "requests": n,
            "blocked": int(blocked or 0),
            "errors": int(errors or 0),
            "avg_response_time_ms": _r(lat),
        }
        for prefix, n, blocked, errors, lat in rows
    ]
