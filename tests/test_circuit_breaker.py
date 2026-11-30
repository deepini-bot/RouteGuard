import time

from gateway.routing.circuit_breaker import CircuitBreaker


def test_opens_after_threshold_failures():
    cb = CircuitBreaker(threshold=3, reset_seconds=60)
    for _ in range(2):
        cb.record_failure()
    assert cb.allow()
    cb.record_failure()
    assert cb.state == "open"
    assert not cb.allow()


def test_success_resets_failure_count():
    cb = CircuitBreaker(threshold=3, reset_seconds=60)
    cb.record_failure()
    cb.record_failure()
    cb.record_success()
    cb.record_failure()
    assert cb.state == "closed"


def test_half_open_allows_single_probe_then_closes_on_success():
    cb = CircuitBreaker(threshold=1, reset_seconds=0.05)
    cb.record_failure()
    assert not cb.allow()
    time.sleep(0.06)
    assert cb.allow()  # the trial request
    assert not cb.allow()  # everyone else still waits
    cb.record_success()
    assert cb.state == "closed" and cb.allow()


def test_half_open_failure_opens_again():
    cb = CircuitBreaker(threshold=1, reset_seconds=0.05)
    cb.record_failure()
    time.sleep(0.06)
    assert cb.allow()
    cb.record_failure()
    assert cb.state == "open" and not cb.allow()
