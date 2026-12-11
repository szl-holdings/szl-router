"""Receipted retry budget contract for the SZL estate router.

Proposed additive module for ``szl-holdings/szl-router``.  The design absorbs
three established retry control ideas and binds them to estate receipts:

* Google SRE retry budgets: admitted retries are limited by a finite budget.
* gRPC retry token buckets: successful request activity replenishes tokens,
  retry attempts spend tokens, and tokens never become negative.
* AWS adaptive retry mode: client-side rate limiting applies backpressure
  when the retry budget is exhausted.

The receipt chain makes every retry decision inspectable.  A budget denial is
a visible ``HOLD_BUDGET_EXHAUSTED`` state, not a silent drop and never a
bypass.  An exhausted budget can only be replenished through
``record_request``.

Determinism doctrine
--------------------
This module imports no wall-clock facility and no random module.  Delays are
computed from an injected RNG; callers own RNG construction and seeding.  Any
clock, sleeper, network client, or request executor belongs outside this
module.  Given the same configuration, initial state, RNG stream, and call
sequence, receipt digests are deterministic.

Fail-closed doctrine
--------------------
Configuration errors raise :class:`ValueError` during construction or at an
invalid attempt boundary.  Receipt verification instead returns a fail-closed
verdict for malformed, tampered, reordered, truncated, or otherwise invalid
input.  Verification never treats an exception or malformed receipt as proof
of validity.

Only retry decisions are receipted.  ``RetryGovernor.record_request`` proxies
token replenishment to the budget and deliberately creates no receipt:
requests are not retries.  Canonicalization is sorted-key, compact JSON, not
full RFC 8785 JCS.  The digest commits to the complete canonical receipt
payload together with its version and previous digest.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, replace


CONTRACT_VERSION = "szl-retry-budget/1.0.0"
RECEIPT_VERSION = "szl-retry-budget-receipt/1.0.0"
GENESIS = "0" * 64

DECISION_RETRY = "RETRY"
DECISION_HOLD = "HOLD_BUDGET_EXHAUSTED"
DECISION_STOP = "STOP_MAX_ATTEMPTS"
DECISIONS = (DECISION_RETRY, DECISION_HOLD, DECISION_STOP)


def _require_real_int(name, value, minimum=1):
    """Validate a real integer, explicitly excluding bool subclasses."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a real int >= {minimum}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _require_real_finite_float(name, value):
    """Validate a float by strict type, excluding int, bool, NaN, and inf."""
    if type(value) is not float:
        raise ValueError(f"{name} must be a real finite float, not int/bool")
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite, not NaN or infinity")
    return value


@dataclass(frozen=True)
class BudgetConfig:
    """Immutable token-budget configuration, validated on construction."""

    max_tokens: int
    tokens_per_request: int
    retry_cost: int

    def __post_init__(self):
        _require_real_int("max_tokens", self.max_tokens)
        _require_real_int("tokens_per_request", self.tokens_per_request)
        _require_real_int("retry_cost", self.retry_cost)
        if self.retry_cost > self.max_tokens:
            raise ValueError("retry_cost must be <= max_tokens")


class RetryBudget:
    """A fail-closed retry token bucket with monotonic decision counters."""

    def __init__(self, config):
        if not isinstance(config, BudgetConfig):
            raise ValueError("config must be a BudgetConfig")
        self.config = config
        self.tokens = 0
        self.total_requests = 0
        self.total_admitted = 0
        self.total_denied = 0

    def record_request(self):
        """Record request activity and return the capped token balance."""
        self.tokens = min(
            self.config.max_tokens,
            self.tokens + self.config.tokens_per_request,
        )
        self.total_requests += 1
        return self.tokens

    def admit_retry(self):
        """Return ALLOW and spend tokens, or DENY without changing tokens."""
        if self.tokens >= self.config.retry_cost:
            self.tokens -= self.config.retry_cost
            self.total_admitted += 1
            return "ALLOW"
        self.total_denied += 1
        return "DENY"


