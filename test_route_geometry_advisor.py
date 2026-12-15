import math
import unittest

from szl_router.route_geometry_advisor import (
    SCHEMA,
    STATUS,
    RouteGeometryHold,
    evaluate_route_proposal,
    render_hold_advisory,
)


def proposal(utilities, reference=None, eta=1.0, ids=None):
    n = len(utilities)
    if ids is None:
        ids = ["r%02d" % i for i in range(n)]
    if reference is None:
        reference = [1.0 / n] * n if n else []
    return {
        "request_class": "chat.default",
        "candidates": [
            {"candidate_id": ids[i], "eligible": True,
             "utility": utilities[i]}
            for i in range(n)],
        "reference_weights": reference,
        "eta": eta,
    }


class TestHappyPath(unittest.TestCase):
    def test_uniform_reference_higher_utility_gains_mass(self):
        out = evaluate_route_proposal(proposal([1.0, 0.0]))
        self.assertEqual(out["status"], STATUS)
        self.assertEqual(out["schema"], SCHEMA)
        self.assertGreater(out["proposed_weights"][0]["proposed_weight"],
                           out["proposed_weights"][1]["proposed_weight"])
        self.assertAlmostEqual(out["mass_after"], 1.0, places=12)

    def test_mass_conserved(self):
        out = evaluate_route_proposal(
            proposal([0.3, -1.2, 2.0], reference=[0.2, 0.5, 0.3]))
        self.assertAlmostEqual(
            sum(w["proposed_weight"] for w in out["proposed_weights"]),
            1.0, places=12)

    def test_normalization_factor_recorded_not_silent(self):
        out = evaluate_route_proposal(proposal([1.0, 1.0]))
        self.assertGreater(out["normalization_factor"], 0.0)
        ops = [o["op"] for o in out["replay_operations"]]
        self.assertEqual(ops, ["exponentiated_gradient_step", "normalize"])

    def test_eta_zero_keeps_reference(self):
        out = evaluate_route_proposal(proposal([0.0, 0.0]))
        for row in out["proposed_weights"]:
            self.assertAlmostEqual(
                row["proposed_weight"], row["reference_weight"], places=12)

    def test_replay_digest_deterministic(self):
        p = proposal([0.5, 0.1, -0.2], reference=[0.5, 0.25, 0.25])
        a = evaluate_route_proposal(p)
        b = evaluate_route_proposal(p)
        self.assertEqual(a["replay_digest"], b["replay_digest"])

    def test_kl_defined_and_nonnegative_when_support_kept(self):
        out = evaluate_route_proposal(proposal([1.0, 0.0]))
        self.assertTrue(out["kl_defined"])
        self.assertGreaterEqual(out["kl_proposed_vs_reference"], 0.0)


class TestHonestyFields(unittest.TestCase):
    def test_support_never_added(self):
        out = evaluate_route_proposal(proposal([0.0, 1.0]))
        self.assertIs(out["support_added"], False)

    def test_zero_reference_stays_zero_even_with_high_utility(self):
        out = evaluate_route_proposal(
            proposal([0.0, 9.0], reference=[1.0, 0.0]))
        self.assertEqual(out["proposed_weights"][1]["proposed_weight"], 0.0)
        self.assertTrue(out["kl_defined"])
        self.assertIs(out["support_added"], False)

    def test_unsigned_and_non_authorization(self):
        out = evaluate_route_proposal(proposal([0.1]))
        self.assertIsNone(out["signature"])
        self.assertIn("grants no authority", out["non_authorization"])
        self.assertIn("HOLD_UNSIGNED_ADVISORY", out["admission"])
        self.assertTrue(out["limitations"])

    def test_envelope_refuses_to_sign_or_promote(self):
        out = evaluate_route_proposal(proposal([0.1]))
        env = render_hold_advisory(out)
        self.assertIsNone(env["signature"])
        self.assertEqual(env["status"], STATUS)
        forged = dict(out)
        forged["signature"] = "pretend"
        with self.assertRaises(RouteGeometryHold):
            render_hold_advisory(forged)


