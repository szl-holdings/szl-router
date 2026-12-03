"""Token buckets keyed on operator key and caller IP. Over limit => 429 + Retry-After, never 5xx.

Memory is bounded: a bucket that has refilled to `burst` is indistinguishable from an
absent one, so such entries are pruned. If the table is still at `max_keys` after pruning
(e.g. an IP-rotation flood), NEW keys are refused (429) rather than evicting a live,
partially-drained bucket, which would hand that caller a fresh burst.
"""
from __future__ import annotations
import math, time

class TokenBuckets:
    def __init__(self, rate_per_min: int, burst: int, clock=time.monotonic, max_keys: int = 100_000):
        self.rate = max(rate_per_min, 1) / 60.0
        self.burst = max(burst, 1)
        self.clock = clock
        self.max_keys = max(int(max_keys), 2)
        self._b: dict[tuple, tuple[float, float]] = {}

    def _prune(self, now: float) -> None:
        full = [k for k, (tokens, t) in self._b.items() if tokens + (now - t) * self.rate >= self.burst]
        for k in full:
            del self._b[k]

    def take(self, operator_key: str, ip: str) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds). Both the key bucket and the IP bucket must have a token."""
        now = self.clock()
        ks = [("k", operator_key), ("ip", ip)]
        new = sum(1 for k in ks if k not in self._b)
        if new and len(self._b) + new > self.max_keys:
            self._prune(now)
            if len(self._b) + sum(1 for k in ks if k not in self._b) > self.max_keys:
                return False, max(1, math.ceil(1.0 / self.rate))
        state = {}
        for k in ks:
            tokens, t = self._b.get(k, (float(self.burst), now))
            state[k] = (min(self.burst, tokens + (now - t) * self.rate), now)
        for k in ks:
            if state[k][0] < 1.0:
                return False, max(1, math.ceil((1.0 - state[k][0]) / self.rate))
        for k in ks:
            self._b[k] = (state[k][0] - 1.0, now)
        return True, 0