@dataclass(frozen=True)
class BackoffSchedule:
    """Exponential ceiling with injected full jitter and strict validation."""

    base_delay: float
    max_delay: float
    max_attempts: int
    min_delay: float = 0.0

    def __post_init__(self):
        _require_real_finite_float("base_delay", self.base_delay)
        _require_real_finite_float("max_delay", self.max_delay)
        _require_real_finite_float("min_delay", self.min_delay)
        _require_real_int("max_attempts", self.max_attempts)

        if self.base_delay <= 0.0:
            raise ValueError("base_delay must be > 0.0")
        if self.base_delay > self.max_delay:
            raise ValueError("base_delay must be <= max_delay")
        if self.min_delay < 0.0:
            raise ValueError("min_delay must be >= 0.0")
        if self.min_delay > self.base_delay:
            raise ValueError("min_delay must be <= base_delay")
        if self.max_attempts > 64:
            raise ValueError("max_attempts must be <= 64")

    def ceiling(self, attempt):
        """Return min(max_delay, base_delay * 2**attempt)."""
        self._validate_attempt(attempt)
        return min(self.max_delay, self.base_delay * 2**attempt)

    def delay(self, attempt, rng):
        """Return full jitter in [min_delay, ceiling] using injected rng.

        The injected RNG output is validated before use: it must be a
        real finite float in [0.0, 1.0).  A hostile or broken RNG raises
        ValueError instead of producing a malformed delay that could be
        receipted or silently corrupt the jitter distribution.
        """
        ceiling = self.ceiling(attempt)
        draw = rng.random()
        if type(draw) is not float or not math.isfinite(draw):
            raise ValueError("rng.random() must return a finite float")
        if draw < 0.0 or draw >= 1.0:
            raise ValueError("rng.random() must be in [0.0, 1.0)")
        return self.min_delay + draw * (ceiling - self.min_delay)

    def schedule(self):
        """Return all deterministic exponential ceilings, without jitter."""
        return [self.ceiling(attempt) for attempt in range(self.max_attempts)]

    def _validate_attempt(self, attempt):
        if isinstance(attempt, bool) or not isinstance(attempt, int):
            raise ValueError("attempt must be a real int")
        if attempt < 0 or attempt >= self.max_attempts:
            raise ValueError(
                f"attempt must be in [0, {self.max_attempts})"
            )


