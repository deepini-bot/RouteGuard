import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from redis.asyncio import Redis
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from gateway.config import settings
from gateway.database.models import Quota, utcnow
from gateway.errors import GatewayError

log = logging.getLogger("gateway.quota")

# Counts requests per client per period. It checks the limit BEFORE counting,
# so rejected requests do not use up quota.
_LUA = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local used = tonumber(redis.call('GET', key) or '0')
if used >= limit then
  return {0, 0}
end
used = redis.call('INCR', key)
if used == 1 then
  redis.call('EXPIRE', key, ttl)
end
return {1, limit - used}
"""


@dataclass
class QuotaPolicy:
    quota_id: int
    period: str  # "day" | "month"
    limit: int


@dataclass
class QuotaResult:
    allowed: bool
    limit: int
    remaining: int
    period: str
    reset_seconds: int

    def headers(self) -> dict[str, str]:
        headers = {
            "X-Quota-Limit": str(self.limit),
            "X-Quota-Remaining": str(self.remaining),
            "X-Quota-Period": self.period,
        }
        if not self.allowed:
            headers["Retry-After"] = str(self.reset_seconds)
        return headers


def resolve_quota(db: Session, client_id: int, route_id: int) -> QuotaPolicy | None:
    """Most specific quota wins: client+route, then client, then route. None means no quota."""
    rows = db.scalars(
        select(Quota).where(
            Quota.enabled.is_(True),
            or_(Quota.client_id == client_id, Quota.client_id.is_(None)),
            or_(Quota.route_id == route_id, Quota.route_id.is_(None)),
        )
    ).all()

    def specificity(q: Quota) -> int:
        return (2 if q.client_id == client_id else 0) + (1 if q.route_id == route_id else 0)

    candidates = [q for q in rows if specificity(q) > 0]
    if not candidates:
        return None
    best = max(candidates, key=specificity)
    return QuotaPolicy(best.id, best.period, best.limit)


def period_window(period: str, now: datetime) -> tuple[str, int]:
    """Returns (label for the current period, seconds until it resets). All in UTC."""
    if period == "day":
        label = now.strftime("%Y%m%d")
        reset = datetime(now.year, now.month, now.day) + timedelta(days=1)
    else:
        label = now.strftime("%Y%m")
        reset = datetime(now.year + 1, 1, 1) if now.month == 12 else datetime(now.year, now.month + 1, 1)
    return label, max(1, int((reset - now).total_seconds()) + 1)


class QuotaChecker:
    def __init__(self, redis: Redis) -> None:
        self._script = redis.register_script(_LUA)

    async def check(self, client_id: int, policy: QuotaPolicy, now: datetime | None = None) -> QuotaResult:
        now = now or utcnow()
        label, seconds_left = period_window(policy.period, now)
        key = f"quota:{policy.quota_id}:{client_id}:{label}"
        # keep the counter a little past the period end, then Redis deletes it
        allowed, remaining = await self._script(keys=[key], args=[policy.limit, seconds_left + 3600])
        return QuotaResult(bool(allowed), policy.limit, int(remaining), policy.period, seconds_left)


async def enforce_quota(checker: QuotaChecker, client_id: int, policy: QuotaPolicy | None) -> QuotaResult | None:
    """Returns None when there is no quota, or when Redis is down and we fail open."""
    if policy is None:
        return None
    try:
        return await checker.check(client_id, policy)
    except Exception:
        log.exception("Quota check unavailable")
        if settings.rate_limit_fail_open:
            return None
        raise GatewayError(503, "Quota service unavailable", "rate_limiter_down")