class TestFailClosed(unittest.TestCase):
    def test_proposal_unknown_field_rejected(self):
        p = proposal([0.1])
        p["bonus"] = 1
        with self.assertRaises(RouteGeometryHold):
            evaluate_route_proposal(p)

    def test_candidate_unknown_field_rejected(self):
        p = proposal([0.1])
        p["candidates"][0]["score"] = 0.9
        with self.assertRaises(RouteGeometryHold):
            evaluate_route_proposal(p)

    def test_ineligible_candidate_rejected(self):
        p = proposal([0.1])
        p["candidates"][0]["eligible"] = False
        with self.assertRaises(RouteGeometryHold):
            evaluate_route_proposal(p)

    def test_duplicate_candidate_ids_rejected(self):
        with self.assertRaises(RouteGeometryHold):
            evaluate_route_proposal(proposal([0.1, 0.2], ids=["a", "a"]))

    def test_non_numeric_utility_rejected(self):
        p = proposal([0.1])
        p["candidates"][0]["utility"] = "high"
        with self.assertRaises(RouteGeometryHold):
            evaluate_route_proposal(p)

    def test_boolean_utility_rejected(self):
        p = proposal([0.1])
        p["candidates"][0]["utility"] = True
        with self.assertRaises(RouteGeometryHold):
            evaluate_route_proposal(p)

    def test_nan_utility_rejected(self):
        p = proposal([0.1])
        p["candidates"][0]["utility"] = float("nan")
        with self.assertRaises(RouteGeometryHold):
            evaluate_route_proposal(p)

    def test_reference_not_simplex_rejected(self):
        with self.assertRaises(RouteGeometryHold):
            evaluate_route_proposal(proposal([0.1, 0.2],
                                            reference=[0.5, 0.4]))

    def test_negative_reference_rejected(self):
        with self.assertRaises(RouteGeometryHold):
            evaluate_route_proposal(proposal([0.1, 0.2],
                                            reference=[1.5, -0.5]))

    def test_reference_shape_mismatch_rejected(self):
        with self.assertRaises(RouteGeometryHold):
            evaluate_route_proposal(proposal([0.1, 0.2],
                                            reference=[1.0]))

    def test_eta_bounds_enforced(self):
        for bad_eta in (0.0, -0.5, 10.5, "1", None, True):
            p = proposal([0.1, 0.2])
            p["eta"] = bad_eta
            with self.assertRaises(RouteGeometryHold):
                evaluate_route_proposal(p)

    def test_max_weight_constraint_unsatisfiable(self):
        with self.assertRaises(RouteGeometryHold):
            evaluate_route_proposal(
                proposal([0.0, 0.0], reference=[0.5, 0.5]),
                constraints={"max_weight": 0.4})

    def test_max_weight_constraint_satisfiable(self):
        out = evaluate_route_proposal(
            proposal([0.0, 0.0], reference=[0.5, 0.5]),
            constraints={"max_weight": 0.5})
        self.assertEqual(out["status"], STATUS)

    def test_min_weight_on_zero_reference_candidate_rejected(self):
        # Reweighting never creates support, so [1, 0] cannot meet min 0.1.
        with self.assertRaises(RouteGeometryHold) as ctx:
            evaluate_route_proposal(
                proposal([0.0, 5.0], reference=[1.0, 0.0]),
                constraints={"min_weight": 0.1})
        self.assertIn("CONSTRAINT_UNSATISFIABLE", str(ctx.exception))

    def test_min_weight_satisfiable_with_full_support(self):
        out = evaluate_route_proposal(
            proposal([0.0, 0.0], reference=[0.5, 0.5]),
            constraints={"min_weight": 0.4})
        self.assertEqual(out["status"], STATUS)

    def test_min_weight_zero_allows_zero_reference_candidate(self):
        out = evaluate_route_proposal(
            proposal([0.0, 5.0], reference=[1.0, 0.0]),
            constraints={"min_weight": 0.0})
        self.assertEqual(out["status"], STATUS)

    def test_constraints_unknown_key_rejected(self):
        with self.assertRaises(RouteGeometryHold):
            evaluate_route_proposal(
                proposal([0.0]), constraints={"speed": 1.0})

    def test_empty_candidates_rejected(self):
        with self.assertRaises(RouteGeometryHold):
            evaluate_route_proposal(proposal([]))


