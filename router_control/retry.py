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
- lap180w round 2 (kimi audit SZL-LAP180W-KIMI-AUDIT-6T4KQ2, verdict
  RED, adjudicated against source): five accepted findings fixed
  here: (1) the deadline gate ignored elapsed time (now unused,
  state.started cancelled out) and now denies a retry whose next
  attempt would cross the deadline; (2) attempt_index is validated
  first with a machine reason (no TypeError, no negative flow, an
  upper bound prevents an unbounded 2**k computation); (3) digest and
  head fields must be real 64-char lowercase sha256 hex (length-only
  checks let non-hex through); (4) finalize() now validates its
  inputs and recomputes the chain, so its output always verifies
  offline; (5) record() resolves probe accounting atomically (an
  unmatched probe outcome raises before any mutation). Adjudicated
  design notes, intentionally NOT changed: attempts_used is
  orchestrator-owned mutable state; OPEN->HALF_OPEN has no cooldown
  by design; the FIRST probe outcome resolves the breaker and resets
  the probe budget even when circuit_half_open_probes > 1 (disclosed
  limitation: outstanding probes are discarded).
- lap180v kimi audit (nonce SZL-LAP180V-AUDIT-B31M7X, adjudicated)
  must-fixes landed here: (a) the budget deny gate attempts_used >=
  budget_attempts is documented (attempts_used counts every attempt
  already made, including the failure that triggered this decision);
  (b) probe TOCTOU closed: authorize_attempt() runs should_retry's
  read gates and then atomically reserves a half-open probe slot via
  CircuitBreaker.try_acquire_probe(); callers must pair every
  permitted authorization with exactly one breaker.record();
  (c) receipts carry the idempotency binding and verify_chain()
  enforces the exact canonical receipt field set plus
  automatic_retry_safe == (RETRY_SUCCEEDED and idempotent).
  Advisory accepted: chain-head comparison uses hmac.compare_digest.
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
import hmac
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
    "authorize_attempt",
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

# Canonical receipt field set (lap180v fix c): verify_chain rejects
# any receipt carrying extra or missing fields.
RECEIPT_FIELDS = frozenset({
    "request_id", "policy_digest", "attempts", "chain_head",
    "verdict", "idempotency", "automatic_retry_safe",
})


