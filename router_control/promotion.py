"""Canary promotion / auto-rollback controller (frontier-practices plan item #3, draft).

Stdlib only. A pure state machine plus a small actuator that moves a
weight in ``router_control.rollout_plan.PlanPublisher``.

Inputs per evaluation window (``Evidence``): for both arms, request count,
error count and p95 latency; optionally refusal rate; and a held-out eval delta
(canary score minus stable score) with its sample size.

Rules (fail closed):

* ROLLBACK if any *observed* SLO breach has at least ``min_samples_rollback``
  requests behind it: canary error rate above the absolute ceiling or above
  stable + margin; canary p95 above the ceiling or above stable * ratio;
  held-out delta below ``-max_heldout_regression``; refusal rate above stable
  + margin. Rollback is the safe direction, so it needs fewer samples.
  A *comparative* breach (against the stable arm) additionally needs at least
  ``min_samples_rollback`` stable requests; an absolute ceiling does not.
* HOLD (verdict UNKNOWN) when any metric needed to promote is missing,
  non-finite, stale, from an UNKNOWN source, or under its minimum sample size
  (canary ``min_samples_promote`` and stable ``min_stable_samples_promote``).
  UNKNOWN never promotes. Evidence whose ``source`` is blank or ``UNKNOWN``
  cannot promote; it can still trigger the safe rollback direction.
* PROMOTE_STEP to the next stage (default 1 -> 10 -> 50 -> 100) only when every
  check passes with full samples AND the next stage is within
  ``max_auto_stage_pct``. Default ceiling is 1.0: going past the first 1%
  canary needs Stephen's named yes, so the controller returns HOLD with
  reason ``needs_named_approval`` instead of moving traffic.
* After a rollback the controller is latched in ROLLED_BACK; only an explicit
  ``reset()`` (a human action) re-arms it.

Every decision is a receipt-style record: canonical JSON body, its sha256, and
the previous record's sha256 (hash chain). Records are UNSIGNED; signing is a
separate, approved step and is never faked here.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence

DEFAULT_STAGES = (1.0, 10.0, 50.0, 100.0)
RECEIPT_TYPE = "szl.router.promotion-decision/v1"

STATE_CANARY = "CANARY"
STATE_PROMOTED = "PROMOTED"
STATE_ROLLED_BACK = "ROLLED_BACK"

VERDICT_PROMOTE = "PROMOTE_STEP"
VERDICT_HOLD = "HOLD"
VERDICT_ROLLBACK = "ROLLBACK"


@dataclass(frozen=True)
class SLOPolicy:
    max_error_rate: float = 0.02
    error_rate_margin: float = 0.005
    max_p95_ms: float = 8000.0
    p95_ratio: float = 1.25
    max_heldout_regression: float = 0.01
    refusal_margin: float = 0.03
    min_samples_promote: int = 500
    min_samples_rollback: int = 50
    min_stable_samples_promote: int = 500
    min_heldout_samples: int = 200
    max_evidence_age_s: float = 900.0
    stages: Sequence[float] = DEFAULT_STAGES
    max_auto_stage_pct: float = 1.0


@dataclass(frozen=True)
class ArmStats:
    requests: Optional[int] = None
    errors: Optional[int] = None
    p95_ms: Optional[float] = None
    refusal_rate: Optional[float] = None

    @property
    def error_rate(self) -> Optional[float]:
        if not _is_count(self.requests) or not _is_count(self.errors) or self.requests == 0:
            return None
        if self.errors > self.requests:
            return None
        return self.errors / self.requests


@dataclass(frozen=True)
class Evidence:
    route: str
    stable: Optional[ArmStats]
    canary: Optional[ArmStats]
    heldout_delta: Optional[float] = None
    heldout_samples: Optional[int] = None
    observed_at: Optional[float] = None  # unix seconds
    source: str = "UNKNOWN"


@dataclass
class Decision:
    route: str
    state_before: str
    state_after: str
    stage_before_pct: float
    stage_after_pct: float
    verdict: str
    reasons: List[str]
    checks: Dict[str, str]
    evidence: Dict[str, Any]
    decided_at: float
    prev_sha256: Optional[str]
    sha256: str = ""
    receipt_type: str = RECEIPT_TYPE
    signature: str = "UNSIGNED"

    def body(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("sha256")
        return d


def _is_count(v: Any) -> bool:
    return isinstance(v, int) and _finite(v) and v >= 0


def _finite(v: Any) -> bool:
    try:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    except OverflowError:  # integer too large for floating-point telemetry
        return False


def canonical_sha256(body: Dict[str, Any]) -> str:
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                     allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass
class PromotionController:
    route: str
    policy: SLOPolicy = field(default_factory=SLOPolicy)
    state: str = STATE_CANARY
    stage_index: int = 0
    history: List[Decision] = field(default_factory=list)

    @property
    def stage_pct(self) -> float:
        if self.state == STATE_ROLLED_BACK:
            return 0.0
        return float(self.policy.stages[self.stage_index])

    def reset(self) -> None:
        """Human re-arm after a rollback. Back to the first stage."""
        self.state = STATE_CANARY
        self.stage_index = 0

    # ---- evaluation -------------------------------------------------------
    def _checks(self, ev: Evidence, now: float) -> Dict[str, str]:
        p = self.policy
        c: Dict[str, str] = {}
        fresh = _finite(ev.observed_at) and 0 <= now - ev.observed_at <= p.max_evidence_age_s
        c["evidence_fresh"] = "PASS" if fresh else "UNKNOWN"

        canary = ev.canary if isinstance(ev.canary, ArmStats) else ArmStats()
        stable = ev.stable if isinstance(ev.stable, ArmStats) else ArmStats()
        n = canary.requests if _is_count(canary.requests) else None
        sn = stable.requests if _is_count(stable.requests) else None

        src = ev.source.strip().upper() if isinstance(ev.source, str) else ""
        c["evidence_source"] = "PASS" if src and src != "UNKNOWN" else "UNKNOWN"
        c["stable_samples"] = "PASS" if sn is not None and sn >= p.min_stable_samples_promote else "UNKNOWN"

        def _gate(abs_breach: bool, cmp_breach: Optional[bool]) -> str:
            """Only a comparison or a promotion requires a usable baseline."""
            if n is None or n < p.min_samples_rollback:
                return "UNKNOWN"
            if abs_breach:
                return "FAIL"
            if cmp_breach is None or sn is None or sn < p.min_samples_rollback:
                return "UNKNOWN"
            if cmp_breach:
                return "FAIL"
            if n < p.min_samples_promote or sn < p.min_stable_samples_promote:
                return "UNKNOWN"
            return "PASS"

        ce, se = canary.error_rate, stable.error_rate
        if ce is None:
            c["error_rate"] = "UNKNOWN"
        else:
            c["error_rate"] = _gate(
                ce > p.max_error_rate, ce > se + p.error_rate_margin if se is not None else None)

        cp, sp = canary.p95_ms, stable.p95_ms
        if not _finite(cp) or cp < 0:
            c["p95_latency"] = "UNKNOWN"
        else:
            c["p95_latency"] = _gate(
                cp > p.max_p95_ms, cp > sp * p.p95_ratio if _finite(sp) and sp >= 0 else None)

        cr, sr = canary.refusal_rate, stable.refusal_rate
        if _finite(cr) and 0 <= cr <= 1 and _finite(sr) and 0 <= sr <= 1:
            c["refusal_rate"] = _gate(False, cr > sr + p.refusal_margin)
        else:
            c["refusal_rate"] = "UNKNOWN"

        hn = ev.heldout_samples if _is_count(ev.heldout_samples) else None
        if not _finite(ev.heldout_delta) or hn is None:
            c["heldout_delta"] = "UNKNOWN"
        else:
            breach = ev.heldout_delta < -p.max_heldout_regression
            if breach and hn >= min(p.min_heldout_samples, p.min_samples_rollback):
                c["heldout_delta"] = "FAIL"
            elif hn < p.min_heldout_samples:
                c["heldout_delta"] = "UNKNOWN"
            else:
                c["heldout_delta"] = "FAIL" if breach else "PASS"
        return c

    def evaluate(self, ev: Evidence, now: Optional[float] = None) -> Decision:
        now = time.time() if now is None else now
        before_state, before_pct = self.state, self.stage_pct
        if ev.route != self.route:
            raise ValueError(f"evidence route {ev.route!r} != controller route {self.route!r}")
        checks = self._checks(ev, now)
        reasons: List[str] = []

        if self.state == STATE_ROLLED_BACK:
            verdict, reasons = VERDICT_HOLD, ["latched_rolled_back_needs_human_reset"]
        elif self.state == STATE_PROMOTED:
            verdict, reasons = VERDICT_HOLD, ["already_promoted"]
        else:
            failed = sorted(k for k, v in checks.items() if v == "FAIL")
            # stale evidence cannot trigger rollback either way: it is not evidence
            if failed and checks["evidence_fresh"] == "PASS":
                verdict = VERDICT_ROLLBACK
                reasons = [f"slo_breach:{k}" for k in failed]
                self.state = STATE_ROLLED_BACK
            else:
                unknown = sorted(k for k, v in checks.items() if v != "PASS")
                if unknown:
                    verdict = VERDICT_HOLD
                    reasons = [f"unknown:{k}" for k in unknown]
                elif self.stage_index + 1 >= len(self.policy.stages):
                    verdict, reasons = VERDICT_HOLD, ["final_stage"]
                    self.state = STATE_PROMOTED
                else:
                    nxt = float(self.policy.stages[self.stage_index + 1])
                    if nxt > self.policy.max_auto_stage_pct:
                        verdict = VERDICT_HOLD
                        reasons = [f"needs_named_approval:stage_{nxt:g}pct"]
                    else:
                        verdict, reasons = VERDICT_PROMOTE, [f"all_checks_pass:to_{nxt:g}pct"]
                        self.stage_index += 1
                        if self.stage_index + 1 >= len(self.policy.stages):
                            self.state = STATE_PROMOTED

        prev = self.history[-1].sha256 if self.history else None
        d = Decision(
            route=self.route, state_before=before_state, state_after=self.state,
            stage_before_pct=before_pct, stage_after_pct=self.stage_pct, verdict=verdict,
            reasons=reasons, checks=checks, evidence=_evidence_dict(ev), decided_at=now,
            prev_sha256=prev,
        )
        d.sha256 = canonical_sha256(d.body())
        self.history.append(d)
        return d


def _evidence_dict(ev: Evidence) -> Dict[str, Any]:
    def arm(a: Optional[ArmStats]) -> Optional[Dict[str, Any]]:
        if not isinstance(a, ArmStats):
            return None
        return {k: (v if (v is None or _finite(v)) else "NON_FINITE")
                for k, v in asdict(a).items()}
    return {
        "route": ev.route, "stable": arm(ev.stable), "canary": arm(ev.canary),
        "heldout_delta": ev.heldout_delta if _finite(ev.heldout_delta) else None,
        "heldout_samples": ev.heldout_samples if _is_count(ev.heldout_samples) else None,
        "observed_at": ev.observed_at if _finite(ev.observed_at) else None,
        "source": ev.source if isinstance(ev.source, str) else "UNKNOWN",
    }


def verify_chain(decisions: Sequence[Decision]) -> bool:
    prev = None
    for d in decisions:
        if d.prev_sha256 != prev or canonical_sha256(d.body()) != d.sha256:
            return False
        prev = d.sha256
    return True


def apply_decision(decision: Decision, publisher: Any, *,
                   approved_by: Optional[str] = None) -> float:
    """Actuate a decision on router_control's ``PlanPublisher``.

    ROLLBACK -> ``publisher.rollback`` (weight 0, latched until a human
    reset); PROMOTE_STEP -> new stage weight (the publisher still refuses a
    weight above its ``max_auto_stage_pct`` without ``approved_by``); HOLD
    leaves the plan untouched. Returns the weight now in the plan. The caller
    republishes the plan afterwards; the data plane never changes weights.
    """
    if decision.verdict == VERDICT_ROLLBACK:
        publisher.rollback(decision.route, latched_by="router_control.promotion",
                           reason=",".join(decision.reasons) or "rollback")
        return 0.0
    if decision.verdict == VERDICT_PROMOTE:
        return publisher.set_canary_weight(decision.route, decision.stage_after_pct,
                                           approved_by=approved_by)
    state = publisher.plans().get(decision.route)
    if state is None:  # HOLD on a route the publisher does not know: nothing is routed to a canary
        return 0.0
    return 0.0 if state.latch else float(state.canary_weight_pct)
