import time


class CircuitBreaker:
    """Stops calling a backend that keeps failing, so we fail fast instead of piling up timeouts.

    closed    -> normal. After `threshold` failures in a row the circuit opens.
    open      -> requests are rejected immediately, until `reset_seconds` have passed.
    half_open -> one trial request is let through. Success closes the circuit, failure opens it again.

    Everything runs on the asyncio event loop thread, so no locks are needed.
    """

    def __init__(self, threshold: int, reset_seconds: float) -> None:
        self.threshold = threshold
        self.reset_seconds = reset_seconds
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self._probe_in_flight = False

    def allow(self) -> bool:
        if self.state == "closed":
            return True
        if self.state == "open":
            if time.monotonic() - self.opened_at >= self.reset_seconds:
                self.state = "half_open"
                self._probe_in_flight = True
                return True
            return False
        # half_open: only one trial request at a time
        if self._probe_in_flight:
            return False
        self._probe_in_flight = True
        return True

    def record_success(self) -> None:
        self.state = "closed"
        self.failures = 0
        self._probe_in_flight = False

    def record_failure(self) -> None:
        self._probe_in_flight = False
        self.failures += 1
        if self.state == "half_open" or self.failures >= self.threshold:
            self.state = "open"
            self.opened_at = time.monotonic()


class BreakerRegistry:
    def __init__(self, threshold: int, reset_seconds: float) -> None:
        self._threshold = threshold
        self._reset = reset_seconds
        self._breakers: dict[str, CircuitBreaker] = {}

    def get(self, service_name: str) -> CircuitBreaker:
        if service_name not in self._breakers:
            self._breakers[service_name] = CircuitBreaker(self._threshold, self._reset)
        return self._breakers[service_name]

    def states(self) -> dict[str, str]:
        return {name: b.state for name, b in self._breakers.items()}
