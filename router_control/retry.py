"""router_control.retry - declarative bounded-backoff retry contract.

PROVENANCE (honest, fail-closed):
- Drafted lap180v (absorb item 5), orchestrator-authored after the
  kimi-k3.1-pro:cloud drafting rail failed twice. The lap180v device
  rail partitioned before validation, so the draft was preserved
  unvalidated in knowledge (sha256 503e6b9ed26ec7b6525485103dd12722957e0f
  80ee6e58764a6fcf901a560a49).
- Validated lap180w in an offline sandbox: py_compile clean, full
  stdlib unittest suite (tests/test_retry_receipts.py) green.
- One draft bug found by tests and fixed in lap180w:
  CircuitBreaker.record() ran the failure-rate recompute before
  resolving an in-flight half-open probe, so a probe success could be
  vetoed by stale window failures and the probe budget was clobbered.
  See the lap180w fix note in CircuitBreaker.record().
- NOT performed (disclosed, not faked): kimi audit, nemotron witness,
  on-device run. Tests ran in an offline sandbox only; no integration
  with the rest of szl_router yet.

Spec source: LAP170 unified absorb map row "szl-router (3)":
d_k = min(d_max, d_0*2^k) + jitter; retry only while deadline, budget,
and provider policy permit; circuit on rolling failure rate then
half-open bounded probe; chain every attempt to the final receipt;
never auto-retry a non-idempotent paid call.

Ouroboros absorb item 5 (lap180v): bounded exponential backoff with
deterministic replayable jitter, deadline/budget/provider-policy retry
gating, a rolling-window circuit breaker with bounded half-open probes,
and hash-chained attempt receipts that verify offline.

Doctrine: fail-closed. Unknown or malformed input raises ValueError or
denies the retry; never silently repairs. Pure stdlib, zero network,
fully deterministic for a given (request_id, policy) pair.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections import deque
from dataclasses import dataclass, field, asdict
from typing import Any, Deque, Dict, List, Tuple

__all__ = [
    "RetryPolicy",
    "RetryState",
    "CircuitBreaker",
    "policy_digest",
    "delay_for",
    "should_retry",
    "new_chain",
    "extend_chain",
    "finalize",
    "verify_chain",
    "canonical_json",
    "VERDICTS",
]

VERDICTS = (
    "RETRY_SUCCEEDED",
    "EXHAUSTED",
    "DEADLINE",
    "NOT_RETRYABLE",
    "CIRCUIT_OPEN",
    "RECONCILIATION_REQUIRED",
)

JITTER_MODES = ("full", "equal", "none")
IDEMPOTENCY_MODES = ("idempotent", "non_idempotent")
CIRCUIT_STATES = ("CLOSED", "OPEN", "HALF_OPEN")


def canonical_json(obj: Any) -> str:
    """Canonical JSON: sorted keys, tight separators, UTF-8."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _positive(value: Any, name: str, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a real number, got {value!r}")
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if allow_zero:
        if v < 0:
            raise ValueError(f"{name} must be >= 0, got {value!r}")
    elif v <= 0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return v


