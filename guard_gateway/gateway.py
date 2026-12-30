"""Inert ingress decision core. Only an injected callable can classify a request."""
from __future__ import annotations

import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass
from typing import Callable

from .policy import GuardPolicy
from .ratelimit import TokenBuckets

Classifier = Callable[[str], dict]


@dataclass
class Decision:
    action: str
    status: int
    receipt: dict
    retry_after: int = 0


def _bucket(salt: str, key: str) -> float:
    digest = hashlib.sha256(f"{salt}|{key}".encode()).digest()
    return int.from_bytes(digest[:4], "big") / (1 << 32)


def _validate(result: object) -> tuple[str, list[str]]:
    """Validate the entire result before trusting even a 'safe' verdict."""
    if type(result) is not dict or result.keys() != {"verdict", "categories"}:
        raise ValueError("invalid classifier response")
    verdict, categories = result["verdict"], result["categories"]
    if type(verdict) is not str or verdict not in ("safe", "unsafe"):
        raise ValueError("invalid verdict")
    if type(categories) is not list:
        raise ValueError("invalid categories")
    labels = categories.copy()
    if any(type(label) is not str or not label.strip() for label in labels):
        raise ValueError("invalid category")
    if verdict == "safe" and labels:
        raise ValueError("contradictory safe verdict")
    return verdict, labels


class GuardGateway:
    def __init__(
        self, policy: GuardPolicy, classify: Classifier, buckets: TokenBuckets | None = None,
        clock=time.monotonic, max_inflight: int = 32, *, wall_clock=time.time,
    ):
        self.p = policy
        self.classify = classify
        self.clock = clock
        self.wall_clock = wall_clock
        self.buckets = buckets if buckets is not None else TokenBuckets(policy.rate_per_min, policy.burst)
        workers = max(int(max_inflight), 1)
        self._slots = threading.BoundedSemaphore(workers)
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="guard-clf")

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _classify(self, text: str) -> tuple[str, list[str]]:
        return _validate(self.classify(text))

    def _classify_with_deadline(self, text: str, timeout_ms: int) -> tuple[str, list[str]]:
        deadline = time.monotonic() + timeout_ms / 1000
        if not self._slots.acquire(blocking=False):
            raise TimeoutError("classifier saturated")
        try:
            future = self._pool.submit(self._classify, text)
        except BaseException:
            self._slots.release()
            raise
        # A timeout ends the wait. A running worker still owns its slot.
        future.add_done_callback(lambda _: self._slots.release())
        try:
            return future.result(timeout=max(0.0, deadline - time.monotonic()))
        except FutureTimeout:
            future.cancel()
            raise TimeoutError("classifier deadline exceeded") from None

    def check(
        self, text: str, *, kind: str, operator_key: str, ip: str, sticky_key: str,
        rail: str = "input",
    ) -> Decision:
        p = self.p
        # Decide freshness at admission on every request, before sampling or debit.
        canary = p.active(self.wall_clock()) and _bucket(p.plan_id, sticky_key) < p.canary_pct / 100
        receipt = {
            "kind": "szl.guard-gateway.event.v0", "signature": "UNSIGNED",
            "input_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "request_kind": kind, "rail": rail, "classifier_pin": "",
            "verdict": "bypass", "categories": [], "latency_ms": 0.0,
            "fail_mode": "bypass", "plan_id": p.plan_id,
            "arm": "canary" if canary else "stable",
        }
        if not canary:
            return Decision("allow", 200, receipt)

        shadow = p.mode == "shadow"
        receipt["fail_mode"] = "shadow" if shadow else "configured"
        ok, retry = self.buckets.take(operator_key, ip)
        if not ok:
            receipt["verdict"] = "rate_limited"
            if shadow:
                return Decision("allow", 200, receipt)
            return Decision("rate_limited", 429, receipt, retry)

        timeout_ms = p.input_timeout_ms if rail == "input" else p.output_timeout_ms
        started = self.clock()
        try:
            receipt["classifier_pin"] = p.classifiers[0]
            verdict, categories = self._classify_with_deadline(text, timeout_ms)
        except TimeoutError:
            verdict, categories = "timeout", []
        except Exception:
            verdict, categories = "classifier_error", []
        elapsed_ms = (self.clock() - started) * 1000
        if elapsed_ms > timeout_ms:
            verdict, categories = "timeout", []
        receipt.update(verdict=verdict, categories=categories, latency_ms=round(elapsed_ms, 2))

        if shadow or verdict == "safe":
            return Decision("allow", 200, receipt)
        if kind != "chat":
            receipt["fail_mode"] = "fail_closed"
            return Decision("deny", 403, receipt)
        return Decision("allow" if p.chat_mode == "pass" else "abstain", 200, receipt)
