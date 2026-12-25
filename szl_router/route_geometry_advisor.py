"""Route geometry advisor: unsigned advisory reweighting of finite route
candidates. Stdlib only. Fail-closed. Never serves, never signs, never
mutates routes, gates, promotion state, or security policy.

Absorption of "Planning With Geometry: Designing Algorithms Through
Probabilistic Inference" (Asadi, UnQi Research, 2026, alphaXiv
2611.planning-geometry-probabilistic-inference): hold the objective
fixed and vary the geometry. This module implements exactly one
finite, discrete case of that grammar: a single Fisher-Rao
exponentiated-gradient reweighting step over a caller-supplied finite
support of route candidates. On a finite simplex this step is exactly
checkable linear algebra, which is the only regime the estate admits
here; no continuous dynamics, no Stein kernels, no Gaussian
projection, and no claim of inference, exploration guarantees,
calibration, or optimality is made or implied. Reweighting never
creates support: candidates absent from the input can never appear.

LAP118 labor chain: study by kimi-k3.1-pro:cloud on the device
ouroboros rail; witness audit by nemotron-3-ultra:cloud, which
classified finite discrete mass transport as the only honestly
implementable CLEAN absorb of the geometry grammar for this estate;
reconciled by the orchestrating seat. Output is an unsigned advisory
document; authorization is a separate governed operation that this
module cannot perform.
"""
from __future__ import annotations

import hashlib
import json
import math
import sys

SCHEMA = "szl.route-geometry-advisory/v1"
STATUS = "ADVISORY_HOLD_UNSIGNED"

MAX_CANDIDATES = 1024
MAX_ETA = 10.0
MIN_ETA = 0.0
TOLERANCE = 1e-9
WEIGHT_FLOOR = 0.0

ALLOWED_CANDIDATE_FIELDS = (
    "candidate_id",
    "eligible",
    "utility",
)
ALLOWED_PROPOSAL_FIELDS = (
    "request_class",
    "candidates",
    "reference_weights",
    "eta",
)
ALLOWED_CONSTRAINT_KEYS = ("max_weight", "min_weight")


class RouteGeometryHold(ValueError):
    """Fail-closed reason code; never include generated text in
    exceptions."""


def _canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def _as_float(value, reason: str) -> float:
    try:
        return float(value)
    except OverflowError:
        raise RouteGeometryHold(reason) from None


def _finite_float(value) -> float:
    if type(value) is bool or not isinstance(value, (int, float)):
        raise RouteGeometryHold("OBSERVATION_NOT_NUMERIC")
    number = _as_float(value, "OBSERVATION_NOT_FINITE")
    if not math.isfinite(number):
        raise RouteGeometryHold("OBSERVATION_NOT_FINITE")
    return number


def _validate_candidates(candidates) -> list:
    if type(candidates) is not list or not 1 <= len(candidates) <= MAX_CANDIDATES:
        raise RouteGeometryHold("CANDIDATES_INVALID")
    seen: set = set()
    rows = []
    for cand in candidates:
        if type(cand) is not dict:
            raise RouteGeometryHold("CANDIDATE_NOT_OBJECT")
        extra = set(cand) - set(ALLOWED_CANDIDATE_FIELDS)
        if extra:
            raise RouteGeometryHold("CANDIDATE_UNKNOWN_FIELDS")
        ident = cand.get("candidate_id")
        if (type(ident) is not str or not 1 <= len(ident) <= 128
                or ident != ident.strip() or ident in seen):
            raise RouteGeometryHold("CANDIDATE_ID_INVALID_OR_DUPLICATE")
        seen.add(ident)
        if cand.get("eligible") is not True:
            raise RouteGeometryHold("CANDIDATE_NOT_ELIGIBLE")
        utility = _finite_float(cand.get("utility"))
        rows.append({"candidate_id": ident, "utility": utility})
    return rows


def _validate_reference(reference, count) -> list:
    if type(reference) is not list or len(reference) != count:
        raise RouteGeometryHold("REFERENCE_SHAPE_INVALID")
    weights = []
    for w in reference:
        if type(w) is bool or not isinstance(w, (int, float)):
            raise RouteGeometryHold("REFERENCE_NOT_NUMERIC")
        number = _as_float(w, "REFERENCE_INVALID")
        if not math.isfinite(number) or number < WEIGHT_FLOOR:
            raise RouteGeometryHold("REFERENCE_INVALID")
        weights.append(number)
    total = sum(weights)
    if abs(total - 1.0) > TOLERANCE:
        raise RouteGeometryHold("REFERENCE_NOT_SIMPLEX")
    return weights


