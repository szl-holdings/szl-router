"""Policy published by router_control. Missing/stale/bad-hash => bypass (never enforce on guesswork)."""
from __future__ import annotations
import hashlib, json, time
from dataclasses import dataclass, field

def _canon(d: dict) -> bytes:
    return json.dumps(d, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()

@dataclass(frozen=True)
class GuardPolicy:
    plan_id: str = ""
    valid: bool = False
    canary_pct: float = 0.0            # share of traffic routed THROUGH the gateway (rest bypasses)
    mode: str = "bypass"               # bypass | shadow | enforce
    chat_mode: str = "abstain"         # abstain | pass  (chat configurable; default safe refusal)
    classifiers: tuple = ("nvidia/Nemotron-3-Content-Safety",)
    llama_guard_enabled: bool = False  # off until a named yes
    rate_per_min: int = 60
    burst: int = 20
    input_timeout_ms: int = 300
    output_timeout_ms: int = 400
    reason: str = "no_plan"

BYPASS = GuardPolicy()

def _timeout_ms(body: dict, key: str, default: int) -> int:
    """Plan may only TIGHTEN a deadline (1..default ms), never loosen it."""
    if key not in body:
        return default
    v = body[key]
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v < 1:
        raise ValueError(key)
    return int(min(v, default))


def _classifiers(body: dict) -> tuple:
    if "classifiers" not in body:
        return BYPASS.classifiers
    c = body["classifiers"]
    if not isinstance(c, (list, tuple)) or not c or not all(isinstance(x, str) and x.strip() for x in c):
        raise ValueError("classifiers")  # empty / non-string => malformed => bypass
    return tuple(c)


def load_policy(plan: dict | None, now: float | None = None) -> GuardPolicy:
    now = time.time() if now is None else now
    if not plan:
        return BYPASS
    if not isinstance(plan, dict):
        return GuardPolicy(reason="malformed")
    body = {k: v for k, v in plan.items() if k != "sha"}
    try:  # NaN/Infinity (json.loads accepts them) or non-serialisable values => malformed
        digest = hashlib.sha256(_canon(body)).hexdigest()
    except (ValueError, TypeError):
        return GuardPolicy(reason="malformed")
    if plan.get("sha") != digest:
        return GuardPolicy(reason="bad_hash")
    try:
        if now > float(body["issued_at"]) + float(body["ttl"]):
            return GuardPolicy(plan_id=str(body.get("plan_id", "")), reason="stale")
        mode = body.get("mode", "bypass")
        if mode not in ("bypass", "shadow", "enforce"):
            return GuardPolicy(reason="bad_mode")
        pct = min(max(float(body.get("canary_pct", 0.0)), 0.0), 1.0)  # ceiling 1% until a named yes
        return GuardPolicy(
            plan_id=str(body["plan_id"]), valid=True, canary_pct=pct, mode=mode,
            chat_mode=body.get("chat_mode", "abstain") if body.get("chat_mode") in ("abstain", "pass") else "abstain",
            classifiers=_classifiers(body),
            llama_guard_enabled=bool(body.get("llama_guard_enabled", False)),
            rate_per_min=int(body.get("rate_per_min", 60)), burst=int(body.get("burst", 20)),
            input_timeout_ms=_timeout_ms(body, "input_timeout_ms", GuardPolicy.input_timeout_ms),
            output_timeout_ms=_timeout_ms(body, "output_timeout_ms", GuardPolicy.output_timeout_ms),
            reason="ok")
    except (KeyError, TypeError, ValueError, OverflowError):
        return GuardPolicy(reason="malformed")
