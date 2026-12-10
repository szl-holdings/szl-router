"""Deterministic stdlib tests for retry_budget.py.

Run directly with ``python test_retry_budget_contract.py`` or collect with
pytest.  Direct execution prints one OK/BAD line per contract test and exits
nonzero on any failure.  All stochastic-looking checks use local seeded
``random.Random`` instances; no global random state or wall clock is used.
"""

from __future__ import annotations

import math
import os
import random
import sys
from dataclasses import replace
from pathlib import Path

# Repo layout: this test sits at the repo root next to the szl_router/ package,
# mirroring test_retry_backoff.py's path convention.  The insert only happens
# when that package directory exists; in a staging sandbox the flat module
# beside this test is imported directly.
_package_dir = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "szl_router"
)
if os.path.isdir(_package_dir):
    sys.path.insert(0, _package_dir)

import retry_budget as rb  # noqa: E402


def check(cond, msg):
    """Raise AssertionError with a stable message when cond is false."""
    if not cond:
        raise AssertionError(msg)


def invalid_config_cases():
    values = {
        "max_tokens": 10,
        "tokens_per_request": 1,
        "retry_cost": 1,
    }
    cases = []
    for field in values:
        for bad in (True, False, 0, -1, 1.5, "1", None, float("nan")):
            candidate = dict(values)
            candidate[field] = bad
            cases.append((f"{field}={bad!r}", field, candidate))
    cases.append(
        (
            "retry_cost>max_tokens",
            "retry_cost",
            {"max_tokens": 2, "tokens_per_request": 1, "retry_cost": 3},
        )
    )
    return cases


def expect_value_error(label, factory, offending_param=None):
    try:
        factory()
    except ValueError as exc:
        if offending_param is not None:
            check(
                offending_param in str(exc),
                f"{label}: ValueError must name {offending_param}",
            )
        return
    except Exception as exc:
        raise AssertionError(
            f"{label}: expected ValueError, got {type(exc).__name__}"
        ) from exc
    raise AssertionError(f"{label}: invalid value was accepted")


def valid_schedule(**overrides):
    values = {
        "base_delay": 0.25,
        "max_delay": 4.0,
        "max_attempts": 8,
        "min_delay": 0.0,
    }
    values.update(overrides)
    return rb.BackoffSchedule(**values)


def test_storm_denial():
    budget = rb.RetryBudget(
        rb.BudgetConfig(max_tokens=10, tokens_per_request=1, retry_cost=1)
    )
    for _ in range(10):
        budget.record_request()
    check(budget.tokens == 10, "storm setup must fill ten tokens")
    for index in range(10):
        check(
            budget.admit_retry() == "ALLOW",
            f"storm retry {index} must be allowed",
        )
    check(budget.tokens == 0, "ten admitted retries must consume ten tokens")
    check(budget.admit_retry() == "DENY", "eleventh retry must be denied")
    check(budget.tokens == 0, "denial cannot make tokens negative")
    check(budget.total_requests == 10, "request counter mismatch")
    check(budget.total_admitted == 10, "admitted counter mismatch")
    check(budget.total_denied == 1, "denied counter mismatch")


def test_record_request_caps_at_max_tokens():
    budget = rb.RetryBudget(
        rb.BudgetConfig(max_tokens=3, tokens_per_request=2, retry_cost=1)
    )
    check(budget.record_request() == 2, "first replenishment mismatch")
    check(budget.record_request() == 3, "second replenishment must cap at three")
    check(budget.record_request() == 3, "later replenishment must remain capped")
    check(budget.tokens == 3, "cap must be reflected in public token state")


def test_deny_consumes_nothing_and_recovers():
    budget = rb.RetryBudget(
        rb.BudgetConfig(max_tokens=2, tokens_per_request=1, retry_cost=2)
    )
    budget.record_request()
    check(budget.admit_retry() == "DENY", "one token cannot pay cost two")
    check(budget.tokens == 1, "DENY consumed tokens")
    check(budget.record_request() == 2, "request must replenish denied budget")
    check(budget.admit_retry() == "ALLOW", "replenished budget must recover")
    check(budget.tokens == 0, "successful retry must spend exactly two")


