"""Process-local token buckets. An admission always consumes both tokens or neither."""
from __future__ import annotations

import heapq
import threading
import time

_Key = tuple[str, str]
_SECOND = 1_000_000_000
_TOKEN = 60 * _SECOND


class TokenBuckets:
    def __init__(self, rate_per_min: int, burst: int, clock=time.monotonic, max_keys: int = 100_000):
        self.clock = clock
        self.max_keys = max(int(max_keys), 2)
        self._rate = max(int(rate_per_min), 1)
        self._capacity = max(int(burst), 1) * _TOKEN
        self._lock = threading.Lock()
        # Store the instant a bucket will be full. In nanoseconds scaled by
        # tokens/minute, each debit extends that instant by exactly _TOKEN.
        self._b: dict[_Key, int] = {}
        self._refills: list[tuple[int, _Key]] = []

    def _capacity_wait(self, keys: tuple[_Key, _Key], now: int) -> int:
        """Prune full buckets and find when both keys fit without evicting live keys."""
        # The pair needs two slots even if one of its entries refills during
        # the wait. Only unrelated keys can free the extra slots we need.
        needed = len(self._b) + sum(k not in self._b for k in keys) - self.max_keys
        pending = []
        wait = 0
        while self._refills:
            full, key = self._refills[0]
            if full > now and needed <= 0:
                break
            heapq.heappop(self._refills)
            if self._b.get(key) != full:
                continue  # superseded by a later debit
            if full <= now:
                del self._b[key]
            else:
                pending.append((full, key))
                wait = full - now
            if key not in keys:
                needed -= 1
        for entry in pending:
            heapq.heappush(self._refills, entry)
        return wait

    def take(self, operator_key: str, ip: str) -> tuple[bool, int]:
        """Return admission and whole seconds until both limits permit retry."""
        keys = (("operator", operator_key), ("ip", ip))
        with self._lock:
            now = round(self.clock() * _SECOND) * self._rate
            wait = self._capacity_wait(keys, now)
            after = {k: max(now, self._b.get(k, now)) + _TOKEN for k in keys}
            wait = max(wait, max(after.values()) - now - self._capacity)
            if wait > 0:
                per_second = _SECOND * self._rate
                return False, (wait + per_second - 1) // per_second

            self._b.update(after)
            for key, full in after.items():
                heapq.heappush(self._refills, (full, key))
            # Bound stale heap entries even for a single very hot pair.
            if len(self._refills) > 2 * self.max_keys:
                self._refills = [(full, k) for k, full in self._b.items()]
                heapq.heapify(self._refills)
            return True, 0
