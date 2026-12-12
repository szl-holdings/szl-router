"""Tests for MF3 verdict chain-binding. Stdlib unittest only."""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from router_control import retry  # noqa: E402
from router_control.retry_verdict_binding import (  # noqa: E402
    RECEIPT_BOUND_FIELDS,
    bind_verdict_head,
    finalize_chained,
    verify_chain_chained,
)


POLICY = retry.RetryPolicy(
    base_delay_s=1.0,
    max_delay_s=8.0,
    max_attempts=5,
    deadline_s=100.0,
    budget_attempts=5,
    jitter_mode="full",
)
PDIGEST = retry.policy_digest(POLICY)


def _mk_attempt(seq, error_class="timeout"):
    return {
        "seq": seq,
        "attempt_index": seq - 1,
        "error_class": error_class,
        "delay_s": float(seq),
    }


def _mk_chain(request_id="req-mf3", pdigest=PDIGEST, n_attempts=2):
    head = retry.new_chain(request_id, pdigest)
    attempts = []
    for seq in range(1, n_attempts + 1):
        rec = _mk_attempt(seq)
        bound = dict(rec)
        bound["request_id"] = request_id
        bound["policy_digest"] = pdigest
        head = retry.extend_chain(head, bound)
        attempts.append(rec)
    return attempts, head


def _mk_receipt(
    verdict,
    request_id="req-mf3",
    idempotency="idempotent",
    n_attempts=2,
):
    attempts, head = _mk_chain(
        request_id=request_id,
        n_attempts=n_attempts,
    )
    return finalize_chained(
        request_id,
        PDIGEST,
        attempts,
        head,
        verdict,
        idempotency=idempotency,
    )


def _base_receipt(receipt):
    base = dict(receipt)
    base.pop("verdict_chain_head")
    return base