def test_retry_cost_two_consumes_two_and_denies_below_two():
    budget = rb.RetryBudget(
        rb.BudgetConfig(max_tokens=5, tokens_per_request=1, retry_cost=2)
    )
    for _ in range(5):
        budget.record_request()
    check(budget.admit_retry() == "ALLOW", "first cost-two retry denied")
    check(budget.tokens == 3, "first cost-two retry did not consume two")
    check(budget.admit_retry() == "ALLOW", "second cost-two retry denied")
    check(budget.tokens == 1, "second cost-two retry did not consume two")
    check(budget.admit_retry() == "DENY", "balance below two must deny")
    check(budget.tokens == 1, "denial below cost consumed tokens")


def test_budget_config_rejects_every_invalid_case():
    for label, field, kwargs in invalid_config_cases():
        expect_value_error(
            label,
            lambda kwargs=kwargs: rb.BudgetConfig(**kwargs),
            field,
        )


def test_backoff_schedule_rejects_every_invalid_case():
    cases = [
        ("base_zero", {"base_delay": 0.0}, "base_delay"),
        ("base_negative", {"base_delay": -0.1}, "base_delay"),
        ("base_above_max", {"base_delay": 5.0, "max_delay": 4.0}, "base_delay"),
        ("min_above_base", {"min_delay": 0.5, "base_delay": 0.25}, "min_delay"),
        ("min_negative", {"min_delay": -0.1}, "min_delay"),
        ("attempts_zero", {"max_attempts": 0}, "max_attempts"),
        ("attempts_65", {"max_attempts": 65}, "max_attempts"),
        ("base_bool", {"base_delay": True}, "base_delay"),
        ("max_bool", {"max_delay": False}, "max_delay"),
        ("min_bool", {"min_delay": True}, "min_delay"),
        ("attempts_bool", {"max_attempts": True}, "max_attempts"),
        ("base_nan", {"base_delay": float("nan")}, "base_delay"),
        ("max_nan", {"max_delay": float("nan")}, "max_delay"),
        ("min_nan", {"min_delay": float("nan")}, "min_delay"),
        ("base_inf", {"base_delay": float("inf")}, "base_delay"),
        ("max_inf", {"max_delay": float("inf")}, "max_delay"),
        ("min_inf", {"min_delay": float("inf")}, "min_delay"),
        ("base_int", {"base_delay": 1}, "base_delay"),
        ("max_int", {"max_delay": 4}, "max_delay"),
        ("min_int", {"min_delay": 0}, "min_delay"),
        ("base_str", {"base_delay": "0.25"}, "base_delay"),
        ("attempts_float", {"max_attempts": 8.0}, "max_attempts"),
        ("attempts_none", {"max_attempts": None}, "max_attempts"),
    ]
    for label, overrides, param in cases:
        expect_value_error(
            label,
            lambda overrides=overrides: valid_schedule(**overrides),
            param,
        )


def test_ceiling_caps_at_max_delay_for_deep_attempts():
    schedule = rb.BackoffSchedule(
        base_delay=0.125,
        max_delay=1.0,
        max_attempts=64,
        min_delay=0.0,
    )
    check(schedule.ceiling(0) == 0.125, "attempt zero ceiling mismatch")
    check(schedule.ceiling(1) == 0.25, "attempt one ceiling mismatch")
    check(schedule.ceiling(3) == 1.0, "attempt three should reach cap")
    for attempt in range(4, 64):
        check(
            schedule.ceiling(attempt) == 1.0,
            f"deep attempt {attempt} exceeded or left cap",
        )
    check(len(schedule.schedule()) == 64, "schedule length mismatch")
    check(schedule.schedule()[-1] == 1.0, "schedule tail must be capped")


def test_full_jitter_bounds_over_500_seeded_samples():
    schedule = rb.BackoffSchedule(
        base_delay=0.5,
        max_delay=4.0,
        max_attempts=6,
        min_delay=0.125,
    )
    rng = random.Random(1807)
    extrema = {
        attempt: [float("inf"), float("-inf")] for attempt in range(6)
    }
    for sample in range(500):
        for attempt in range(6):
            ceiling = schedule.ceiling(attempt)
            value = schedule.delay(attempt, rng)
            check(math.isfinite(value), "jitter produced nonfinite delay")
            check(
                schedule.min_delay <= value <= ceiling,
                f"jitter out of bounds: sample={sample}, attempt={attempt}",
            )
            extrema[attempt][0] = min(extrema[attempt][0], value)
            extrema[attempt][1] = max(extrema[attempt][1], value)
    for attempt, (low, high) in extrema.items():
        ceiling = schedule.ceiling(attempt)
        check(low < high, f"jitter did not vary at attempt {attempt}")
        check(low < ceiling, f"jitter lower extreme invalid at {attempt}")
        check(high >= schedule.min_delay, f"jitter upper extreme invalid at {attempt}")


