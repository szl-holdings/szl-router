"""Token buckets keyed on operator key and caller IP. Over limit => 429 + Retry-After, never 5xx."""
from __future__ import annotations
import math, time

class TokenBuckets:
    def __init__(self, rate_per_min: int, burst: int, clock=time.monotonic):
        self.rate = max(rate_per_min, 1) / 60.0
        self.burst = max(burst, 1)
        self.clock = clock
        self._b: dict[tuple, tuple[float, float]] = {}

    def take(self, operator_key: str, ip: str) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds). Both the key bucket and the IP bucket must have a token."""
        now = self.clock()
        ks = [("k", operator_key), ("ip", ip)]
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
