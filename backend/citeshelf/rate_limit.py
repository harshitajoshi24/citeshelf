"""Thread-safe sliding-window rate limiter."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    reset_at: int
    retry_after: int


class SlidingWindowRateLimiter:
    """Tracks request timestamps per key over a rolling time window."""

    def __init__(self, window_seconds: int = 60) -> None:
        self._window = float(window_seconds)
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}
        self._ops = 0

    def check(self, key: str, limit: int) -> RateLimitResult:
        now = time.monotonic()
        wall_now = time.time()
        cutoff = now - self._window

        with self._lock:
            self._ops += 1
            if self._ops % 512 == 0:
                self._prune(cutoff)

            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = deque()
                self._buckets[key] = bucket

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= limit:
                oldest = bucket[0]
                wait = max(1, math.ceil((oldest + self._window) - now))
                return RateLimitResult(
                    allowed=False,
                    limit=limit,
                    remaining=0,
                    reset_at=int(wall_now + wait),
                    retry_after=wait,
                )

            bucket.append(now)
            remaining = max(0, limit - len(bucket))
            oldest = bucket[0]
            reset_in = max(1, math.ceil((oldest + self._window) - now))
            return RateLimitResult(
                allowed=True,
                limit=limit,
                remaining=remaining,
                reset_at=int(wall_now + reset_in),
                retry_after=0,
            )

    def _prune(self, cutoff: float) -> None:
        stale_keys = [k for k, q in self._buckets.items() if not q or q[-1] <= cutoff]
        for key in stale_keys:
            del self._buckets[key]