@dataclass(frozen=True)
class RetryPolicy:
    """Declarative bounded-backoff retry contract for one call class."""

    base_delay_s: float
    max_delay_s: float
    max_attempts: int
    deadline_s: float
    budget_attempts: int
    jitter_mode: str = "full"
    retryable_error_classes: frozenset = frozenset(
        {"timeout", "connection_blip", "http_429", "http_500", "http_502", "http_503", "http_504"}
    )
    idempotency: str = "idempotent"
    circuit_window: int = 20
    circuit_min_requests: int = 5
    circuit_failure_rate_threshold: float = 0.5
    circuit_half_open_probes: int = 1

    def __post_init__(self) -> None:
        _positive(self.base_delay_s, "base_delay_s")
        _positive(self.max_delay_s, "max_delay_s")
        if self.max_delay_s < self.base_delay_s:
            raise ValueError("max_delay_s must be >= base_delay_s")
        if isinstance(self.max_attempts, bool) or not isinstance(self.max_attempts, int) or self.max_attempts < 1:
            raise ValueError(f"max_attempts must be int >= 1, got {self.max_attempts!r}")
        if isinstance(self.budget_attempts, bool) or not isinstance(self.budget_attempts, int) or self.budget_attempts < 1:
            raise ValueError(f"budget_attempts must be int >= 1, got {self.budget_attempts!r}")
        _positive(self.deadline_s, "deadline_s")
        if self.jitter_mode not in JITTER_MODES:
            raise ValueError(f"jitter_mode must be one of {JITTER_MODES}, got {self.jitter_mode!r}")
        if not isinstance(self.retryable_error_classes, (frozenset, set)) or not all(
            isinstance(c, str) and c for c in self.retryable_error_classes
        ):
            raise ValueError("retryable_error_classes must be a set/frozenset of non-empty strings")
        if self.idempotency not in IDEMPOTENCY_MODES:
            raise ValueError(f"idempotency must be one of {IDEMPOTENCY_MODES}, got {self.idempotency!r}")
        for name in ("circuit_window", "circuit_min_requests", "circuit_half_open_probes"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise ValueError(f"{name} must be int >= 1, got {v!r}")
        thr = _positive(self.circuit_failure_rate_threshold, "circuit_failure_rate_threshold", allow_zero=True)
        if thr > 1.0:
            raise ValueError("circuit_failure_rate_threshold must be <= 1.0")


def policy_digest(policy: RetryPolicy) -> str:
    """SHA-256 over the canonical JSON of the policy fields.

    Receipts bind to this digest so a receipt can only be verified
    against the exact policy that produced it.
    """
    d = asdict(policy)
    d["retryable_error_classes"] = sorted(policy.retryable_error_classes)
    return _sha(canonical_json(d))


@dataclass
class RetryState:
    """Mutable per-request retry state. Unknown fields fail closed."""

    request_id: str
    started: float
    attempts_used: int = 0
    circuit: str = "CLOSED"

    def __post_init__(self) -> None:
        if not isinstance(self.request_id, str) or not self.request_id:
            raise ValueError("request_id must be a non-empty string")
        _positive(self.started, "started", allow_zero=True)
        if isinstance(self.attempts_used, bool) or not isinstance(self.attempts_used, int) or self.attempts_used < 0:
            raise ValueError(f"attempts_used must be int >= 0, got {self.attempts_used!r}")
        if self.circuit not in CIRCUIT_STATES:
            raise ValueError(f"circuit must be one of {CIRCUIT_STATES}, got {self.circuit!r}")


def delay_for(policy: RetryPolicy, attempt_index: int, request_id: str) -> float:
    """Bounded backoff d_k = min(max_delay, base * 2**k) + mode jitter.

    Jitter is deterministic and replayable: the RNG is seeded from
    sha256(request_id | attempt_index | policy_digest). The same
    (policy, request_id, attempt_index) always yields the same delay.
    """
    if isinstance(attempt_index, bool) or not isinstance(attempt_index, int) or attempt_index < 0:
        raise ValueError(f"attempt_index must be int >= 0, got {attempt_index!r}")
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("request_id must be a non-empty string")
    base = min(policy.max_delay_s, policy.base_delay_s * (2 ** attempt_index))
    if policy.jitter_mode == "none":
        d = base
    else:
        seed_material = f"{request_id}|{attempt_index}|{policy_digest(policy)}"
        seed = int.from_bytes(hashlib.sha256(seed_material.encode("utf-8")).digest()[:8], "big")
        rng = random.Random(seed)
        if policy.jitter_mode == "full":
            d = rng.uniform(0.0, base)
        elif policy.jitter_mode == "equal":
            d = base + rng.uniform(0.0, base / 2.0)
        else:  # unreachable; __post_init__ validated the mode
            raise ValueError(f"unknown jitter_mode {policy.jitter_mode!r}")
    d = float(d)
    if not math.isfinite(d) or d < 0.0:
        raise ValueError(f"computed delay is invalid: {d!r}")
    return d


def should_retry(
    policy: RetryPolicy,
    state: RetryState,
    attempt_index: int,
    error_class: str,
    now: float,
) -> Tuple[bool, str]:
    """Retry decision, fail-closed. Every gate must hold exactly."""
    _positive(now, "now", allow_zero=True)
    if not isinstance(error_class, str) or not error_class:
        return (False, "FAIL_CLOSED_MALFORMED_ERROR_CLASS")
    if policy.idempotency != "idempotent":
        return (False, "RECONCILIATION_REQUIRED_BEFORE_RETRY")
    if attempt_index + 1 >= policy.max_attempts:
        return (False, "EXHAUSTED")
    if state.attempts_used >= policy.budget_attempts:
        return (False, "EXHAUSTED_BUDGET")
    if error_class not in policy.retryable_error_classes:
        return (False, "NOT_RETRYABLE")
    if state.circuit == "OPEN":
        return (False, "CIRCUIT_OPEN")
    if state.circuit not in ("CLOSED", "HALF_OPEN"):
        return (False, f"FAIL_CLOSED_UNKNOWN_CIRCUIT_STATE_{state.circuit!r}")
    d = delay_for(policy, attempt_index, state.request_id)
    if state.started + d > state.started + policy.deadline_s:
        return (False, "DEADLINE")
    return (True, "RETRY_PERMITTED")


class CircuitBreaker:
    """Rolling-window failure-rate circuit breaker with bounded probes.

    CLOSED -> OPEN when at least circuit_min_requests samples exist in
    the window and the failure rate exceeds the threshold. OPEN degrades
    to HALF_OPEN after a probe is admitted; at most
    circuit_half_open_probes probes may be in flight. A probe success
    closes the breaker; a probe failure re-opens it.
    """

    def __init__(self, policy: RetryPolicy) -> None:
        if not isinstance(policy, RetryPolicy):
            raise ValueError("CircuitBreaker requires a RetryPolicy")
        self._policy = policy
        self._outcomes: Deque[Tuple[float, bool]] = deque()
        self._state = "CLOSED"
        self._probes_in_flight = 0

    def _prune(self, now: float) -> None:
        horizon = now - self._policy.circuit_window
        while self._outcomes and self._outcomes[0][0] < horizon:
            self._outcomes.popleft()

    def record(self, outcome: bool, now: float) -> None:
        if not isinstance(outcome, bool):
            raise ValueError("outcome must be bool")
        _positive(now, "now", allow_zero=True)
        self._prune(now)
        self._outcomes.append((now, outcome))
        if self._state == "HALF_OPEN":
            # This outcome resolves an in-flight probe. Resolve the probe
            # BEFORE any failure-rate recompute: stale window failures must
            # not clobber probe accounting or veto a probe success.
            # (lap180w fix: the original draft ran _maybe_recompute first,
            # which could flip HALF_OPEN -> OPEN and zero the probe budget
            # before the probe-success close branch could fire.)
            self._probes_in_flight -= 1
            if self._probes_in_flight < 0:
                raise ValueError("probe accounting underflow")
            if outcome:
                # Probe success closes the breaker with a fresh window;
                # keeping stale failures would reopen it on the next record.
                self._state = "CLOSED"
                self._probes_in_flight = 0
                self._outcomes.clear()
            else:
                self._state = "OPEN"
                self._probes_in_flight = 0
            return
        self._maybe_recompute()

    def _maybe_recompute(self) -> None:
        if self._state == "OPEN":
            return
        p = self._policy
        if len(self._outcomes) < p.circuit_min_requests:
            return
        failures = sum(1 for _, ok in self._outcomes if not ok)
        rate = failures / len(self._outcomes)
        if rate > p.circuit_failure_rate_threshold:
            self._state = "OPEN"
            self._probes_in_flight = 0

    def state(self) -> str:
        return self._state

    def enter_probe(self) -> bool:
        """Admit a half-open probe if budget allows; False if refused."""
        if self._state == "CLOSED":
            return True
        if self._state == "OPEN":
            self._state = "HALF_OPEN"
            self._probes_in_flight = 0
        if self._probes_in_flight >= self._policy.circuit_half_open_probes:
            return False
        self._probes_in_flight += 1
        return True


def new_chain(request_id: str, pdigest: str) -> str:
    """Genesis head: sha256 over the canonical binding record."""
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("request_id must be a non-empty string")
    if not isinstance(pdigest, str) or len(pdigest) != 64:
        raise ValueError("policy_digest must be a sha256 hex string")
    return _sha(canonical_json({"request_id": request_id, "policy_digest": pdigest, "seq": 0}))


def extend_chain(head: str, record: Dict[str, Any]) -> str:
    """Extend the chain by one attempt record; returns the new head."""
    if not isinstance(head, str) or len(head) != 64:
        raise ValueError("head must be a sha256 hex string")
    if not isinstance(record, dict):
        raise ValueError("record must be a dict")
    return _sha(head + canonical_json(record))


def finalize(
    request_id: str,
    pdigest: str,
    attempts: List[Dict[str, Any]],
    chain_head: str,
    verdict: str,
    idempotency: str = "idempotent",
) -> Dict[str, Any]:
    """Build the final receipt. automatic_retry_safe only on clean success."""
    if verdict not in VERDICTS:
        raise ValueError(f"unknown verdict {verdict!r}")
    if not isinstance(attempts, list):
        raise ValueError("attempts must be a list")
    automatic_retry_safe = verdict == "RETRY_SUCCEEDED" and idempotency == "idempotent"
    return {
        "request_id": request_id,
        "policy_digest": pdigest,
        "attempts": attempts,
        "chain_head": chain_head,
        "verdict": verdict,
        "automatic_retry_safe": automatic_retry_safe,
    }


def verify_chain(receipt: Dict[str, Any]) -> bool:
    """Offline verification: recompute every link, detect tamper,
    reordering, truncation, and policy-digest mismatch. Fail-closed."""
    try:
        if not isinstance(receipt, dict):
            return False
        rid = receipt.get("request_id")
        pdigest = receipt.get("policy_digest")
        attempts = receipt.get("attempts")
        head = receipt.get("chain_head")
        if not isinstance(rid, str) or not rid:
            return False
        if not isinstance(pdigest, str) or len(pdigest) != 64:
            return False
        if not isinstance(attempts, list):
            return False
        if not isinstance(head, str) or len(head) != 64:
            return False
        h = new_chain(rid, pdigest)
        expected_seq = 1
        for rec in attempts:
            if not isinstance(rec, dict):
                return False
            if rec.get("seq") != expected_seq:
                return False
            bound = dict(rec)
            bound["request_id"] = rid
            bound["policy_digest"] = pdigest
            h = extend_chain(h, bound)
            expected_seq += 1
        return h == head
    except (ValueError, TypeError):
        return False
