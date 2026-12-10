"""Tests for router_control.retry (lap180v draft, lap180w validation).

Covers the absorb-map contract (LAP170 row szl-router(3)) and the
fail-closed doctrine: bounded backoff with deterministic replayable
jitter, the six retry gates, the rolling-window circuit breaker with
bounded half-open probes, and hash-chained attempt receipts that
verify offline and detect tamper, reorder, and truncation.

Stdlib unittest only: the estate sandbox is offline; no pytest, no
network, no fixtures. Run with:
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from router_control.retry import (  # noqa: E402
    CircuitBreaker,
    RetryPolicy,
    RetryState,
    authorize_attempt,
    canonical_json,
    delay_for,
    extend_chain,
    finalize,
    new_chain,
    policy_digest,
    should_retry,
    verify_chain,
)

POLICY = RetryPolicy(
    base_delay_s=1.0,
    max_delay_s=8.0,
    max_attempts=5,
    deadline_s=100.0,
    budget_attempts=5,
    jitter_mode="full",
)


def make_state(request_id="req-1", **overrides):
    fields = dict(request_id=request_id, started=0.0, attempts_used=0, circuit="CLOSED")
    fields.update(overrides)
    return RetryState(**fields)


class TestPolicyValidation(unittest.TestCase):
    """RetryPolicy must reject malformed input fail-closed."""

    def test_valid_policy_constructs(self):
        RetryPolicy(
            base_delay_s=0.5, max_delay_s=4.0, max_attempts=3,
            deadline_s=10.0, budget_attempts=2,
        )

    def test_nonpositive_base_delay_rejected(self):
        with self.assertRaises(ValueError):
            RetryPolicy(base_delay_s=0.0, max_delay_s=1.0, max_attempts=2,
                        deadline_s=10.0, budget_attempts=2)

    def test_nonfinite_rejected(self):
        with self.assertRaises(ValueError):
            RetryPolicy(base_delay_s=float("inf"), max_delay_s=1.0,
                        max_attempts=2, deadline_s=10.0, budget_attempts=2)

    def test_max_delay_below_base_rejected(self):
        with self.assertRaises(ValueError):
            RetryPolicy(base_delay_s=2.0, max_delay_s=1.0, max_attempts=2,
                        deadline_s=10.0, budget_attempts=2)

    def test_bad_max_attempts_rejected(self):
        for bad in (0, -1, True, 2.5, "3"):
            with self.assertRaises(ValueError):
                RetryPolicy(base_delay_s=1.0, max_delay_s=2.0, max_attempts=bad,
                            deadline_s=10.0, budget_attempts=2)

    def test_bad_budget_rejected(self):
        with self.assertRaises(ValueError):
            RetryPolicy(base_delay_s=1.0, max_delay_s=2.0, max_attempts=2,
                        deadline_s=10.0, budget_attempts=0)

    def test_bad_jitter_mode_rejected(self):
        with self.assertRaises(ValueError):
            RetryPolicy(base_delay_s=1.0, max_delay_s=2.0, max_attempts=2,
                        deadline_s=10.0, budget_attempts=2, jitter_mode="wild")

    def test_bad_idempotency_rejected(self):
        with self.assertRaises(ValueError):
            RetryPolicy(base_delay_s=1.0, max_delay_s=2.0, max_attempts=2,
                        deadline_s=10.0, budget_attempts=2, idempotency="maybe")

    def test_bool_sneak_rejected(self):
        # bool is an int subclass; must not pass numeric validation
        with self.assertRaises(ValueError):
            RetryPolicy(base_delay_s=True, max_delay_s=2.0, max_attempts=2,
                        deadline_s=10.0, budget_attempts=2)

    def test_failure_rate_threshold_bounds(self):
        with self.assertRaises(ValueError):  # > 1.0
            RetryPolicy(base_delay_s=1.0, max_delay_s=2.0, max_attempts=2,
                        deadline_s=10.0, budget_attempts=2,
                        circuit_failure_rate_threshold=1.5)
        # exactly 0.0 and 1.0 are legal
        RetryPolicy(base_delay_s=1.0, max_delay_s=2.0, max_attempts=2,
                    deadline_s=10.0, budget_attempts=2,
                    circuit_failure_rate_threshold=0.0)
        RetryPolicy(base_delay_s=1.0, max_delay_s=2.0, max_attempts=2,
                    deadline_s=10.0, budget_attempts=2,
                    circuit_failure_rate_threshold=1.0)


class TestPolicyDigest(unittest.TestCase):
    def test_digest_deterministic(self):
        self.assertEqual(policy_digest(POLICY), policy_digest(POLICY))

    def test_digest_binds_every_field(self):
        base = dict(
            base_delay_s=1.0, max_delay_s=8.0, max_attempts=5,
            deadline_s=100.0, budget_attempts=5,
        )
        d0 = policy_digest(RetryPolicy(**base))
        mutations = [
            {"base_delay_s": 1.5},
            {"max_delay_s": 9.0},
            {"max_attempts": 6},
            {"deadline_s": 101.0},
            {"budget_attempts": 4},
            {"jitter_mode": "none"},
            {"retryable_error_classes": frozenset({"timeout"})},
            {"idempotency": "non_idempotent"},
            {"circuit_window": 21},
            {"circuit_min_requests": 6},
            {"circuit_failure_rate_threshold": 0.6},
            {"circuit_half_open_probes": 2},
        ]
        for m in mutations:
            self.assertNotEqual(d0, policy_digest(RetryPolicy(**{**base, **m})),
                                f"digest failed to bind {m}")

    def test_digest_order_insensitive_for_error_classes(self):
        a = RetryPolicy(base_delay_s=1.0, max_delay_s=2.0, max_attempts=2,
                        deadline_s=10.0, budget_attempts=2,
                        retryable_error_classes=frozenset({"a", "b"}))
        b = RetryPolicy(base_delay_s=1.0, max_delay_s=2.0, max_attempts=2,
                        deadline_s=10.0, budget_attempts=2,
                        retryable_error_classes=frozenset({"b", "a"}))
        self.assertEqual(policy_digest(a), policy_digest(b))


class TestDelayFor(unittest.TestCase):
    def test_deterministic_replay(self):
        d1 = delay_for(POLICY, 3, "req-1")
        d2 = delay_for(POLICY, 3, "req-1")
        self.assertEqual(d1, d2)

    def test_bound_held_full_jitter(self):
        for k in range(0, 20):
            for rid in ("a", "b", "c", "d", "e"):
                d = delay_for(POLICY, k, rid)
                self.assertGreaterEqual(d, 0.0)
                self.assertLessEqual(d, POLICY.max_delay_s)

    def test_equal_jitter_lower_bound(self):
        p = RetryPolicy(base_delay_s=1.0, max_delay_s=8.0, max_attempts=5,
                        deadline_s=100.0, budget_attempts=5, jitter_mode="equal")
        for k in range(0, 10):
            d = delay_for(p, k, "req-eq")
            expected_base = min(p.max_delay_s, p.base_delay_s * (2 ** k))
            self.assertGreaterEqual(d, expected_base)
            self.assertLessEqual(d, expected_base * 1.5)

    def test_none_jitter_exact_backoff(self):
        p = RetryPolicy(base_delay_s=1.0, max_delay_s=8.0, max_attempts=5,
                        deadline_s=100.0, budget_attempts=5, jitter_mode="none")
        self.assertEqual(delay_for(p, 0, "req-x"), 1.0)
        self.assertEqual(delay_for(p, 1, "req-x"), 2.0)
        self.assertEqual(delay_for(p, 2, "req-x"), 4.0)
        self.assertEqual(delay_for(p, 3, "req-x"), 8.0)
        self.assertEqual(delay_for(p, 10, "req-x"), 8.0)  # capped

    def test_jitter_varies_by_request_id(self):
        # deterministic per (policy, request) but not identical across requests
        seen = {delay_for(POLICY, 4, f"req-{i}") for i in range(12)}
        self.assertGreater(len(seen), 1)

    def test_delay_binds_to_policy_digest(self):
        p2 = RetryPolicy(base_delay_s=1.0, max_delay_s=8.0, max_attempts=5,
                         deadline_s=100.0, budget_attempts=5,
                         jitter_mode="full", circuit_window=30)
        self.assertNotEqual(delay_for(POLICY, 2, "req-1"),
                            delay_for(p2, 2, "req-1"))

    def test_fail_closed_bad_inputs(self):
        with self.assertRaises(ValueError):
            delay_for(POLICY, -1, "req-1")
        with self.assertRaises(ValueError):
            delay_for(POLICY, 1.5, "req-1")
        with self.assertRaises(ValueError):
            delay_for(POLICY, 1, "")
        with self.assertRaises(ValueError):
            delay_for(POLICY, True, "req-1")


class TestShouldRetryGates(unittest.TestCase):
    """The six gates, each exercised exactly, fail-closed."""

    def test_gate_permit_when_all_clear(self):
        ok, verdict = should_retry(POLICY, make_state(), 0, "timeout", now=1.0)
        self.assertTrue(ok)
        self.assertEqual(verdict, "RETRY_PERMITTED")

    def test_gate_reconciliation_non_idempotent(self):
        p = RetryPolicy(base_delay_s=1.0, max_delay_s=2.0, max_attempts=5,
                        deadline_s=100.0, budget_attempts=5,
                        idempotency="non_idempotent")
        ok, verdict = should_retry(p, make_state(), 0, "timeout", now=1.0)
        self.assertFalse(ok)
        self.assertEqual(verdict, "RECONCILIATION_REQUIRED_BEFORE_RETRY")

    def test_gate_exhausted_max_attempts(self):
        ok, verdict = should_retry(POLICY, make_state(), POLICY.max_attempts - 1,
                                   "timeout", now=1.0)
        self.assertFalse(ok)
        self.assertEqual(verdict, "EXHAUSTED")

    def test_gate_exhausted_budget(self):
        s = make_state(attempts_used=POLICY.budget_attempts)
        ok, verdict = should_retry(POLICY, s, 0, "timeout", now=1.0)
        self.assertFalse(ok)
        self.assertEqual(verdict, "EXHAUSTED_BUDGET")

    def test_gate_not_retryable(self):
        ok, verdict = should_retry(POLICY, make_state(), 0, "validation_error", now=1.0)
        self.assertFalse(ok)
        self.assertEqual(verdict, "NOT_RETRYABLE")

    def test_gate_circuit_open(self):
        s = make_state(circuit="OPEN")
        ok, verdict = should_retry(POLICY, s, 0, "timeout", now=1.0)
        self.assertFalse(ok)
        self.assertEqual(verdict, "CIRCUIT_OPEN")

    def test_gate_deadline(self):
        # delay at attempt 0 with jitter "none" is exactly base_delay_s
        p = RetryPolicy(base_delay_s=5.0, max_delay_s=8.0, max_attempts=5,
                        deadline_s=1.0, budget_attempts=5, jitter_mode="none")
        ok, verdict = should_retry(p, make_state(started=0.0), 0, "timeout", now=0.0)
        self.assertFalse(ok)
        self.assertEqual(verdict, "DEADLINE")

    def test_half_open_permits(self):
        s = make_state(circuit="HALF_OPEN")
        ok, verdict = should_retry(POLICY, s, 0, "timeout", now=1.0)
        self.assertTrue(ok)
        self.assertEqual(verdict, "RETRY_PERMITTED")

    def test_fail_closed_malformed_error_class(self):
        for bad in ("", None, 5, b"timeout"):
            ok, verdict = should_retry(POLICY, make_state(), 0, bad, now=1.0)
            self.assertFalse(ok)
            self.assertEqual(verdict, "FAIL_CLOSED_MALFORMED_ERROR_CLASS")

    def test_fail_closed_unknown_circuit_state(self):
        # RetryState fails closed at construction: an unknown circuit
        # state can never even reach should_retry.
        with self.assertRaises(ValueError):
            make_state(circuit="SCHRODINGER")

    def test_bad_now_rejected(self):
        with self.assertRaises(ValueError):
            should_retry(POLICY, make_state(), 0, "timeout", now=-1.0)
        with self.assertRaises(ValueError):
            should_retry(POLICY, make_state(), 0, "timeout", now="soon")


class TestCircuitBreaker(unittest.TestCase):
    def _policy(self, **kw):
        base = dict(base_delay_s=1.0, max_delay_s=2.0, max_attempts=5,
                    deadline_s=100.0, budget_attempts=5,
                    circuit_window=100, circuit_min_requests=5,
                    circuit_failure_rate_threshold=0.5,
                    circuit_half_open_probes=1)
        base.update(kw)
        return RetryPolicy(**base)

    def test_opens_on_failure_rate(self):
        cb = CircuitBreaker(self._policy())
        for i in range(5):
            # outcome True = success; make 3 of 5 fail => rate 0.6 > 0.5
            cb.record(i % 2 == 1, now=float(i))
        self.assertEqual(cb.state(), "OPEN")

    def test_stays_closed_under_threshold(self):
        cb = CircuitBreaker(self._policy())
        for i in range(6):
            cb.record(i % 3 != 0, now=float(i))  # 2 failures / 6 = 0.33 <= 0.5
        self.assertEqual(cb.state(), "CLOSED")

    def test_min_requests_respected(self):
        cb = CircuitBreaker(self._policy())
        for i in range(4):  # 4 < circuit_min_requests=5, all failures
            cb.record(False, now=float(i))
        self.assertEqual(cb.state(), "CLOSED")

    def test_rolling_window_prunes_old_failures(self):
        cb = CircuitBreaker(self._policy(circuit_window=10))
        for i in range(5):
            cb.record(False, now=float(i))  # opens the breaker
        self.assertEqual(cb.state(), "OPEN")
        # Far in the future the ancient failures prune away, but by
        # design OPEN does not self-heal: recovery is probe-gated.
        for i in range(5):
            cb.record(True, now=100.0 + i)
        self.assertEqual(cb.state(), "OPEN")
        # Recovery: probe admitted, probe success closes (fresh window)
        self.assertTrue(cb.enter_probe())
        self.assertEqual(cb.state(), "HALF_OPEN")
        cb.record(True, now=200.0)
        self.assertEqual(cb.state(), "CLOSED")
        # Fresh window: one lone failure cannot reopen (min_requests=5)
        cb.record(False, now=201.0)
        self.assertEqual(cb.state(), "CLOSED")

    def test_probe_budget_bounded(self):
        cb = CircuitBreaker(self._policy(circuit_half_open_probes=1))
        for i in range(5):
            cb.record(False, now=float(i))
        self.assertEqual(cb.state(), "OPEN")
        self.assertTrue(cb.enter_probe())     # first probe admitted
        self.assertEqual(cb.state(), "HALF_OPEN")
        self.assertFalse(cb.enter_probe())     # second probe refused

    def test_probe_success_closes(self):
        cb = CircuitBreaker(self._policy())
        for i in range(5):
            cb.record(False, now=float(i))
        self.assertEqual(cb.state(), "OPEN")
        self.assertTrue(cb.enter_probe())
        cb.record(True, now=10.0)              # probe success
        self.assertEqual(cb.state(), "CLOSED")

    def test_probe_failure_reopens(self):
        cb = CircuitBreaker(self._policy())
        for i in range(5):
            cb.record(False, now=float(i))
        self.assertTrue(cb.enter_probe())
        cb.record(False, now=10.0)             # probe failure
        self.assertEqual(cb.state(), "OPEN")
        # a fresh probe is possible after the failed one retires
        self.assertTrue(cb.enter_probe())

    def test_fail_closed_bad_outcome(self):
        cb = CircuitBreaker(self._policy())
        with self.assertRaises(ValueError):
            cb.record("yes", now=1.0)
        with self.assertRaises(ValueError):
            cb.record(True, now=-5.0)

    def test_fail_closed_bad_policy(self):
        with self.assertRaises(ValueError):
            CircuitBreaker("not a policy")


class TestReceiptChain(unittest.TestCase):
    def _attempt(self, seq, error_class="timeout", delay=None):
        return {
            "seq": seq,
            "attempt_index": seq - 1,
            "error_class": error_class,
            "delay_s": delay if delay is not None else float(seq),
        }

    def _build_receipt(self, verdict, n_attempts=3, request_id="req-chain",
                       policy=POLICY, mutate=None):
        pdigest = policy_digest(policy)
        head = new_chain(request_id, pdigest)
        attempts = []
        for i in range(1, n_attempts + 1):
            rec = self._attempt(i)
            if mutate:
                mutate(i, rec)
            bound = dict(rec)
            bound["request_id"] = request_id
            bound["policy_digest"] = pdigest
            head = extend_chain(head, bound)
            attempts.append(rec)
        return finalize(request_id, pdigest, attempts, head, verdict,
                        idempotency=policy.idempotency)

    def test_honest_chain_verifies(self):
        r = self._build_receipt("RETRY_SUCCEEDED")
        self.assertTrue(verify_chain(r))
        self.assertTrue(r["automatic_retry_safe"])

    def test_genesis_head_deterministic(self):
        d = policy_digest(POLICY)
        self.assertEqual(new_chain("r1", d), new_chain("r1", d))
        self.assertNotEqual(new_chain("r1", d), new_chain("r2", d))

    def test_genesis_fail_closed(self):
        d = policy_digest(POLICY)
        with self.assertRaises(ValueError):
            new_chain("", d)
        with self.assertRaises(ValueError):
            new_chain("r1", "tooshort")
        with self.assertRaises(ValueError):
            extend_chain("nothex", {"seq": 1})
        with self.assertRaises(ValueError):
            extend_chain(d, "not a dict")

    def test_tamper_detected(self):
        r = self._build_receipt("EXHAUSTED")
        tampered = copy.deepcopy(r)
        tampered["attempts"][1]["delay_s"] = 999.0
        self.assertFalse(verify_chain(tampered))

    def test_reorder_detected(self):
        r = self._build_receipt("EXHAUSTED", n_attempts=3)
        reordered = copy.deepcopy(r)
        reordered["attempts"][0], reordered["attempts"][1] = (
            reordered["attempts"][1], reordered["attempts"][0])
        self.assertFalse(verify_chain(reordered))

    def test_truncation_detected(self):
        r = self._build_receipt("EXHAUSTED", n_attempts=3)
        truncated = copy.deepcopy(r)
        truncated["attempts"] = truncated["attempts"][:2]
        self.assertFalse(verify_chain(truncated))

    def test_seq_hole_detected(self):
        r = self._build_receipt("EXHAUSTED", n_attempts=3)
        holey = copy.deepcopy(r)
        holey["attempts"][2]["seq"] = 5
        # head no longer matches the recomputed chain
        self.assertFalse(verify_chain(holey))

    def test_request_id_swap_detected(self):
        r = self._build_receipt("EXHAUSTED", request_id="req-a")
        stolen = copy.deepcopy(r)
        stolen["request_id"] = "req-b"  # receipt relabeled for another request
        self.assertFalse(verify_chain(stolen))

    def test_policy_digest_swap_detected(self):
        r = self._build_receipt("EXHAUSTED")
        other = RetryPolicy(base_delay_s=7.0, max_delay_s=8.0, max_attempts=5,
                            deadline_s=100.0, budget_attempts=5)
        forged = copy.deepcopy(r)
        forged["policy_digest"] = policy_digest(other)
        self.assertFalse(verify_chain(forged))

    def test_empty_attempts_chain_verifies(self):
        pdigest = policy_digest(POLICY)
        head = new_chain("req-empty", pdigest)
        r = finalize("req-empty", pdigest, [], head, "NOT_RETRYABLE")
        self.assertTrue(verify_chain(r))
        self.assertFalse(r["automatic_retry_safe"])

    def test_finalize_rejects_unknown_verdict(self):
        pdigest = policy_digest(POLICY)
        head = new_chain("req-v", pdigest)
        with self.assertRaises(ValueError):
            finalize("req-v", pdigest, [], head, "VICTORY")

    def test_automatic_retry_safe_only_on_clean_success(self):
        for verdict in ("EXHAUSTED", "DEADLINE", "NOT_RETRYABLE",
                        "CIRCUIT_OPEN", "RECONCILIATION_REQUIRED"):
            r = self._build_receipt(verdict)
            self.assertFalse(r["automatic_retry_safe"], verdict)
        # success on a non-idempotent class is still not auto-safe
        p = RetryPolicy(base_delay_s=1.0, max_delay_s=2.0, max_attempts=5,
                        deadline_s=100.0, budget_attempts=5,
                        idempotency="non_idempotent")
        r = self._build_receipt("RETRY_SUCCEEDED", policy=p)
        self.assertFalse(r["automatic_retry_safe"])

    def test_verify_chain_fail_closed_on_garbage(self):
        for bad in (None, [], "receipt", 42, {}, {"attempts": "no"}):
            self.assertFalse(verify_chain(bad))

    def test_canonical_json_stable(self):
        self.assertEqual(
            canonical_json({"b": 1, "a": 2}),
            canonical_json({"a": 2, "b": 1}),
        )
        self.assertEqual(canonical_json({"a": 1}), '{"a":1}')


class TestEndToEndRetryLoop(unittest.TestCase):
    """Integration: a full retry loop produces a verifiable receipt."""

    def test_exhausted_loop_receipt_verifies_offline(self):
        policy = RetryPolicy(
            base_delay_s=0.5, max_delay_s=2.0, max_attempts=4,
            deadline_s=1000.0, budget_attempts=4, jitter_mode="full",
        )
        pdigest = policy_digest(policy)
        request_id = "req-e2e"
        state = make_state(request_id=request_id)
        head = new_chain(request_id, pdigest)
        attempts = []
        clock = 0.0
        verdict = None
        for attempt_index in range(0, policy.max_attempts + 2):
            ok, gate = should_retry(policy, state, attempt_index,
                                    "http_503", now=clock)
            if not ok and gate.startswith("FAIL_CLOSED"):
                verdict = "RECONCILIATION_REQUIRED"
                break
            if not ok:
                verdict = {"EXHAUSTED": "EXHAUSTED",
                           "EXHAUSTED_BUDGET": "EXHAUSTED",
                           "NOT_RETRYABLE": "NOT_RETRYABLE",
                           "CIRCUIT_OPEN": "CIRCUIT_OPEN",
                           "DEADLINE": "DEADLINE"}[gate]
                break
            d = delay_for(policy, attempt_index, request_id)
            attempts.append({
                "seq": attempt_index + 1,
                "attempt_index": attempt_index,
                "error_class": "http_503",
                "delay_s": d,
            })
            bound = dict(attempts[-1])
            bound["request_id"] = request_id
            bound["policy_digest"] = pdigest
            head = extend_chain(head, bound)
            state.attempts_used += 1
            clock += d
        self.assertEqual(verdict, "EXHAUSTED")
        self.assertEqual(len(attempts), policy.max_attempts - 1)
        receipt = finalize(request_id, pdigest, attempts, head, verdict)
        self.assertTrue(verify_chain(receipt))
        self.assertFalse(receipt["automatic_retry_safe"])


if __name__ == "__main__":
    unittest.main()


class TestLap180wRound2Fixes(unittest.TestCase):
    """Regression tests for the lap180w kimi-audit (round 2) fixes.

    kimi-k3.1-pro audit nonce SZL-LAP180W-KIMI-AUDIT-6T4KQ2 returned RED
    with 9 findings; 5 were adjudicated real and fixed, the rest were
    design notes (disclosed in the module docstring). These tests pin
    each accepted fix.
    """

    def test_deadline_gate_uses_elapsed_time(self):
        # started=0, deadline=100, next delay d=8 (jitter none). At
        # now=95 the old buggy gate (d > deadline) permitted the retry
        # because it cancelled state.started and ignored `now`.
        p = RetryPolicy(base_delay_s=8.0, max_delay_s=8.0, max_attempts=5,
                        deadline_s=100.0, budget_attempts=5, jitter_mode="none")
        ok, verdict = should_retry(p, make_state(started=0.0), 0, "timeout", now=95.0)
        self.assertFalse(ok)
        self.assertEqual(verdict, "DEADLINE")
        # early in the window the same delay is permitted
        ok2, verdict2 = should_retry(p, make_state(started=0.0), 0, "timeout", now=1.0)
        self.assertTrue(ok2)
        self.assertEqual(verdict2, "RETRY_PERMITTED")

    def test_deadline_gate_denies_at_window_edge(self):
        p = RetryPolicy(base_delay_s=8.0, max_delay_s=8.0, max_attempts=5,
                        deadline_s=100.0, budget_attempts=5, jitter_mode="none")
        ok, verdict = should_retry(p, make_state(started=0.0), 0, "timeout", now=99.5)
        self.assertFalse(ok)
        self.assertEqual(verdict, "DEADLINE")

    def test_malformed_attempt_index_machine_reason(self):
        # old code raised TypeError on "1" + 1 and let negatives flow
        for bad in ("1", None, 1.5, True, -1, 2000):
            ok, verdict = should_retry(POLICY, make_state(), bad, "timeout", now=1.0)
            self.assertFalse(ok, repr(bad))
            self.assertEqual(verdict, "FAIL_CLOSED_MALFORMED_ATTEMPT_INDEX", repr(bad))

    def test_nonhex_digest_rejected_everywhere(self):
        d = policy_digest(POLICY)
        fake64 = "z" * 64
        with self.assertRaises(ValueError):
            new_chain("r1", fake64)
        with self.assertRaises(ValueError):
            extend_chain(fake64, {"seq": 1})
        with self.assertRaises(ValueError):
            new_chain("r1", d.upper())  # canonical lowercase hex only
        head = new_chain("r1", d)
        self.assertFalse(verify_chain({
            "request_id": "r1", "policy_digest": fake64,
            "attempts": [], "chain_head": head, "verdict": "EXHAUSTED"}))
        self.assertFalse(verify_chain({
            "request_id": "r1", "policy_digest": d,
            "attempts": [], "chain_head": fake64, "verdict": "EXHAUSTED"}))

    def test_finalize_output_always_verifies(self):
        pdigest = policy_digest(POLICY)
        head = new_chain("req-f", pdigest)
        attempts = []
        h = head
        for i in (1, 2):
            rec = {"seq": i, "attempt_index": i - 1, "error_class": "timeout",
                   "delay_s": float(i)}
            bound = dict(rec)
            bound["request_id"] = "req-f"
            bound["policy_digest"] = pdigest
            h = extend_chain(h, bound)
            attempts.append(rec)
        r = finalize("req-f", pdigest, attempts, h, "EXHAUSTED")
        self.assertTrue(verify_chain(r))
        # mismatched chain_head is now rejected at finalize time
        with self.assertRaises(ValueError):
            finalize("req-f", pdigest, attempts, head, "EXHAUSTED")
        # non-hex inputs rejected
        with self.assertRaises(ValueError):
            finalize("req-f", "z" * 64, attempts, h, "EXHAUSTED")
        # seq holes rejected
        bad_attempts = [dict(attempts[0]), dict(attempts[1])]
        bad_attempts[1]["seq"] = 7
        with self.assertRaises(ValueError):
            finalize("req-f", pdigest, bad_attempts, h, "EXHAUSTED")

    def test_probe_outcome_without_probe_is_atomic(self):
        cb = CircuitBreaker(POLICY)
        cb._state = "HALF_OPEN"  # white-box: force half-open, no probe
        cb._probes_in_flight = 0
        before = len(cb._outcomes)
        with self.assertRaises(ValueError):
            cb.record(True, now=1.0)
        self.assertEqual(len(cb._outcomes), before)  # no partial mutation
        self.assertEqual(cb._probes_in_flight, 0)
        self.assertEqual(cb.state(), "HALF_OPEN")




class TestLap180vAuditFixes(unittest.TestCase):
    """Regression tests for the lap180v kimi-audit must-fixes:
    (b) probe TOCTOU closed by authorize_attempt, (c) idempotency
    binding + exact receipt field set in verify_chain, (a) budget
    convention pinned behaviorally, plus the compare_digest advisory.
    """

    def test_authorize_attempt_reserves_probe_atomically(self):
        p = RetryPolicy(base_delay_s=1.0, max_delay_s=2.0, max_attempts=5,
                        deadline_s=100.0, budget_attempts=5, jitter_mode="none",
                        circuit_window=100, circuit_min_requests=5,
                        circuit_half_open_probes=1)
        cb = CircuitBreaker(p)
        for i in range(5):
            cb.record(False, now=float(i))
        self.assertEqual(cb.state(), "OPEN")
        state = make_state(request_id="req-probe", circuit="HALF_OPEN")
        ok1, r1 = authorize_attempt(p, state, cb, 0, "timeout", now=1.0)
        self.assertTrue(ok1)
        self.assertEqual(r1, "RETRY_PERMITTED")
        self.assertEqual(cb.state(), "HALF_OPEN")
        # a second concurrent authorization must be refused: budget is 1
        ok2, r2 = authorize_attempt(p, state, cb, 0, "timeout", now=1.0)
        self.assertFalse(ok2)
        self.assertEqual(r2, "CIRCUIT_PROBE_BUDGET_EXHAUSTED")
        # the reserved probe resolves via exactly one record()
        cb.record(True, now=2.0)
        self.assertEqual(cb.state(), "CLOSED")

    def test_authorize_attempt_inherits_read_gates(self):
        s = make_state(attempts_used=POLICY.budget_attempts)
        ok, reason = authorize_attempt(POLICY, s, CircuitBreaker(POLICY),
                                       0, "timeout", now=1.0)
        self.assertFalse(ok)
        self.assertEqual(reason, "EXHAUSTED_BUDGET")
        s2 = make_state(circuit="OPEN")
        ok2, reason2 = authorize_attempt(POLICY, s2, CircuitBreaker(POLICY),
                                         0, "timeout", now=1.0)
        self.assertFalse(ok2)
        self.assertEqual(reason2, "CIRCUIT_OPEN")

    def test_budget_convention_deny_at_exhaustion(self):
        # attempts_used counts every attempt already made, including
        # the failure that triggered this decision: budget 5 denies
        # the next attempt; budget 4 still permits one.
        s = make_state(attempts_used=POLICY.budget_attempts)
        ok, reason = should_retry(POLICY, s, 0, "timeout", now=1.0)
        self.assertFalse(ok)
        self.assertEqual(reason, "EXHAUSTED_BUDGET")
        s4 = make_state(attempts_used=POLICY.budget_attempts - 1)
        ok4, _ = should_retry(POLICY, s4, 0, "timeout", now=1.0)
        self.assertTrue(ok4)

    def test_verify_chain_rejects_forged_retry_safe(self):
        pdigest = policy_digest(POLICY)
        head = new_chain("req-forged", pdigest)
        attempts = [{"seq": 1, "attempt_index": 0, "error_class": "timeout",
                     "delay_s": 1.0}]
        bound = dict(attempts[0])
        bound["request_id"] = "req-forged"
        bound["policy_digest"] = pdigest
        h = extend_chain(head, bound)
        r = finalize("req-forged", pdigest, attempts, h, "EXHAUSTED")
        self.assertFalse(r["automatic_retry_safe"])
        forged = copy.deepcopy(r)
        forged["automatic_retry_safe"] = True
        self.assertFalse(verify_chain(forged))

    def test_verify_chain_exact_field_set(self):
        pd = policy_digest(POLICY)
        r = finalize("req-fs", pd, [], new_chain("req-fs", pd), "NOT_RETRYABLE")
        self.assertTrue(verify_chain(r))
        extra = dict(r)
        extra["surprise"] = 1
        self.assertFalse(verify_chain(extra))
        missing = dict(r)
        del missing["idempotency"]
        self.assertFalse(verify_chain(missing))

    def test_non_idempotent_success_not_auto_safe_and_verifies(self):
        p = RetryPolicy(base_delay_s=1.0, max_delay_s=2.0, max_attempts=5,
                        deadline_s=100.0, budget_attempts=5,
                        idempotency="non_idempotent")
        pdigest = policy_digest(p)
        head = new_chain("req-ni", pdigest)
        r = finalize("req-ni", pdigest, [], head, "RETRY_SUCCEEDED",
                     idempotency="non_idempotent")
        self.assertTrue(verify_chain(r))
        self.assertFalse(r["automatic_retry_safe"])
        forged = copy.deepcopy(r)
        forged["automatic_retry_safe"] = True
        self.assertFalse(verify_chain(forged))

