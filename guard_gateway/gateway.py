"""Decision core. Allow/deny/abstain/timeout each yield an UNSIGNED-honest receipt event.

Receipts hash the input; the input is never stored. Signing is a separate approved step.
Tool calls fail closed in enforce mode (deny on unsafe, UNKNOWN, timeout or classifier error).
Shadow never changes the enforced verdict.
"""
from __future__ import annotations
import hashlib, time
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
    return int(hashlib.sha256(f"{salt}|{key}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF

class GuardGateway:
    def __init__(self, policy: GuardPolicy, classify: Classifier, buckets: TokenBuckets | None = None,
                 clock=time.monotonic):
        self.p, self.classify, self.clock = policy, classify, clock
        self.buckets = buckets or TokenBuckets(policy.rate_per_min, policy.burst)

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
            return Decision("rate_limited", 429, self._receipt(text, kind, rail, "rate_limited", [], 0.0,
                            "configured", arm, ""), retry)
        pin = p.classifiers[0]
        t0 = self.clock()
        try:
            out = self.classify(text)
            v = out.get("verdict")
            cats = out.get("categories", [])
            if v not in ("safe", "unsafe"):
                v, cats = "unknown", []
        except Exception:  # classifier down or timeout
            v, cats = "timeout", []
        ms = (self.clock() - t0) * 1000
        timeout_ms = p.input_timeout_ms if rail == "input" else p.output_timeout_ms
        if ms > timeout_ms and v != "timeout":
            v = "timeout"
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