class TestExactMath(unittest.TestCase):
    def test_tiny_positive_mass_contributes_to_kl(self):
        q = 1e-10
        out = evaluate_route_proposal(proposal([1.0, 0.0], [q, 1.0 - q]))
        # For this two-route exponential tilt, KL = E_p[u] - log Z.
        expected = q * math.e / (1 + q * math.expm1(1)) - math.log1p(q * math.expm1(1))
        self.assertAlmostEqual(out["kl_proposed_vs_reference"], expected, delta=1e-23)

    def test_nearly_equal_weights_preserve_small_positive_divergence(self):
        out = evaluate_route_proposal(proposal([1e-9, 0.0]))
        # For a uniform binary reference the quadratic coefficient is 1/8.
        self.assertAlmostEqual(out["kl_proposed_vs_reference"], 1.25e-19, delta=1e-25)

    def test_reference_roundoff_does_not_produce_negative_kl(self):
        out = evaluate_route_proposal(proposal([0, 0], [0.5, 0.5000000001]))
        self.assertEqual(out["kl_proposed_vs_reference"], 0.0)
        self.assertEqual(out["mass_before"], 1.0000000001)

    def test_skips_unsupported_route_before_exponentiation(self):
        out = evaluate_route_proposal(proposal([0, 1000], [1, 0]))
        self.assertEqual(out["proposed_weights"][1]["proposed_weight"], 0.0)
        self.assertEqual(out["normalization_factor"], 1.0)

    def test_small_prior_offsets_large_utility(self):
        prior = 1e-320
        out = evaluate_route_proposal(proposal([735, 0], [prior, 1.0]))
        ratio = prior * math.exp(370) * math.exp(365)
        self.assertAlmostEqual(out["normalization_factor"], 1 + ratio, places=12)
        self.assertAlmostEqual(out["proposed_weights"][0]["proposed_weight"],
                               ratio / (1 + ratio), places=12)
        self.assertTrue(math.isfinite(out["kl_proposed_vs_reference"]))
        self.assertAlmostEqual(out["kl_proposed_vs_reference"],
                               735 * ratio / (1 + ratio) - math.log1p(ratio), places=10)

    def test_unrepresentable_factor_or_support_holds(self):
        for utilities in ([1000, 1000], [-1000, -999], [0, -1000]):
            with self.subTest(utilities=utilities), self.assertRaises(RouteGeometryHold):
                evaluate_route_proposal(proposal(utilities))

    def test_oversized_integers_hold(self):
        huge = 10 ** 400
        for row in (proposal([huge]), proposal([0], [huge]), proposal([0], eta=huge)):
            with self.assertRaises(RouteGeometryHold):
                evaluate_route_proposal(row)

    def test_eg_step_matches_closed_form(self):
        utils = [1.0, 0.0]
        ref = [0.5, 0.5]
        eta = 2.0
        out = evaluate_route_proposal(
            proposal(utils, reference=ref, eta=eta))
        z = sum(ref[i] * math.exp(eta * utils[i]) for i in range(2))
        expected = [ref[i] * math.exp(eta * utils[i]) / z for i in range(2)]
        for i in range(2):
            self.assertAlmostEqual(
                out["proposed_weights"][i]["proposed_weight"],
                expected[i], places=12)

    def test_kl_value_matches_manual_computation(self):
        out = evaluate_route_proposal(proposal([1.0, 0.0]))
        w0 = out["proposed_weights"][0]["proposed_weight"]
        w1 = out["proposed_weights"][1]["proposed_weight"]
        manual = w0 * math.log(w0 / 0.5) + w1 * math.log(w1 / 0.5)
        self.assertAlmostEqual(
            out["kl_proposed_vs_reference"], manual, places=12)


if __name__ == "__main__":
    unittest.main()
