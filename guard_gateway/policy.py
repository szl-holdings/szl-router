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

def load_policy(plan: dict | None, now: float | None = None) -> GuardPolicy:
    now = time.time() if now is None else now
    if not plan:
        return BYPASS
    body = {k: v for k, v in plan.items() if k != "sha"}
    if plan.get("sha") != hashlib.sha256(_canon(body)).hexdigest():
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
            classifiers=tuple(body.get("classifiers", BYPASS.classifiers)),
            llama_guard_enabled=bool(body.get("llama_guard_enabled", False)),
            rate_per_min=int(body.get("rate_per_min", 60)), burst=int(body.get("burst", 20)),
            reason="ok")
    except (KeyError, TypeError, ValueError):
        return GuardPolicy(reason="malformed")