def _validate_constraints(constraints) -> dict:
    if constraints is None:
        return {"max_weight": None, "min_weight": None}
    if type(constraints) is not dict:
        raise RouteGeometryHold("CONSTRAINTS_INVALID")
    extra = set(constraints) - set(ALLOWED_CONSTRAINT_KEYS)
    if extra:
        raise RouteGeometryHold("CONSTRAINTS_UNKNOWN_FIELDS")
    out = {}
    for key in ("max_weight", "min_weight"):
        value = constraints.get(key)
        if value is None:
            out[key] = None
            continue
        number = _finite_float(value)
        if not 0.0 <= number <= 1.0:
            raise RouteGeometryHold("CONSTRAINT_INVALID")
        out[key] = number
    if (out["max_weight"] is not None and out["min_weight"] is not None
            and out["min_weight"] > out["max_weight"]):
        raise RouteGeometryHold("CONSTRAINT_INVALID")
    return out


def _discrete_kl(p: list, q: list):
    """KL of the normalized masses, including every positive component.

    Summing p log(p/q) - p + q avoids cancellation between components.
    The linear terms cancel analytically for probability distributions.
    """
    mass_p, mass_q = math.fsum(p), math.fsum(q)
    terms = []
    for pi, qi in zip(p, q):
        pi, qi = pi / mass_p, qi / mass_q
        if pi == 0:
            terms.append(qi)
        elif qi == 0:
            return None
        elif abs(pi - qi) <= 0.5 * qi:
            x = (pi - qi) / qi
            if abs(x) < 1e-4:
                # (1+x) log(1+x) - x through x^5 near the removable zero.
                terms.append(qi * x * x * (0.5 + x * (-1/6 + x * (1/12 - x/20))))
            else:
                terms.append(pi * math.log1p(x) - (pi - qi))
        else:
            # The ratio can overflow even though both logs are finite.
            terms.append(pi * (math.log(pi) - math.log(qi)) - (pi - qi))
    return math.fsum(terms)


def _reweight(reference, rows, eta):
    """Keep the v1 operation order when intermediate products are normal."""
    try:
        raw = [w * math.exp(eta * row["utility"]) if w else 0.0
               for w, row in zip(reference, rows)]
    except OverflowError:
        raw = None
    if raw and all(not q or u >= sys.float_info.min for q, u in zip(reference, raw)):
        norm = sum(raw)
        if math.isfinite(norm):
            weights = [u / norm for u in raw]
            if all(not q or w > 0 for q, w in zip(reference, weights)):
                return weights, norm

    # Oversized exponentials can still have representable weighted products.
    scores = [math.log(w) + eta * row["utility"] if w else -math.inf
              for w, row in zip(reference, rows)]
    peak = max(scores)
    if not math.isfinite(peak):
        raise RouteGeometryHold("STEP_OVERFLOW")
    scaled = [math.exp(score - peak) for score in scores]
    total = math.fsum(scaled)
    try:
        # A shifted sum alone would misrepresent the original operation.
        norm = math.exp(peak + math.log(total))
    except OverflowError:
        raise RouteGeometryHold("STEP_OVERFLOW") from None
    if norm == 0.0:
        raise RouteGeometryHold("STEP_OVERFLOW")
    weights = [u / total for u in scaled]
    if any(w == 0 and q > 0 for w, q in zip(weights, reference)):
        raise RouteGeometryHold("STEP_SUPPORT_UNDERFLOW")
    return weights, norm


