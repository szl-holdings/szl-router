"""Direct provider-model statistics from recorded routing attempts.

2026-11-20 three-brain study consensus: DIRECT STATISTICS FIRST. Any
fixed-point standing (see trust_rank.py) must beat this scorecard in a
pre-registered inert comparison before it influences anything at all; until
then, this module is the honest telemetry surface.

Disclosure-only: this module computes, it never qualifies, reorders, or arms.
Every number here is an ESTIMATE from recorded evidence, with uncertainty
stated fail-closed (Wilson 95% lower bound on the success share). It is NOT
sovereign (it claims no hardware), spends nothing, and holds no secrets:
attempts arrive as plain data, keys are never read. Pure stdlib; no network.
"""
from __future__ import annotations

import math
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

# An attempt record: (provider, model, ok, latency_s, ts_epoch_s).
Attempt = Tuple[str, str, bool, Optional[float], float]

_CARD_KEYS = frozenset({
    "provider", "model", "samples", "successes", "failures",
    "success_rate", "success_rate_wilson95_lower", "latency_mean_s",
    "latency_p50_s", "latency_p95_s", "evidence_sufficient", "note",
})


def wilson_lower(successes: int, samples: int, z: float = 1.96) -> float:
    """Fail-closed Wilson score lower bound on a success share.

    With no samples the honest lower bound is 0.0: absence of evidence is
    not a good score, it is no score at all.
    """
    if samples <= 0 or successes < 0 or successes > samples:
        return 0.0
    n = float(samples)
    phat = successes / n
    denom = 1.0 + z * z / n
    centre = phat + z * z / (2.0 * n)
    margin = z * math.sqrt(phat * (1.0 - phat) / n + z * z / (4.0 * n * n))
    return max(0.0, min(1.0, (centre - margin) / denom))


def _quantile(sorted_values: Sequence[float], q: float) -> float:
    """Deterministic, interpolation-free conservative quantile (ceil index)."""
    if not sorted_values:
        return 0.0
    idx = max(0, min(len(sorted_values) - 1, int(math.ceil(q * len(sorted_values))) - 1))
    return sorted_values[idx]


def _valid_seconds(value: Any) -> bool:
    # The comparison also handles integers too large to convert to float.
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max


def _budget_card(group: Sequence[Attempt], budget_s: float) -> Dict[str, Any]:
    met = 0
    unknown = 0
    for _, _, ok, latency, _ in group:
        if ok:
            if not _valid_seconds(latency):
                unknown += 1
            elif latency <= budget_s:
                met += 1
    n = len(group)
    return {
        "attempts": n,
        "successes_within_budget": met,
        "successes_without_valid_latency": unknown,
        "confirmed_share": met / n,
        "possible_share": (met + unknown) / n,
        # Preserve the exact zero boundary despite Wilson roundoff.
        "confirmed_share_wilson95_lower": wilson_lower(met, n) if met else 0.0,
    }


def scorecard(attempts: Sequence[Attempt], *, window_s: Optional[float] = None,
              min_samples: int = 30, latency_budget_s: Optional[float] = None) -> Dict[str, Any]:
    """Per-(provider, model) statistics over recorded attempts.

    window_s: recency window measured PER CARD against that card's own
        latest attempt (stale evidence is stale standing, and one card's
        fresh traffic must never keep another card's stale rows alive):
        None = no window; 0 = exactly the latest timestamp per card;
        > 0 = attempts within that many seconds of the card's latest.
        Negative values raise ValueError.
    min_samples: a card is "evidence_sufficient" (worth reading) only at or
        above this sample count; below it the card is disclosed as
        insufficient evidence. This flag is INFORMATION ABOUT THE CARD,
        never a qualification.

    latency_budget_s: if supplied, report the share of retained attempts
        that both succeeded and finished within this many seconds, inclusive.
        Successful attempts without usable timing only enter the possible share.

    Card keys are pinned by test: this structure must never grow a
    "qualified" or "armed" field. Adding one is a doctrine violation.
    """
    if window_s is not None and window_s < 0:
        raise ValueError("window_s must be None, 0, or positive")

    if latency_budget_s is not None and not _valid_seconds(latency_budget_s):
        raise ValueError("latency_budget_s must be a finite nonnegative number")

    grouped: Dict[Tuple[str, str], List[Attempt]] = {}
    for r in attempts:
        if latency_budget_s is not None:
            if type(r[2]) is not bool:
                raise ValueError("attempt success must be a boolean")
            latency = r[3]
            if latency is not None and (
                type(latency) not in (int, float)
                or (type(latency) is int and abs(latency) > sys.float_info.max)
            ):
                raise ValueError("attempt latency must be a float-compatible number or None")
        grouped.setdefault((r[0], r[1]), []).append(r)

    if window_s is not None:
        kept: Dict[Tuple[str, str], List[Attempt]] = {}
        for key, group in grouped.items():
            latest = max(r[4] for r in group)
            if window_s == 0:
                window_rows = [r for r in group if r[4] == latest]
            else:
                window_rows = [r for r in group if latest - r[4] <= window_s]
            # Defensive only: a per-card window always retains at least the
            # card's own latest attempt, so no card can be erased by another
            # card's freshness (the old global-window bug).
            if window_rows:
                kept[key] = window_rows
        grouped = kept

    cards = {}
    budget_cards = {}
    for (provider, model), group in sorted(grouped.items()):
        samples = len(group)
        successes = sum(1 for r in group if r[2])
        latencies = sorted(float(r[3]) for r in group
                           if r[3] is not None and math.isfinite(float(r[3])))
        card = {
            "provider": provider,
            "model": model,
            "samples": samples,
            "successes": successes,
            "failures": samples - successes,
            "success_rate": successes / samples if samples else 0.0,
            "success_rate_wilson95_lower": wilson_lower(successes, samples),
            "latency_mean_s": (sum(latencies) / len(latencies)) if latencies else 0.0,
            "latency_p50_s": _quantile(latencies, 0.50),
            "latency_p95_s": _quantile(latencies, 0.95),
            "evidence_sufficient": samples >= min_samples,
            "note": "estimates from recorded attempts only; not qualification",
        }
        if set(card) != _CARD_KEYS:  # pragma: no cover - structural guard
            raise RuntimeError("scorecard card keys drifted")
        key = "%s:%s" % (provider, model)
        if key in cards:
            # Fail-closed: composed-key collisions between different
            # (provider, model) groups must never silently overwrite a card.
            raise ValueError("scorecard key collision between groups: %r" % key)
        cards[key] = card
        if latency_budget_s is not None:
            budget_cards[key] = _budget_card(group, latency_budget_s)

    output = {
        "schema": "szl.router.scorecard/v1",
        "window_s": window_s,
        "min_samples": min_samples,
        "cards": cards,
        "note": "direct statistics; disclosure-only; consumes nothing, ranks "
                "nothing, qualifies nothing",
    }
    if latency_budget_s is not None:
        output["latency_budget"] = {"seconds": latency_budget_s, "cards": budget_cards}
    return output