def test_delay_and_ceiling_reject_out_of_range_attempts():
    schedule = valid_schedule(max_attempts=4)
    rng = random.Random(7)
    for attempt in (-1, 4, 5):
        expect_value_error(
            f"delay attempt {attempt}",
            lambda attempt=attempt: schedule.delay(attempt, rng),
            "attempt",
        )
        expect_value_error(
            f"ceiling attempt {attempt}",
            lambda attempt=attempt: schedule.ceiling(attempt),
            "attempt",
        )


def make_governor(seed=42, max_tokens=4, max_attempts=4, retry_cost=1):
    config = rb.BudgetConfig(
        max_tokens=max_tokens,
        tokens_per_request=1,
        retry_cost=retry_cost,
    )
    budget = rb.RetryBudget(config)
    schedule = rb.BackoffSchedule(
        base_delay=0.25,
        max_delay=2.0,
        max_attempts=max_attempts,
        min_delay=0.05,
    )
    return rb.RetryGovernor(budget, schedule, random.Random(seed))


def fill(governor, count):
    for _ in range(count):
        governor.record_request()


def test_identical_seeds_produce_byte_identical_digest_sequences():
    left = make_governor(seed=991)
    right = make_governor(seed=991)
    fill(left, 4)
    fill(right, 4)
    for attempt in range(4):
        left.plan(attempt)
        right.plan(attempt)
    left_json = [receipt.canonical_json() for receipt in left.receipts()]
    right_json = [receipt.canonical_json() for receipt in right.receipts()]
    left_digests = [receipt.stored_digest for receipt in left.receipts()]
    right_digests = [receipt.stored_digest for receipt in right.receipts()]
    check(left_json == right_json, "canonical receipt bytes differ by seed run")
    check(left_digests == right_digests, "receipt digest sequence is nondeterministic")
    check(left.head_digest() == right.head_digest(), "deterministic heads differ")


def test_honest_chain_verifies():
    governor = make_governor(max_tokens=3, max_attempts=5)
    fill(governor, 3)
    for attempt in range(4):
        governor.plan(attempt)
    result = governor.verify()
    check(result["ok"] is True, f"honest chain rejected: {result}")
    check(result["checked"] == 4, "honest chain checked count mismatch")
    check(result["reason"] is None, "honest chain has failure reason")
    check(result["first_bad_index"] is None, "honest chain has bad index")
    with_head = governor.verify(expected_head=governor.head_digest())
    check(with_head["ok"] is True, f"honest chain rejected expected head: {with_head}")


def test_tampered_delay_detected_at_first_bad_index():
    governor = make_governor(max_tokens=4, max_attempts=4)
    fill(governor, 4)
    for attempt in range(4):
        governor.plan(attempt)
    tampered = list(governor.receipts())
    original = tampered[1]
    tampered[1] = replace(original, delay_seconds=original.delay_seconds + 0.25)
    result = rb.verify_receipt_chain(tampered)
    check(result["ok"] is False, "delay tampering was not detected")
    check(result["reason"] == "digest_mismatch", f"wrong tamper reason: {result}")
    check(result["first_bad_index"] == 1, f"wrong first bad index: {result}")
    check(result["checked"] == 1, "tamper checked count mismatch")


def test_truncation_detected_with_expected_head():
    governor = make_governor(max_tokens=4, max_attempts=4)
    fill(governor, 4)
    for attempt in range(4):
        governor.plan(attempt)
    head = governor.head_digest()
    truncated = governor.receipts()[:-1]
    check(len(truncated) == 3, "truncation fixture did not drop last receipt")
    result = rb.verify_receipt_chain(truncated, expected_head=head)
    check(result["ok"] is False, "truncated chain accepted against full head")
    check(result["reason"] == "head_mismatch", f"wrong truncation reason: {result}")
    check(result["checked"] == 3, "valid truncated prefix was not fully checked")
    empty = rb.verify_receipt_chain((), expected_head=head)
    check(empty["ok"] is False, "empty truncation accepted")
    check(empty["reason"] == "empty_chain", f"wrong empty-chain reason: {empty}")


