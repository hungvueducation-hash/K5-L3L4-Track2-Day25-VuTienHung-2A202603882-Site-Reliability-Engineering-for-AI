"""Gateway reliability policy (Parts B and C).

The frozen gateway (vlab/gateway.py) calls these hooks on every request. Every
decision here reacts only to the signals the gateway passes in. The reasons for
each value, with measurements, are in REPORT.md.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",
    "max_attempts": 3,               # total tries per model
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 12,              # 6 decode slots + a short queue (C)
    "tenant_rate_per_s": 10.0,       # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 12,              # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
}

BACKOFF_BASE_S = 0.05
BACKOFF_CAP_S = 0.4
RETRY_AFTER_CAP_S = 2.0
DECODE_SLOTS = 6                     # main-large capacity, from the provider's documented limits
TTFT_TARGET_MS = 800.0
RETRYABLE = frozenset({429, 500, 502, 503, 504})


# B1 · Retry with backoff
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry)."""
    if retry_after_s is not None:
        # Never come back earlier than asked (up to the cap); jitter spreads the herd.
        return min(retry_after_s, RETRY_AFTER_CAP_S) + rng.uniform(0.0, 0.1)
    # Exponential backoff with full jitter.
    return rng.uniform(0.0, min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** (attempt - 1)))


def is_retryable(status: int) -> bool:
    """Transient statuses only; other 4xx fail the same way on every try."""
    return status in RETRYABLE


# B2 · Circuit breaker (one instance per model)
class CircuitBreaker:
    """closed -> open after N consecutive failures -> half-open after `reset_s`
    (one probe) -> closed on success / open again on failure."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open" and now() - self.opened_at >= self.reset_s:
                self.state = "half-open"
                return True          # the single probe
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.state = "closed"
                self.failures = 0
                return
            self.failures += 1
            if self.state == "half-open" or (
                    self.state == "closed" and self.failures >= self.failure_threshold):
                self.state = "open"
                self.opened_at = now()


# C1 · Per-tenant token bucket
class TokenBucket:
    """Requests-per-second limit for one tenant, thread-safe."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.tokens = float(burst)
        self.updated = now()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            self.tokens = min(self.burst, self.tokens + (t - self.updated) * self.rate_per_s)
            self.updated = t
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# C2 · Admission control / load shedding
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Reject early when the request would very likely miss the TTFT target."""
    if inflight >= CONFIG["max_inflight"]:
        return True
    # Latency is already over target: stop queueing behind busy slots. Requiring
    # busy slots prevents a stale p95 from rejecting traffic on an idle gateway.
    return (recent_p95_ttft_ms is not None and recent_p95_ttft_ms > TTFT_TARGET_MS
            and inflight >= DECODE_SLOTS)


def now() -> float:
    return time.monotonic()
