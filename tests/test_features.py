"""Tests for: IP rate limiting, quotas, API versioning, audit logs, usage_daily rollup,
scheduled health checks and the dashboard."""
import json
import time
from datetime import datetime, timedelta

import pytest


def _wait_for_logs(gw, expected: int, timeout: float = 3.0):
    """Usage records are written in a background task, so give them a moment."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if gw.admin("GET", "/admin/analytics/overview").json()["total_requests"] >= expected:
            return
        time.sleep(0.05)


def _grant(gw, s, *route_ids):
    """Adds routes to the client's allowed list (the PUT replaces the whole list)."""
    current = gw.admin("GET", f"/admin/clients/{s['client_id']}/permissions").json()["route_ids"]
    gw.admin("PUT", f"/admin/clients/{s['client_id']}/permissions", json={"route_ids": current + list(route_ids)})


# ===================================== IP rate limiting =====================================

@pytest.fixture()
def ip_limit(monkeypatch):
    from gateway.config import settings

    def set_limit(limit: int, trust_proxy: bool = False):
        monkeypatch.setattr(settings, "ip_rate_limit", limit)
        monkeypatch.setattr(settings, "ip_rate_window", 3600)
        monkeypatch.setattr(settings, "trust_proxy_headers", trust_proxy)

    return set_limit