def evaluate_route_proposal(proposal, constraints=None) -> dict:
    """One Fisher-Rao exponentiated-gradient reweighting step over the
    finite candidate support. Pure function. Advisory only: this
    computes a proposal, it does not route traffic, does not claim the
    proposal is optimal or calibrated, and does not authorize
    anything."""
    if type(proposal) is not dict:
        raise RouteGeometryHold("PROPOSAL_NOT_OBJECT")
    extra = set(proposal) - set(ALLOWED_PROPOSAL_FIELDS)
    if extra:
        raise RouteGeometryHold("PROPOSAL_UNKNOWN_FIELDS")
    request_class = proposal.get("request_class")
    if (type(request_class) is not str
            or not 1 <= len(request_class) <= 128
            or request_class != request_class.strip()):
        raise RouteGeometryHold("REQUEST_CLASS_INVALID")

    rows = _validate_candidates(proposal.get("candidates"))
    reference = _validate_reference(
        proposal.get("reference_weights"), len(rows))
    cons = _validate_constraints(constraints)

    eta = proposal.get("eta")
    if type(eta) is bool or not isinstance(eta, (int, float)):
        raise RouteGeometryHold("ETA_INVALID")
    eta = _as_float(eta, "ETA_OUT_OF_RANGE")
    if not math.isfinite(eta) or not MIN_ETA < eta <= MAX_ETA:
        raise RouteGeometryHold("ETA_OUT_OF_RANGE")

    weights, norm = _reweight(reference, rows, eta)

    if cons["max_weight"] is not None and any(
            w > cons["max_weight"] + TOLERANCE for w in weights):
        raise RouteGeometryHold("CONSTRAINT_UNSATISFIABLE")
    # A candidate with zero reference mass can never gain support (the step is
    # a reweighting), so a positive minimum on it is unsatisfiable and must be
    # rejected rather than skipped.
    if cons["min_weight"] is not None and any(
            w + TOLERANCE < cons["min_weight"] for w in weights):
        raise RouteGeometryHold("CONSTRAINT_UNSATISFIABLE")

    mass_before = sum(reference)
    mass_after = sum(weights)
    if abs(mass_after - 1.0) > 1e-12:
        raise RouteGeometryHold("MASS_NOT_CONSERVED")

    kl = _discrete_kl(weights, reference)
    deltas = [
        {"candidate_id": rows[i]["candidate_id"],
         "reference_weight": reference[i],
         "proposed_weight": weights[i],
         "delta": weights[i] - reference[i]}
        for i in range(len(rows))]

    operations = [
        {"op": "exponentiated_gradient_step", "eta": eta},
        {"op": "normalize", "normalization_factor": norm},
    ]
    replay = {
        "schema": SCHEMA,
        "request_class": request_class,
        "candidates": rows,
        "reference_weights": reference,
        "eta": eta,
        "constraints": cons,
        "operations": operations,
    }
    return {
        "schema": SCHEMA,
        "status": STATUS,
        "admission": "HOLD_UNSIGNED_ADVISORY",
        "request_class": request_class,
        "candidate_count": len(rows),
        "proposed_weights": deltas,
        "normalization_factor": norm,
        "mass_before": mass_before,
        "mass_after": mass_after,
        "kl_proposed_vs_reference": kl,
        "kl_defined": kl is not None,
        "support_added": False,
        "constraint_residuals": {
            "max_weight": (cons["max_weight"], max(weights)
                           if weights else None),
            "min_weight": (cons["min_weight"], min(weights)
                           if weights else None),
        },
        "replay_operations": operations,
        "replay_digest": hashlib.sha3_256(
            _canonical(replay).encode("utf-8")).hexdigest(),
        "signature": None,
        "non_authorization": (
            "Unsigned advisory proposal. This document is not a routing "
            "decision, not a promotion, not a calibration claim, and "
            "grants no authority. Serving routes is a separate governed "
            "operation."),
        "limitations": [
            "finite_support_only: reweighting never creates support",
            "single_step: one exponentiated-gradient step, no iteration",
            "utility scores are caller-supplied evidence, not measured truth",
            "no statistical, calibration, or optimality guarantee",
            "proposals require fresh evidence and owner-controlled review "
            "before any use",
        ],
    }


def render_hold_advisory(result: dict) -> dict:
    """Render an advisory envelope. Refuses to add admission, approval,
    execution, verification, or promotion claims that are not present
    in the unsigned advisory contract."""
    if type(result) is not dict or result.get("schema") != SCHEMA:
        raise RouteGeometryHold("ENVELOPE_SOURCE_INVALID")
    if result.get("status") != STATUS:
        raise RouteGeometryHold("ENVELOPE_STATUS_INVALID")
    if result.get("signature") is not None:
        raise RouteGeometryHold("ENVELOPE_MUST_NOT_SIGN")
    return {
        "schema": SCHEMA,
        "status": STATUS,
        "admission": "HOLD_UNSIGNED_ADVISORY",
        "payload": result,
        "signature": None,
    }