def test_genesis_mismatch_detected():
    governor = make_governor(max_tokens=2, max_attempts=3)
    fill(governor, 2)
    governor.plan(0)
    governor.plan(1)
    receipts = list(governor.receipts())
    wrong_genesis = "1" * 64
    result = rb.verify_receipt_chain(receipts, genesis=wrong_genesis)
    check(result["ok"] is False, "wrong genesis accepted")
    check(result["reason"] == "genesis_mismatch", f"wrong genesis reason: {result}")
    check(result["first_bad_index"] == 0, "genesis mismatch must point to receipt zero")

    relinked_first = replace(receipts[0], prev_digest=wrong_genesis)
    relinked_first = replace(relinked_first, stored_digest=relinked_first.digest())
    relinked_second = replace(receipts[1], prev_digest=relinked_first.stored_digest)
    relinked_second = replace(relinked_second, stored_digest=relinked_second.digest())
    honest_wrong_genesis = [relinked_first, relinked_second]
    wrong_result = rb.verify_receipt_chain(honest_wrong_genesis)
    check(wrong_result["ok"] is False, "receipt with non-GENESIS first link accepted")
    check(wrong_result["first_bad_index"] == 0, "non-GENESIS link bad index mismatch")


def test_hold_midflight_then_replenish_then_retry():
    governor = make_governor(max_tokens=1, max_attempts=4)
    fill(governor, 1)
    first = governor.plan(0)
    held = governor.plan(1)
    check(first["decision"] == rb.DECISION_RETRY, "first plan must retry")
    check(held["decision"] == rb.DECISION_HOLD, "exhaustion must hold, not bypass")
    check(held["delay_seconds"] == 0.0, "HOLD must have zero delay")
    check(governor.budget.tokens == 0, "HOLD consumed budget")
    check(first["receipt"].tokens_after == 0, "RETRY receipt token state mismatch")
    check(held["receipt"].tokens_after == 0, "HOLD receipt token state mismatch")
    check(len(governor.receipts()) == 2, "RETRY and HOLD must both be receipted")

    governor.record_request()
    check(len(governor.receipts()) == 2, "record_request incorrectly added a receipt")
    resumed = governor.plan(2)
    check(resumed["decision"] == rb.DECISION_RETRY, "replenishment did not resume retry")
    check(resumed["delay_seconds"] >= 0.05, "resumed retry lost jitter delay")
    check(governor.verify()["ok"] is True, "mid-flight HOLD chain is invalid")
    decisions = [receipt.decision for receipt in governor.receipts()]
    check(
        decisions == [rb.DECISION_RETRY, rb.DECISION_HOLD, rb.DECISION_RETRY],
        f"mid-flight decision sequence mismatch: {decisions}",
    )


def test_stop_at_max_attempts_with_budget_remaining():
    governor = make_governor(max_tokens=3, max_attempts=2)
    fill(governor, 3)
    governor.plan(0)
    tokens_before_stop = governor.budget.tokens
    check(tokens_before_stop == 2, "STOP fixture lacks remaining budget")
    stopped = governor.plan(2)
    check(stopped["decision"] == rb.DECISION_STOP, "max-attempt plan did not stop")
    check(stopped["delay_seconds"] == 0.0, "STOP delay must be zero")
    check(governor.budget.tokens == tokens_before_stop, "STOP consumed retry budget")
    check(stopped["receipt"].tokens_after == 2, "STOP receipt lost remaining tokens")
    check(governor.verify()["ok"] is True, "STOP receipt chain is invalid")


def test_source_honesty_no_time_or_global_random_import():
    # Audit the exact module object that was imported, whatever the layout:
    # repo root (module in szl_router/) or a flat staging sandbox.
    source_path = Path(rb.__file__).resolve()
    check(source_path.name == "retry_budget.py", "unexpected module filename")
    source = source_path.read_text(encoding="utf-8")
    check("import time" not in source, "retry_budget.py imports wall-clock time")
    check("import random" not in source, "retry_budget.py imports global random module")
    check(rb.CONTRACT_VERSION == "szl-retry-budget/1.0.0", "contract version mismatch")
    check(rb.RECEIPT_VERSION == "szl-retry-budget-receipt/1.0.0", "receipt version mismatch")
    check(rb.GENESIS == "0" * 64, "GENESIS must be sixty-four zeroes")


def main():
    tests = [
        (name, value)
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]
    failures = 0
    for name, test in tests:
        try:
            test()
        except Exception as exc:
            failures += 1
            print(f"BAD {name}: {type(exc).__name__}: {exc}")
        else:
            print(f"OK {name}")
    print(f"SUMMARY: {len(tests) - failures} passed, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