def canonical_json(obj: Any) -> str:
    """Canonical JSON: sorted keys, tight separators, UTF-8."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


_HEX64 = frozenset("0123456789abcdef")


def _require_hex64(value: Any, name: str) -> str:
    """Fail-closed sha256 hex digest check: exactly 64 lowercase hex chars."""
    if not isinstance(value, str) or len(value) != 64 or any(c not in _HEX64 for c in value):
        raise ValueError(f"{name} must be a 64-char lowercase sha256 hex string, got {value!r}")
    return value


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
    """Retry decision, fail-closed. Every gate must hold exactly.

    Budget convention (lap180v fix a): attempts_used counts every
    attempt already made, including the failure that triggered this
    decision, so the deny gate attempts_used >= budget_attempts fires
    exactly when the budget is exhausted: with budget_attempts=5,
    attempts_used=5 denies the sixth attempt.
    """
    _positive(now, "now", allow_zero=True)
    if not isinstance(error_class, str) or not error_class:
        return (False, "FAIL_CLOSED_MALFORMED_ERROR_CLASS")
    # lap180w round-2 fix: reject malformed attempt_index with a machine
    # reason BEFORE any arithmetic; the <= 1024 ceiling also bounds the
    # 2**k computation in delay_for (a huge k would compute a giant int).
    if (
        isinstance(attempt_index, bool)
        or not isinstance(attempt_index, int)
        or attempt_index < 0
        or attempt_index > 1024
    ):
        return (False, "FAIL_CLOSED_MALFORMED_ATTEMPT_INDEX")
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
    # lap180w round-2 fix: the old gate (state.started + d >
    # state.started + deadline_s) cancelled state.started, so it only
    # compared d against the full deadline and ignored elapsed time.
    # The deadline is a wall-clock budget for the whole loop: deny a
    # retry whose next attempt (completing around now + d) would
    # cross the deadline started at state.started.
    if now + d > state.started + policy.deadline_s:
        return (False, "DEADLINE")
    return (True, "RETRY_PERMITTED")


def authorize_attempt(
    policy: RetryPolicy,
    state: RetryState,
    breaker: "CircuitBreaker",
    attempt_index: int,
    error_class: str,
    now: float,
) -> Tuple[bool, str]:
    """Read gates + atomic half-open probe reservation (lap180v fix b).

    should_retry() only READS state.circuit, so two callers could both
    observe a probe-admissible state and both launch a probe, exceeding
    circuit_half_open_probes (TOCTOU). authorize_attempt() runs the
    same read gates, then reserves a probe slot atomically via
    CircuitBreaker.try_acquire_probe() whenever the breaker is not
    CLOSED (an OPEN breaker transitions to HALF_OPEN on the first
    reservation). Callers MUST pair every (True, ...) result with
    exactly one breaker.record() for that attempt outcome; an
    authorized probe that is never recorded leaks its slot until the
    breaker state resolves (disclosed limitation). The breaker is the
    source of truth for the probe budget; state.circuit remains the
    read-gate view.
    """
    ok, reason = should_retry(policy, state, attempt_index, error_class, now)
    if not ok:
        return (False, reason)
    if breaker.state() != "CLOSED":
        if not breaker.try_acquire_probe():
            return (False, "CIRCUIT_PROBE_BUDGET_EXHAUSTED")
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
        if self._state == "HALF_OPEN":
            # lap180w round-2 fix: guard the probe budget BEFORE any
            # mutation, so an unmatched probe outcome leaves the breaker
            # and window untouched (atomic fail-closed rejection).
            if self._probes_in_flight <= 0:
                raise ValueError("probe outcome recorded with no probe in flight")
        self._outcomes.append((now, outcome))
        if self._state == "HALF_OPEN":
            # This outcome resolves an in-flight probe. Resolve the probe
            # BEFORE any failure-rate recompute: stale window failures must
            # not clobber probe accounting or veto a probe success.
            # (lap180w fix: the original draft ran _maybe_recompute first,
            # which could flip HALF_OPEN -> OPEN and zero the probe budget
            # before the probe-success close branch could fire.)
            # Disclosed limitation: the FIRST probe outcome resolves the
            # breaker and resets the probe budget; when
            # circuit_half_open_probes > 1, outstanding probes are
            # discarded.
            self._probes_in_flight -= 1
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

    def try_acquire_probe(self) -> bool:
        """Atomically admit a half-open probe if budget allows.

        lap180v fix (b): the admission check and the probe-budget
        increment happen in one call, so concurrent callers cannot
        both pass a read-only HALF_OPEN check and exceed the probe
        budget. authorize_attempt() is the intended caller.
        """
        if self._state == "CLOSED":
            return True
        if self._state == "OPEN":
            self._state = "HALF_OPEN"
            self._probes_in_flight = 0
        if self._probes_in_flight >= self._policy.circuit_half_open_probes:
            return False
        self._probes_in_flight += 1
        return True

    def enter_probe(self) -> bool:
        """Backward-compatible alias for try_acquire_probe()."""
        return self.try_acquire_probe()


def new_chain(request_id: str, pdigest: str) -> str:
    """Genesis head: sha256 over the canonical binding record."""
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("request_id must be a non-empty string")
    _require_hex64(pdigest, "policy_digest")
    return _sha(canonical_json({"request_id": request_id, "policy_digest": pdigest, "seq": 0}))


def extend_chain(head: str, record: Dict[str, Any]) -> str:
    """Extend the chain by one attempt record; returns the new head."""
    _require_hex64(head, "head")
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
    """Build the final receipt. automatic_retry_safe only on clean success.

    lap180w round-2 fix: inputs are validated and the chain is recomputed
    here, so a receipt returned by finalize() ALWAYS verifies offline via
    verify_chain(). A mismatched chain_head or malformed digest raises
    ValueError instead of producing an unverifiable receipt.
    """
    if verdict not in VERDICTS:
        raise ValueError(f"unknown verdict {verdict!r}")
    if idempotency not in IDEMPOTENCY_MODES:
        raise ValueError(f"idempotency must be one of {IDEMPOTENCY_MODES}, got {idempotency!r}")
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("request_id must be a non-empty string")
    _require_hex64(pdigest, "policy_digest")
    _require_hex64(chain_head, "chain_head")
    if not isinstance(attempts, list):
        raise ValueError("attempts must be a list")
    for i, rec in enumerate(attempts):
        if not isinstance(rec, dict):
            raise ValueError(f"attempts[{i}] must be a dict")
        if rec.get("seq") != i + 1:
            raise ValueError(f"attempts[{i}] seq must be {i + 1}, got {rec.get('seq')!r}")
    h = new_chain(request_id, pdigest)
    for rec in attempts:
        bound = dict(rec)
        bound["request_id"] = request_id
        bound["policy_digest"] = pdigest
        h = extend_chain(h, bound)
    if h != chain_head:
        raise ValueError("chain_head does not match the recomputed attempt chain")
    automatic_retry_safe = verdict == "RETRY_SUCCEEDED" and idempotency == "idempotent"
    return {
        "request_id": request_id,
        "policy_digest": pdigest,
        "attempts": attempts,
        "chain_head": chain_head,
        "verdict": verdict,
        "idempotency": idempotency,
        "automatic_retry_safe": automatic_retry_safe,
    }


def verify_chain(receipt: Dict[str, Any]) -> bool:
    """Offline verification: recompute every link, detect tamper,
    reordering, truncation, and policy-digest mismatch. Fail-closed.

    lap180v fixes (c) + advisory: the receipt must carry EXACTLY the
    canonical field set RECEIPT_FIELDS; automatic_retry_safe must equal
    (verdict == RETRY_SUCCEEDED and idempotency == "idempotent"); the
    chain-head comparison uses hmac.compare_digest.
    """
    try:
        if not isinstance(receipt, dict):
            return False
        if set(receipt.keys()) != RECEIPT_FIELDS:
            return False
        rid = receipt["request_id"]
        pdigest = receipt.get("policy_digest")
        attempts = receipt.get("attempts")
        head = receipt["chain_head"]
        verdict = receipt["verdict"]
        idempotency = receipt["idempotency"]
        if verdict not in VERDICTS:
            return False
        if idempotency not in IDEMPOTENCY_MODES:
            return False
        expected_safe = verdict == "RETRY_SUCCEEDED" and idempotency == "idempotent"
        if receipt["automatic_retry_safe"] is not expected_safe:
            return False
        if not isinstance(rid, str) or not rid:
            return False
        try:
            _require_hex64(pdigest, "policy_digest")
            _require_hex64(head, "chain_head")
        except ValueError:
            return False
        if not isinstance(attempts, list):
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
        return hmac.compare_digest(h, head)
    except (ValueError, TypeError):
        return False
