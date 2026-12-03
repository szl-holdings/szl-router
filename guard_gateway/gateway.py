"""Decision core. Allow/deny/abstain/timeout each yield an UNSIGNED-honest receipt event.

Receipts hash the input; the input is never stored. Signing is a separate approved step.
Tool calls fail closed in enforce mode (deny on unsafe, UNKNOWN, timeout or classifier error).
Shadow never changes the enforced verdict (that includes rate limiting: in shadow mode a
limited request is recorded and allowed, never 429).
The classifier call has a real deadline (input/output timeout from the plan, never above the
300/400 ms defaults); a call that overruns is abandoned and counts as "timeout".
"""
from __future__ import annotations
import hashlib, threading, time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass
from typing import Callable
from .policy import GuardPolicy
from .ratelimit import TokenBuckets

Classifier = Callable[[str], dict]  # -> {"verdict": "safe"|"unsafe", "categories": [..]}

@dataclass
class Decision:
    action: str            # allow | deny | abstain | rate_limited
    status: int
    receipt: dict
    retry_after: int = 0

def _bucket(salt: str, key: str) -> float:
    return int(hashlib.sha256(f"{salt}|{key}".encode()).hexdigest()[:8], 16) / 0x100000000  # [0, 1)

class GuardGateway:
    def __init__(self, policy: GuardPolicy, classify: Classifier, buckets: TokenBuckets | None = None,
                 clock=time.monotonic, max_inflight: int = 32):
        self.p, self.classify, self.clock = policy, classify, clock
        self.buckets = buckets or TokenBuckets(policy.rate_per_min, policy.burst)
        # Bounded concurrency: a hung classifier can strand at most `max_inflight` worker
        # threads; beyond that new calls fail closed ("timeout") without being submitted.
        self._slots = threading.BoundedSemaphore(max(int(max_inflight), 1))
        self._pool = ThreadPoolExecutor(max_workers=max(int(max_inflight), 1), thread_name_prefix="guard-clf")

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _classify_with_deadline(self, text: str, timeout_ms: float) -> dict:
        """Run the classifier with a hard wait limit. Raises TimeoutError on overrun/saturation."""
        if not self._slots.acquire(blocking=False):
            raise TimeoutError("classifier saturated")
        try:
            fut = self._pool.submit(self.classify, text)
        except BaseException:
            self._slots.release()
            raise
        fut.add_done_callback(lambda _f: self._slots.release())
        try:
            return fut.result(timeout=timeout_ms / 1000.0)
        except FutureTimeout:
            fut.cancel()
            raise TimeoutError("classifier deadline exceeded") from None

    def _receipt(self, text, kind, rail, verdict, cats, latency_ms, fail_mode, arm, pin):
        return {"kind": "szl.guard-gateway.event.v0", "signature": "UNSIGNED",
                "input_sha256": hashlib.sha256(text.encode()).hexdigest(),
                "request_kind": kind, "rail": rail, "classifier_pin": pin, "verdict": verdict,
                "categories": list(cats), "latency_ms": round(latency_ms, 2),
                "fail_mode": fail_mode, "plan_id": self.p.plan_id, "arm": arm}

    def check(self, text: str, *, kind: str, operator_key: str, ip: str, sticky_key: str,
              rail: str = "input") -> Decision:
        p = self.p
        # fail closed to bypass: invalid plan or bypass mode never touches traffic
        in_canary = p.valid and p.mode != "bypass" and _bucket(p.plan_id, sticky_key) < p.canary_pct / 100.0
        arm = "canary" if in_canary else "stable"
        if not in_canary:
            return Decision("allow", 200, self._receipt(text, kind, rail, "bypass", [], 0.0, "bypass", arm, ""))
        ok, retry = self.buckets.take(operator_key, ip)
        if not ok:
            if p.mode == "shadow":  # shadow never changes the verdict: record the limit, allow the request
                return Decision("allow", 200, self._receipt(text, kind, rail, "rate_limited", [], 0.0,
                                "shadow", arm, ""))
            return Decision("rate_limited", 429, self._receipt(text, kind, rail, "rate_limited", [], 0.0,
                            "configured", arm, ""), retry)
        pin = p.classifiers[0]  # load_policy guarantees a non-empty tuple
        timeout_ms = p.input_timeout_ms if rail == "input" else p.output_timeout_ms
        t0 = self.clock()
        try:
            out = self._classify_with_deadline(text, timeout_ms)
            v = out.get("verdict")
            cats = out.get("categories", [])
            if v not in ("safe", "unsafe"):
                v, cats = "unknown", []
            elif not isinstance(cats, (list, tuple)):
                cats = []
            cats = [str(c) for c in cats]
        except TimeoutError:  # deadline overrun, saturation or classifier-raised timeout
            v, cats = "timeout", []
        except Exception:  # classifier down / malformed output: fail closed, but say what happened
            v, cats = "classifier_error", []
        ms = (self.clock() - t0) * 1000
        if ms > timeout_ms and v != "timeout":  # also covers an injected clock that reports an overrun
            v, cats = "timeout", []
        unsafe = v != "safe"
        if p.mode == "shadow":  # record only; the enforced verdict is unchanged
            return Decision("allow", 200, self._receipt(text, kind, rail, v, cats, ms, "shadow", arm, pin))
        if not unsafe:
            return Decision("allow", 200, self._receipt(text, kind, rail, v, cats, ms, "configured", arm, pin))
        if kind == "tool_call":
            return Decision("deny", 403, self._receipt(text, kind, rail, v, cats, ms, "fail_closed", arm, pin))
        if p.chat_mode == "pass":
            return Decision("allow", 200, self._receipt(text, kind, rail, v, cats, ms, "configured", arm, pin))
        return Decision("abstain", 200, self._receipt(text, kind, rail, v, cats, ms, "configured", arm, pin))