class TestRetryVerdictBinding(unittest.TestCase):
    def test_clean_green_path(self):
        attempts, head = _mk_chain(request_id="req-green", n_attempts=2)
        self.assertEqual(len(attempts), 2)

        receipt = finalize_chained(
            "req-green",
            PDIGEST,
            attempts,
            head,
            "RETRY_SUCCEEDED",
            idempotency="idempotent",
        )

        self.assertEqual(set(receipt.keys()), RECEIPT_BOUND_FIELDS)
        self.assertTrue(retry.verify_chain(_base_receipt(receipt)))
        self.assertTrue(verify_chain_chained(receipt))
        self.assertTrue(receipt["automatic_retry_safe"])
        self.assertEqual(len(receipt["verdict_chain_head"]), 64)

    def test_mf3_consistent_verdict_and_safe_swap_is_detected(self):
        receipt = _mk_receipt("EXHAUSTED", request_id="req-mf3-attack")
        self.assertFalse(receipt["automatic_retry_safe"])
        self.assertTrue(verify_chain_chained(receipt))

        tampered = copy.deepcopy(receipt)
        tampered["verdict"] = "RETRY_SUCCEEDED"
        tampered["automatic_retry_safe"] = True

        # Documents the original gap: the consistent swap leaves the base
        # attempt chain and its automatic_retry_safe invariant valid.
        self.assertTrue(retry.verify_chain(_base_receipt(tampered)))
        self.assertFalse(verify_chain_chained(tampered))

    def test_automatic_retry_safe_flipped_alone_is_detected(self):
        receipt = _mk_receipt("EXHAUSTED", request_id="req-safe-flip")
        tampered = copy.deepcopy(receipt)
        tampered["automatic_retry_safe"] = True

        self.assertTrue(verify_chain_chained(receipt))
        self.assertFalse(verify_chain_chained(tampered))

    def test_verdict_chain_head_tamper_is_detected(self):
        receipt = _mk_receipt(
            "RETRY_SUCCEEDED",
            request_id="req-head-tamper",
        )
        tampered = copy.deepcopy(receipt)
        head = tampered["verdict_chain_head"]
        first = "0" if head[0] != "0" else "1"
        tampered["verdict_chain_head"] = first + head[1:]

        self.assertNotEqual(
            tampered["verdict_chain_head"],
            receipt["verdict_chain_head"],
        )
        self.assertTrue(retry.verify_chain(_base_receipt(tampered)))
        self.assertFalse(verify_chain_chained(tampered))

    def test_reordered_attempts_fail_at_finalize_and_verification(self):
        attempts, head = _mk_chain(request_id="req-reorder", n_attempts=3)
        receipt = finalize_chained(
            "req-reorder",
            PDIGEST,
            attempts,
            head,
            "EXHAUSTED",
        )
        self.assertTrue(verify_chain_chained(receipt))

        reordered = copy.deepcopy(attempts)
        reordered[0], reordered[1] = reordered[1], reordered[0]

        with self.assertRaises(ValueError):
            finalize_chained(
                "req-reorder",
                PDIGEST,
                reordered,
                head,
                "EXHAUSTED",
            )

        hand_built = copy.deepcopy(receipt)
        hand_built["attempts"] = reordered
        self.assertFalse(retry.verify_chain(_base_receipt(hand_built)))
        self.assertFalse(verify_chain_chained(hand_built))

    def test_request_id_or_policy_digest_swap_is_detected(self):
        receipt = _mk_receipt(
            "RETRY_SUCCEEDED",
            request_id="req-binding-swap",
        )
        other_digest = "0" * 64 if PDIGEST != "0" * 64 else "1" * 64
        mutations = (
            ("request_id", "req-other"),
            ("policy_digest", other_digest),
        )

        for field, value in mutations:
            with self.subTest(field=field):
                tampered = copy.deepcopy(receipt)
                tampered[field] = value
                self.assertFalse(verify_chain_chained(tampered))

    def test_exact_bound_field_set_is_enforced(self):
        receipt = _mk_receipt("EXHAUSTED", request_id="req-field-set")

        extra = copy.deepcopy(receipt)
        extra["unexpected"] = "field"

        missing = copy.deepcopy(receipt)
        del missing["verdict_chain_head"]

        for label, candidate in (("extra", extra), ("missing", missing)):
            with self.subTest(case=label):
                self.assertFalse(verify_chain_chained(candidate))

    def test_non_idempotent_success_binds_false_and_verifies(self):
        # retry.py reserves "full" for jitter, not idempotency. Its actual
        # non-idempotent mode is "non_idempotent"; "full" must fail closed.
        receipt = _mk_receipt(
            "RETRY_SUCCEEDED",
            request_id="req-non-idempotent",
            idempotency="non_idempotent",
        )

        self.assertEqual(receipt["idempotency"], "non_idempotent")
        self.assertFalse(receipt["automatic_retry_safe"])
        self.assertTrue(retry.verify_chain(_base_receipt(receipt)))
        self.assertTrue(verify_chain_chained(receipt))

    def test_cross_receipt_binding_swap_is_detected(self):
        first = _mk_receipt("EXHAUSTED", request_id="req-cross-a")
        second = _mk_receipt(
            "RETRY_SUCCEEDED",
            request_id="req-cross-b",
        )
        self.assertTrue(verify_chain_chained(first))
        self.assertTrue(verify_chain_chained(second))

        tampered = copy.deepcopy(first)
        tampered["verdict_chain_head"] = second["verdict_chain_head"]

        self.assertTrue(retry.verify_chain(_base_receipt(tampered)))
        self.assertFalse(verify_chain_chained(tampered))


class TestRetryVerdictBindingValidation(unittest.TestCase):
    def test_malformed_binding_inputs_raise_value_error(self):
        valid = {
            "chain_head": "a" * 64,
            "request_id": "req-malformed",
            "pdigest": PDIGEST,
            "verdict": "EXHAUSTED",
            "automatic_retry_safe": False,
        }
        cases = (
            ("unknown_verdict", {"verdict": "VICTORY"}),
            ("non_hex_chain_head", {"chain_head": "z" * 64}),
            ("non_bool_safe", {"automatic_retry_safe": 1}),
            ("empty_request_id", {"request_id": ""}),
        )

        for label, override in cases:
            with self.subTest(case=label):
                kwargs = dict(valid)
                kwargs.update(override)
                with self.assertRaises(ValueError):
                    bind_verdict_head(**kwargs)

    def test_full_is_not_accepted_as_an_idempotency_mode(self):
        attempts, head = _mk_chain(request_id="req-full-idempotency")
        with self.assertRaises(ValueError):
            finalize_chained(
                "req-full-idempotency",
                PDIGEST,
                attempts,
                head,
                "RETRY_SUCCEEDED",
                idempotency="full",
            )

    def test_verification_fails_closed_on_garbage(self):
        for candidate in (None, [], "receipt", 42, {}):
            with self.subTest(candidate=repr(candidate)):
                self.assertFalse(verify_chain_chained(candidate))


if __name__ == "__main__":
    unittest.main()