def _recomputed_digest(seq, attempt, decision, delay_seconds, tokens_after, prev_digest):
    """Recompute a receipt digest from raw fields, trusting no method.

    Chain verification uses this function instead of RetryReceipt.digest so
    a tampered or subclassed receipt cannot forge a verdict by overriding an
    object method.  The canonical payload is rebuilt from the extracted raw
    field values with the same sorted-key compact JSON rules.
    """
    payload = json.dumps(
        {
            "attempt": attempt,
            "decision": decision,
            "delay_seconds": delay_seconds,
            "seq": seq,
            "tokens_after": tokens_after,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    material = RECEIPT_VERSION + "|" + prev_digest + "|" + payload
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RetryReceipt:
    """Immutable retry receipt carrying its own stored digest.

    ``delay_seconds`` is stored and hashed by its exact Python float value.
    ``stored_digest`` is outside the canonical payload because it is the
    result of hashing that payload, not an input to its own digest.
    """

    seq: int
    attempt: int
    decision: str
    delay_seconds: float
    tokens_after: int
    prev_digest: str
    stored_digest: str = ""

    def canonical_json(self):
        """Return compact sorted-key JSON (not full RFC 8785 JCS)."""
        return json.dumps(
            {
                "attempt": self.attempt,
                "decision": self.decision,
                "delay_seconds": self.delay_seconds,
                "seq": self.seq,
                "tokens_after": self.tokens_after,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def digest(self):
        """Recompute the digest via the shared raw-field helper."""
        return _recomputed_digest(
            self.seq,
            self.attempt,
            self.decision,
            self.delay_seconds,
            self.tokens_after,
            self.prev_digest,
        )


def _new_receipt(seq, attempt, decision, delay_seconds, tokens_after, prev_digest):
    unsigned = RetryReceipt(
        seq=seq,
        attempt=attempt,
        decision=decision,
        delay_seconds=delay_seconds,
        tokens_after=tokens_after,
        prev_digest=prev_digest,
    )
    return replace(unsigned, stored_digest=unsigned.digest())


class RetryGovernor:
    """Combine budget, backoff, and an append-only retry receipt chain."""

    def __init__(self, budget, schedule, rng):
        if not isinstance(budget, RetryBudget):
            raise ValueError("budget must be a RetryBudget")
        if not isinstance(schedule, BackoffSchedule):
            raise ValueError("schedule must be a BackoffSchedule")
        if rng is None or not callable(getattr(rng, "random", None)):
            raise ValueError("rng must provide a callable random()")
        self.budget = budget
        self.schedule = schedule
        self.rng = rng
        self._receipts = []
        self._admitted_retries = 0

    def record_request(self):
        """Replenish the budget without a receipt: requests are not retries."""
        return self.budget.record_request()

    def plan(self, attempt):
        """Return and receipt a retry decision without sleeping or executing.

        Attempts at or beyond ``max_attempts`` stop before consuming budget or
        RNG.  max_attempts is also enforced cumulatively: once this governor
        has admitted that many retries in total, any further plan call STOPs,
        so repeated plans cannot outlive the attempt budget.  The backoff
        value is generated and validated before any budget is spent, so a
        failing or hostile RNG never consumes tokens; a denied retry still
        consumes its RNG draw, remains visible as HOLD, and consumes no
        tokens.  A negative attempt is rejected rather than producing a vague
        receipt.
        """
        if isinstance(attempt, bool) or not isinstance(attempt, int):
            raise ValueError("attempt must be a real int")
        if attempt < 0:
            raise ValueError("attempt must be >= 0")

        if (
            attempt >= self.schedule.max_attempts
            or self._admitted_retries >= self.schedule.max_attempts
        ):
            decision = DECISION_STOP
            delay_seconds = 0.0
        else:
            # Generate and validate the backoff BEFORE spending budget:
            # a failing or hostile RNG must never consume tokens.
            delay_seconds = self.schedule.delay(attempt, self.rng)
            if self.budget.admit_retry() == "DENY":
                decision = DECISION_HOLD
                delay_seconds = 0.0
            else:
                decision = DECISION_RETRY
                self._admitted_retries += 1

        previous = self.head_digest()
        receipt = _new_receipt(
            seq=len(self._receipts),
            attempt=attempt,
            decision=decision,
            delay_seconds=delay_seconds,
            tokens_after=self.budget.tokens,
            prev_digest=previous,
        )
        self._receipts.append(receipt)
        return {
            "decision": decision,
            "delay_seconds": delay_seconds,
            "receipt": receipt,
        }

    def receipts(self):
        """Return an immutable snapshot of frozen receipt copies."""
        return tuple(replace(receipt) for receipt in self._receipts)

    def head_digest(self):
        """Return the last stored digest, or GENESIS for an empty chain."""
        if not self._receipts:
            return GENESIS
        return self._receipts[-1].stored_digest

    def verify(self, expected_head=None):
        """Verify this governor's chain, optionally requiring an exact head."""
        return verify_receipt_chain(
            self._receipts,
            expected_head=expected_head,
        )


def verify_receipt_chain(receipts, *, genesis=GENESIS, expected_head=None):
    """Return a fail-closed structural and cryptographic chain verdict.

    The result has ``ok``, ``checked``, ``reason``, and ``first_bad_index``.
    ``checked`` counts receipts whose own content, sequence, and linkage passed
    before the verdict.  A bad stored digest is checked before linkage to the
    next receipt, so field tampering is reported at the changed receipt rather
    than merely as a later linkage failure.

    Empty input is valid only without an expected head.  Otherwise its reason
    is ``empty_chain``.  With a nonempty chain, an expected head must equal the
    final stored digest; this catches truncation even if the remaining prefix
    is internally valid.  Malformed input never escapes as an exception.
    """

    def verdict(ok, checked, reason=None, first_bad_index=None):
        return {
            "ok": ok,
            "checked": checked,
            "reason": reason,
            "first_bad_index": first_bad_index,
        }

    try:
        items = list(receipts)
    except (TypeError, ValueError, AttributeError):
        return verdict(False, 0, "malformed_receipts", None)
    except Exception:
        return verdict(False, 0, "malformed_receipts", None)

    if not items:
        if expected_head is None:
            return verdict(True, 0)
        return verdict(False, 0, "empty_chain", None)

    previous_digest = genesis
    checked = 0

    for index, receipt in enumerate(items):
        try:
            seq = receipt.seq
            attempt = receipt.attempt
            decision = receipt.decision
            delay_seconds = receipt.delay_seconds
            tokens_after = receipt.tokens_after
            prev_digest = receipt.prev_digest
            stored_digest = receipt.stored_digest
        except Exception:
            return verdict(False, checked, "malformed_receipt", index)

        if isinstance(seq, bool) or not isinstance(seq, int) or seq != index:
            return verdict(False, checked, "sequence_mismatch", index)
        if (
            isinstance(attempt, bool)
            or not isinstance(attempt, int)
            or attempt < 0
        ):
            return verdict(False, checked, "invalid_attempt", index)
        if not isinstance(decision, str) or decision not in DECISIONS:
            return verdict(False, checked, "invalid_decision", index)
        if type(delay_seconds) is not float or not math.isfinite(delay_seconds):
            return verdict(False, checked, "invalid_delay_seconds", index)
        if (
            isinstance(tokens_after, bool)
            or not isinstance(tokens_after, int)
            or tokens_after < 0
        ):
            return verdict(False, checked, "invalid_tokens_after", index)
        if not isinstance(prev_digest, str):
            return verdict(False, checked, "invalid_prev_digest", index)
        if not isinstance(stored_digest, str):
            return verdict(False, checked, "invalid_stored_digest", index)

        if index == 0:
            if prev_digest != genesis:
                return verdict(False, checked, "genesis_mismatch", index)
        elif prev_digest != previous_digest:
            return verdict(False, checked, "link_mismatch", index)

        try:
            recomputed = _recomputed_digest(
                seq,
                attempt,
                decision,
                delay_seconds,
                tokens_after,
                prev_digest,
            )
        except Exception:
            return verdict(False, checked, "malformed_receipt", index)

        if stored_digest != recomputed:
            return verdict(False, checked, "digest_mismatch", index)

        previous_digest = stored_digest
        checked += 1

    if expected_head is not None and previous_digest != expected_head:
        return verdict(False, checked, "head_mismatch", len(items) - 1)

    return verdict(True, checked)