def test_ip_rate_limit_blocks_after_limit(gw, ip_limit):
    s = gw.bootstrap()
    ip_limit(3)
    codes = [gw.get("/api/products/1", s["key"]).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert gw.upstream.calls_to("product-svc") == 3


def test_ip_limit_response_has_retry_after_and_reason(gw, ip_limit):
    s = gw.bootstrap()
    ip_limit(1)
    gw.get("/api/products/1", s["key"])
    blocked = gw.get("/api/products/1", s["key"])
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    _wait_for_logs(gw, 2)
    assert gw.admin("GET", "/admin/analytics/overview").json()["block_reasons"] == {"ip_rate_limited": 1}


def test_ip_limit_applies_before_authentication(gw, ip_limit):
    """Key guessing from one address gets cut off, even though every guess is a 401."""
    gw.bootstrap()
    ip_limit(2)
    codes = [gw.get("/api/products/1", f"gw_guess_{i}").status_code for i in range(4)]
    assert codes == [401, 401, 429, 429]


def test_ip_limit_does_not_affect_admin_or_health(gw, ip_limit):
    gw.bootstrap()
    ip_limit(1)
    for _ in range(5):
        assert gw.get("/health").status_code == 200
        assert gw.admin("GET", "/admin/clients").status_code == 200


def test_forwarded_for_header_is_ignored_unless_proxy_is_trusted(gw, ip_limit):
    s = gw.bootstrap()
    ip_limit(2, trust_proxy=False)
    codes = [gw.get("/api/products/1", s["key"], headers={"X-Forwarded-For": f"10.0.0.{i}"}).status_code for i in range(3)]
    assert codes == [200, 200, 429]  # faking the header does not give a fresh allowance


def test_forwarded_for_header_is_used_when_proxy_is_trusted(gw, ip_limit):
    s = gw.bootstrap()
    ip_limit(2, trust_proxy=True)
    a = [gw.get("/api/products/1", s["key"], headers={"X-Forwarded-For": "1.1.1.1"}).status_code for _ in range(3)]
    b = gw.get("/api/products/1", s["key"], headers={"X-Forwarded-For": "2.2.2.2, 10.0.0.1"})
    assert a == [200, 200, 429]
    assert b.status_code == 200  # a different caller IP has its own bucket


def test_backend_sees_real_ip_not_a_spoofed_one(gw):
    s = gw.bootstrap()
    r = gw.get("/api/products/1", s["key"], headers={"X-Forwarded-For": "9.9.9.9"})
    assert r.json()["headers"]["x-forwarded-for"] == "testclient"


# ========================================== Quotas ==========================================

def test_daily_quota(gw):
    s = gw.bootstrap()
    gw.admin("POST", "/admin/quotas", json={"client_id": s["client_id"], "period": "day", "limit": 3})
    rs = [gw.get("/api/products/1", s["key"]) for _ in range(5)]
    assert [r.status_code for r in rs] == [200, 200, 200, 429, 429]
    assert rs[0].headers["X-Quota-Remaining"] == "2"
    assert rs[2].headers["X-Quota-Remaining"] == "0"
    blocked = rs[3]
    assert blocked.headers["X-Quota-Period"] == "day"
    assert 0 < int(blocked.headers["Retry-After"]) <= 86401
    assert blocked.json()["detail"] == "The daily quota has been used up"
    assert gw.upstream.calls_to("product-svc") == 3


def test_route_quota_only_affects_that_route(gw):
    s = gw.bootstrap()
    gw.admin("POST", "/admin/quotas", json={"route_id": s["ids"]["product"]["route_id"], "period": "month", "limit": 2})
    assert [gw.get("/api/products/1", s["key"]).status_code for _ in range(3)] == [200, 200, 429]
    assert gw.get("/api/users/1", s["key"]).status_code == 200


def test_quotas_are_counted_per_client(gw):
    s = gw.bootstrap()
    route_id = s["ids"]["product"]["route_id"]
    gw.admin("POST", "/admin/quotas", json={"route_id": route_id, "period": "day", "limit": 2})
    other = gw.admin("POST", "/admin/clients", json={"name": "app-b"}).json()
    other_key = gw.admin("POST", f"/admin/clients/{other['id']}/keys").json()["api_key"]
    gw.admin("PUT", f"/admin/clients/{other['id']}/permissions", json={"route_ids": [route_id]})

    assert [gw.get("/api/products/1", s["key"]).status_code for _ in range(3)] == [200, 200, 429]
    assert [gw.get("/api/products/1", other_key).status_code for _ in range(3)] == [200, 200, 429]


def test_most_specific_quota_wins(gw):
    s = gw.bootstrap()
    route_id = s["ids"]["product"]["route_id"]
    gw.admin("POST", "/admin/quotas", json={"client_id": s["client_id"], "period": "day", "limit": 100})
    gw.admin("POST", "/admin/quotas", json={"client_id": s["client_id"], "route_id": route_id, "period": "day", "limit": 1})
    assert [gw.get("/api/products/1", s["key"]).status_code for _ in range(2)] == [200, 429]
    assert gw.get("/api/users/1", s["key"]).status_code == 200


def test_disabled_quota_is_ignored(gw):
    s = gw.bootstrap()
    q = gw.admin("POST", "/admin/quotas", json={"client_id": s["client_id"], "period": "day", "limit": 1}).json()
    assert [gw.get("/api/products/1", s["key"]).status_code for _ in range(2)] == [200, 429]
    gw.admin("PATCH", f"/admin/quotas/{q['id']}", json={"enabled": False})
    assert gw.get("/api/products/1", s["key"]).status_code == 200


def test_requests_blocked_by_rate_limit_do_not_use_up_quota(gw):
    s = gw.bootstrap()
    cfg = gw.admin("POST", "/admin/rate-limits", json={"client_id": s["client_id"], "limit": 1, "window_seconds": 3600}).json()
    gw.admin("POST", "/admin/quotas", json={"client_id": s["client_id"], "period": "day", "limit": 3})

    assert gw.get("/api/products/1", s["key"]).status_code == 200  # uses 1 of 3
    assert [gw.get("/api/products/1", s["key"]).status_code for _ in range(5)] == [429] * 5  # rate limited

    gw.admin("PATCH", f"/admin/rate-limits/{cfg['id']}", json={"enabled": False})
    # if the 5 rejected requests had counted, the quota would already be gone
    assert [gw.get("/api/products/1", s["key"]).status_code for _ in range(3)] == [200, 200, 429]


def test_quota_is_enforced_under_concurrency(gw):
    from concurrent.futures import ThreadPoolExecutor

    s = gw.bootstrap()
    gw.admin("POST", "/admin/quotas", json={"client_id": s["client_id"], "period": "day", "limit": 15})
    with ThreadPoolExecutor(max_workers=16) as pool:
        codes = list(pool.map(lambda _: gw.get("/api/products/1", s["key"]).status_code, range(60)))
    assert codes.count(200) == 15 and codes.count(429) == 45


def test_quota_validation(gw):
    s = gw.bootstrap()
    assert gw.admin("POST", "/admin/quotas", json={"period": "day", "limit": 5}).status_code == 422
    assert gw.admin("POST", "/admin/quotas", json={"client_id": s["client_id"], "period": "week", "limit": 5}).status_code == 422
    assert gw.admin("POST", "/admin/quotas", json={"client_id": s["client_id"], "period": "day", "limit": 0}).status_code == 422
    assert gw.admin("POST", "/admin/quotas", json={"client_id": 999, "period": "day", "limit": 5}).status_code == 404
    assert gw.admin("PATCH", "/admin/quotas/999", json={"limit": 5}).status_code == 404


def test_quota_period_windows():
    from gateway.middleware.quota import period_window

    assert period_window("day", datetime(2026, 12, 31, 23, 0, 0)) == ("20261231", 3601)
    assert period_window("month", datetime(2026, 12, 31, 23, 0, 0)) == ("202612", 3601)  # resets on 1 Jan
    label, seconds = period_window("month", datetime(2026, 2, 1, 0, 0, 0))
    assert label == "202602" and seconds == 28 * 86400 + 1


# ======================================= API versioning =====================================

def _v1_route(gw, s, **extra):
    body = {
        "path_prefix": "/api/v1/products", "service_id": s["ids"]["product"]["service_id"],
        "version": "v1", "upstream_prefix": "/api/products", **extra,
    }
    route = gw.admin("POST", "/admin/routes", json=body)
    assert route.status_code == 201, route.text
    _grant(gw, s, route.json()["id"])
    return route.json()


def test_versioned_route_rewrites_path_for_the_backend(gw):
    s = gw.bootstrap()
    _v1_route(gw, s)
    r = gw.get("/api/v1/products/7?x=1", s["key"])
    assert r.status_code == 200
    assert r.json()["path"] == "/api/products/7"  # the backend never sees /v1
    assert r.json()["query"] == "x=1"
    assert r.headers["X-API-Version"] == "v1"
    assert "Deprecation" not in r.headers


def test_deprecated_route_adds_deprecation_and_sunset_headers(gw):
    s = gw.bootstrap()
    _v1_route(gw, s, deprecated=True, sunset_at="2099-06-30")
    r = gw.get("/api/v1/products/1", s["key"])
    assert r.status_code == 200
    assert r.headers["Deprecation"] == "true"
    assert r.headers["Sunset"] == "Tue, 30 Jun 2099 00:00:00 GMT"


def test_retired_version_returns_410_and_does_not_call_backend(gw):
    s = gw.bootstrap()
    yesterday = (datetime.utcnow() - timedelta(days=1)).date().isoformat()
    _v1_route(gw, s, deprecated=True, sunset_at=yesterday)
    r = gw.get("/api/v1/products/1", s["key"])
    assert r.status_code == 410
    assert yesterday in r.json()["detail"]
    assert gw.upstream.calls == []


def test_sunset_day_itself_is_already_retired(gw):
    s = gw.bootstrap()
    _v1_route(gw, s, sunset_at=datetime.utcnow().date().isoformat())
    assert gw.get("/api/v1/products/1", s["key"]).status_code == 410


def test_sunset_can_be_pushed_back_or_cleared(gw):
    s = gw.bootstrap()
    route = _v1_route(gw, s, sunset_at=(datetime.utcnow() - timedelta(days=1)).date().isoformat())
    assert gw.get("/api/v1/products/1", s["key"]).status_code == 410
    patched = gw.admin("PATCH", f"/admin/routes/{route['id']}", json={"sunset_at": None})
    assert patched.json()["sunset_at"] is None
    assert gw.get("/api/v1/products/1", s["key"]).status_code == 200


def test_undeprecating_removes_the_header(gw):
    s = gw.bootstrap()
    route = _v1_route(gw, s, deprecated=True)
    assert gw.get("/api/v1/products/1", s["key"]).headers["Deprecation"] == "true"
    gw.admin("PATCH", f"/admin/routes/{route['id']}", json={"deprecated": False})
    assert "Deprecation" not in gw.get("/api/v1/products/1", s["key"]).headers


def test_unversioned_routes_have_no_version_headers(gw):
    s = gw.bootstrap()
    r = gw.get("/api/products/1", s["key"])
    assert "X-API-Version" not in r.headers and "Sunset" not in r.headers


def test_two_versions_can_point_at_different_paths(gw):
    s = gw.bootstrap()
    _v1_route(gw, s)
    v2 = gw.admin(
        "POST", "/admin/routes",
        json={"path_prefix": "/api/v2/products", "service_id": s["ids"]["product"]["service_id"], "version": "v2"},
    ).json()
    _grant(gw, s, v2["id"])
    assert gw.get("/api/v1/products/1", s["key"]).json()["path"] == "/api/products/1"
    r2 = gw.get("/api/v2/products/1", s["key"])
    assert r2.json()["path"] == "/api/v2/products/1"
    assert r2.headers["X-API-Version"] == "v2"


def test_version_route_validation(gw):
    s = gw.bootstrap()
    base = {"path_prefix": "/api/v9/x", "service_id": s["ids"]["product"]["service_id"]}
    assert gw.admin("POST", "/admin/routes", json={**base, "version": "bad version!"}).status_code == 422
    assert gw.admin("POST", "/admin/routes", json={**base, "upstream_prefix": "no-slash"}).status_code == 422
    assert gw.admin("POST", "/admin/routes", json={**base, "sunset_at": "not-a-date"}).status_code == 422


def test_upstream_path_rewriting():
    from gateway.services.routing_service import RouteInfo

    r = RouteInfo(1, "/api/v1/products", 1, "p", "http://x", 0, upstream_prefix="/api/products")
    assert r.upstream_path("/api/v1/products/5") == "/api/products/5"
    assert r.upstream_path("/api/v1/products") == "/api/products"
    root = RouteInfo(1, "/api/legacy", 1, "p", "http://x", 0, upstream_prefix="/")
    assert root.upstream_path("/api/legacy/x/y") == "/x/y"
    assert root.upstream_path("/api/legacy") == "/"
    plain = RouteInfo(1, "/api/products", 1, "p", "http://x", 0)
    assert plain.upstream_path("/api/products/5") == "/api/products/5"


# ======================================== Audit logs ========================================

def test_admin_changes_are_audited(gw):
    s = gw.bootstrap()
    for action, expected in [("service.create", 3), ("route.create", 3), ("client.create", 1),
                             ("key.create", 1), ("permissions.set", 1)]:
        found = gw.admin("GET", f"/admin/audit-logs?action={action}").json()
        assert found["total"] == expected, action

    gw.admin("PATCH", f"/admin/keys/{s['key_id']}", json={"status": "revoked"})
    revoke = gw.admin("GET", "/admin/audit-logs?action=key.revoke").json()["items"][0]
    assert revoke["resource_type"] == "api_key" and revoke["resource_id"] == s["key_id"]
    assert revoke["details"]["status"] == {"from": "active", "to": "revoked"}
    assert revoke["ip"] == "testclient"


def test_audit_log_never_contains_secrets(gw):
    s = gw.bootstrap()
    token = gw.admin("POST", f"/admin/clients/{s['client_id']}/token").json()["access_token"]
    everything = json.dumps(gw.admin("GET", "/admin/audit-logs?limit=500").json())
    assert s["key"] not in everything
    assert token not in everything
    assert s["key"][:8] in everything  # the prefix is logged, so keys can still be identified
    assert gw.admin("GET", "/admin/audit-logs?action=token.issue").json()["total"] == 1


def test_audit_records_what_changed(gw):
    s = gw.bootstrap()
    svc_id = s["ids"]["product"]["service_id"]
    gw.admin("PATCH", f"/admin/services/{svc_id}", json={"base_url": "http://product-v2:8100"})
    entry = gw.admin("GET", f"/admin/audit-logs?action=service.update&resource_id={svc_id}").json()["items"][0]
    assert entry["details"]["base_url"] == {"from": "http://product-svc:8002", "to": "http://product-v2:8100"}


def test_unchanged_updates_and_failed_requests_are_not_audited(gw):
    s = gw.bootstrap()
    total = lambda: gw.admin("GET", "/admin/audit-logs").json()["total"]  # noqa: E731
    before = total()
    gw.admin("PATCH", f"/admin/clients/{s['client_id']}", json={"status": "active"})  # already active
    gw.admin("POST", "/admin/clients", json={"name": "app-a"})  # 409
    gw.admin("POST", "/admin/services", json={"name": "bad", "base_url": "nope"})  # 422
    gw.admin("PATCH", "/admin/keys/999", json={"status": "revoked"})  # 404
    assert total() == before


def test_audit_log_filters_and_pagination(gw):
    gw.bootstrap()
    page1 = gw.admin("GET", "/admin/audit-logs?limit=4").json()
    page2 = gw.admin("GET", "/admin/audit-logs?limit=4&offset=4").json()
    assert page1["total"] == page2["total"] == 9
    assert len(page1["items"]) == 4
    ids = [i["id"] for i in page1["items"]] + [i["id"] for i in page2["items"]]
    assert ids == sorted(ids, reverse=True) and len(set(ids)) == 8  # newest first, no overlap
    assert gw.admin("GET", "/admin/audit-logs?resource_type=route").json()["total"] == 3


def test_audit_endpoint_requires_admin_key(gw):
    assert gw.client.get("/admin/audit-logs").status_code == 401


def test_audit_covers_rate_limits_quotas_and_routes(gw):
    s = gw.bootstrap()
    cfg = gw.admin("POST", "/admin/rate-limits", json={"client_id": s["client_id"], "limit": 5}).json()
    gw.admin("PATCH", f"/admin/rate-limits/{cfg['id']}", json={"limit": 9})
    q = gw.admin("POST", "/admin/quotas", json={"client_id": s["client_id"], "period": "day", "limit": 5}).json()
    gw.admin("PATCH", f"/admin/quotas/{q['id']}", json={"limit": 6})
    gw.admin("PATCH", f"/admin/routes/{s['ids']['user']['route_id']}", json={"enabled": False})
    actions = {i["action"] for i in gw.admin("GET", "/admin/audit-logs?limit=500").json()["items"]}
    assert {"rate_limit.create", "rate_limit.update", "quota.create", "quota.update", "route.update"} <= actions
    upd = gw.admin("GET", "/admin/audit-logs?action=rate_limit.update").json()["items"][0]
    assert upd["details"]["limit"] == {"from": 5, "to": 9}


# ================================== usage_daily rollup ======================================

def test_rollup_builds_daily_usage_and_can_be_repeated(gw):
    s = gw.bootstrap()
    gw.admin("POST", "/admin/rate-limits", json={"client_id": s["client_id"], "limit": 2, "window_seconds": 3600})
    for _ in range(3):
        gw.get("/api/products/1", s["key"])  # 2 allowed, 1 rate limited
    gw.get("/api/products/1", "gw_bad")  # 401, no client
    _wait_for_logs(gw, 4)

    result = gw.admin("POST", "/admin/analytics/rollup").json()
    assert result["rows_written"] == 2  # (client, route) and (no client, no route)

    today = datetime.utcnow().date().isoformat()
    daily = gw.admin("GET", "/admin/analytics/daily?days=3").json()
    assert len(daily) == 1 and daily[0]["day"] == today
    assert daily[0]["total_requests"] == 4
    assert daily[0]["blocked_requests"] == 2
    assert daily[0]["error_requests"] == 0
    assert daily[0]["avg_response_time_ms"] is not None

    gw.admin("POST", "/admin/analytics/rollup")  # run it again: no double counting
    assert gw.admin("GET", "/admin/analytics/daily?days=3").json()[0]["total_requests"] == 4

    gw.admin("PATCH", f"/admin/rate-limits/1", json={"enabled": False})
    gw.get("/api/products/1", s["key"])
    _wait_for_logs(gw, 5)
    gw.admin("POST", "/admin/analytics/rollup")  # picks up the new request
    assert gw.admin("GET", "/admin/analytics/daily?days=3").json()[0]["total_requests"] == 5


def test_daily_usage_can_be_filtered_by_client_and_route(gw):
    s = gw.bootstrap()
    gw.get("/api/products/1", s["key"])
    gw.get("/api/products/2", s["key"])
    gw.get("/api/users/1", s["key"])
    gw.get("/api/products/1", "gw_bad")
    _wait_for_logs(gw, 4)
    gw.admin("POST", "/admin/analytics/rollup")

    def total(query: str) -> int:
        rows = gw.admin("GET", f"/admin/analytics/daily?days=1&{query}").json()
        return rows[0]["total_requests"] if rows else 0

    assert total("") == 4
    assert total(f"client_id={s['client_id']}") == 3
    assert total(f"route_id={s['ids']['product']['route_id']}") == 2
    assert total("client_id=0") == 1  # the unauthenticated request
    assert total("client_id=999") == 0


def test_rollup_of_a_specific_day_and_audit_entry(gw):
    gw.bootstrap()
    r = gw.admin("POST", "/admin/analytics/rollup?day=2020-01-01")
    assert r.json() == {"day": "2020-01-01", "rows_written": 0}
    assert gw.admin("GET", "/admin/audit-logs?action=usage.rollup").json()["total"] == 1
    assert gw.admin("POST", "/admin/analytics/rollup?day=not-a-date").status_code == 422


def _old_log(created_at, status=200, latency=10.0, blocked=False):
    from gateway.database.models import RequestLog

    return RequestLog(
        client_id=1, route_id=1, service_name="svc", method="GET", path="/api/x",
        status_code=status, latency_ms=latency, blocked=blocked, created_at=created_at,
    )


def test_prune_rolls_up_old_logs_before_deleting_them(gw):
    from sqlalchemy import func, select

    from gateway.database.connection import SessionLocal
    from gateway.database.models import RequestLog, UsageDaily, utcnow
    from gateway.services.usage_service import prune_logs

    old = utcnow() - timedelta(days=40)
    with SessionLocal() as db:
        db.add_all([_old_log(old) for _ in range(3)] + [_old_log(old, status=500, latency=30.0)])
        db.add(_old_log(utcnow()))  # recent, must survive
        db.commit()

        assert prune_logs(db, 0) == 0  # retention off: nothing is deleted
        assert db.scalar(select(func.count(RequestLog.id))) == 5

        assert prune_logs(db, 30) == 4
        assert db.scalar(select(func.count(RequestLog.id))) == 1

        row = db.scalar(select(UsageDaily).where(UsageDaily.day == old.date()))
        assert (row.total_requests, row.error_requests, row.forwarded_requests) == (4, 1, 4)
        assert row.total_latency_ms == 60.0  # the totals outlive the raw rows


def test_usage_job_refreshes_today_and_prunes(gw):
    from sqlalchemy import func, select

    from gateway.database.connection import SessionLocal
    from gateway.database.models import RequestLog, UsageDaily, utcnow
    from gateway.services.usage_service import run_usage_job

    s = gw.bootstrap()
    gw.get("/api/products/1", s["key"])
    _wait_for_logs(gw, 1)
    with SessionLocal() as db:
        db.add(_old_log(utcnow() - timedelta(days=10)))
        db.commit()
        run_usage_job(db, retention_days=5)
        assert db.scalar(select(func.count(RequestLog.id))) == 1  # the 10 day old row is gone
        assert db.scalar(select(func.sum(UsageDaily.total_requests)).where(UsageDaily.day == utcnow().date())) == 1


# ================================= scheduled health checks ==================================

def test_health_checks_report_up_and_down(gw):
    gw.bootstrap()
    assert gw.get("/health").json()["backends"] == {}  # nothing has run yet
    first = gw.admin("POST", "/admin/health/backends/check").json()
    assert {n: v["status"] for n, v in first.items()} == {"product": "up", "user": "up", "order": "up"}

    gw.upstream.mode["order-svc"] = "down"
    gw.upstream.mode["user-svc"] = "timeout"
    gw.upstream.mode["product-svc"] = "error500"
    second = gw.admin("POST", "/admin/health/backends/check").json()
    assert second["order"]["status"] == "down" and second["order"]["error"] == "ConnectError"
    assert second["user"]["error"] == "ReadTimeout"
    assert second["product"]["error"] == "HTTP 500"
    assert gw.get("/health").json()["backends"]["order"]["status"] == "down"
    assert gw.admin("GET", "/admin/health/backends").json()["order"]["status"] == "down"


def test_health_check_uses_each_services_health_path(gw):
    s = gw.bootstrap()
    gw.admin("PATCH", f"/admin/services/{s['ids']['product']['service_id']}", json={"health_path": "/ping"})
    gw.admin("POST", "/admin/health/backends/check")
    paths = {(c.url.host, c.url.path) for c in gw.upstream.calls}
    assert ("product-svc", "/ping") in paths and ("user-svc", "/health") in paths


def test_disabled_services_are_not_checked(gw):
    s = gw.bootstrap()
    gw.admin("PATCH", f"/admin/services/{s['ids']['order']['service_id']}", json={"status": "disabled"})
    result = gw.admin("POST", "/admin/health/backends/check").json()
    assert "order" not in result
    assert gw.upstream.calls_to("order-svc") == 0


def test_failed_health_checks_open_the_circuit_and_recovery_closes_it(gw):
    s = gw.bootstrap()
    gw.upstream.mode["product-svc"] = "down"
    for _ in range(3):  # circuit breaker threshold is 3 in the test config
        gw.admin("POST", "/admin/health/backends/check")
    assert gw.get("/health").json()["circuits"]["product"] == "open"

    calls_before = gw.upstream.calls_to("product-svc")
    assert gw.get("/api/products/1", s["key"]).status_code == 503  # rejected without calling the backend
    assert gw.upstream.calls_to("product-svc") == calls_before

    gw.upstream.mode["product-svc"] = "ok"
    gw.admin("POST", "/admin/health/backends/check")  # a good check closes the circuit straight away
    assert gw.get("/health").json()["circuits"]["product"] == "closed"
    assert gw.get("/api/products/1", s["key"]).status_code == 200


def test_health_check_endpoints_require_admin_key(gw):
    assert gw.client.get("/admin/health/backends").status_code == 401
    assert gw.client.post("/admin/health/backends/check").status_code == 401


# ========================================= Dashboard ========================================

def test_dashboard_page_is_served(gw):
    r = gw.client.get("/dashboard")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "API Gateway Dashboard" in r.text
    assert "test-admin" not in r.text  # the page never contains the admin key


def test_dashboard_data_needs_the_admin_key(gw):
    # the page is public but every endpoint it calls is protected
    for path in ["/admin/analytics/overview", "/admin/analytics/routes", "/admin/analytics/daily", "/admin/audit-logs"]:
        assert gw.client.get(path).status_code == 401, path
        assert gw.admin("GET", path).status_code == 200, path
