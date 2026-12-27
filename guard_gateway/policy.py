"""Consume a guard plan. The digest detects corruption, it does not authenticate a publisher."""
from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass


def _canon(body: dict) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


@dataclass(frozen=True)
class GuardPolicy:
    plan_id: str = ""
    valid: bool = False
    canary_pct: float = 0.0
    mode: str = "bypass"
    chat_mode: str = "abstain"
    classifiers: tuple[str, ...] = ("nvidia/Nemotron-3-Content-Safety",)
    llama_guard_enabled: bool = False
    rate_per_min: int = 60
    burst: int = 20
    input_timeout_ms: int = 300
    output_timeout_ms: int = 400
    reason: str = "no_plan"
    issued_at: float = 0.0
    expires_at: float = 0.0

    def active(self, now: float) -> bool:
        return (
            self.valid and self.mode in ("shadow", "enforce")
            and self.issued_at <= now < self.expires_at
        )


BYPASS = GuardPolicy()


def _number(value: object) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("expected a finite number")
    return float(value)


def _positive_int(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("expected a positive integer")
    return value


def _timeout_ms(body: dict, key: str, default: int) -> int:
    value = _number(body.get(key, default))
    if value < 1:
        raise ValueError(key)
    return min(int(value), default)


def _classifiers(body: dict) -> tuple[str, ...]:
    pins = body.get("classifiers", BYPASS.classifiers)
    if not isinstance(pins, (list, tuple)) or not pins or not all(
        isinstance(pin, str) and pin.strip() for pin in pins
    ):
        raise ValueError("classifiers")
    return tuple(pins)


def load_policy(plan: dict | None, now: float | None = None) -> GuardPolicy:
    if plan is None or plan == {}:
        return BYPASS
    if not isinstance(plan, dict):
        return GuardPolicy(reason="malformed")
    try:
        body = {key: value for key, value in plan.items() if key != "sha"}
        if plan.get("sha") != hashlib.sha256(_canon(body)).hexdigest():
            return GuardPolicy(reason="bad_hash")

        plan_id = body["plan_id"]
        if not isinstance(plan_id, str) or not plan_id.strip():
            raise ValueError("plan_id")
        plan_id.encode("utf-8")  # Used as the sticky hash salt.
        issued = _number(body["issued_at"])
        expires = _number(issued + _number(body["ttl"]))
        if expires <= issued:
            raise ValueError("ttl")
        current = time.time() if now is None else _number(now)
        if current < issued:
            return GuardPolicy(plan_id=plan_id, reason="not_yet_valid")
        if current >= expires:
            return GuardPolicy(plan_id=plan_id, reason="stale")

        mode = body.get("mode", "bypass")
        if mode not in ("bypass", "shadow", "enforce"):
            return GuardPolicy(reason="bad_mode")
        chat = body.get("chat_mode", "abstain")
        llama = body.get("llama_guard_enabled", False)
        if chat not in ("abstain", "pass") or type(llama) is not bool:
            raise ValueError("invalid guard options")

        return GuardPolicy(
            plan_id=plan_id, valid=True, issued_at=issued, expires_at=expires,
            mode=mode, chat_mode=chat, llama_guard_enabled=llama,
            canary_pct=min(max(_number(body.get("canary_pct", 0)), 0.0), 1.0),
            classifiers=_classifiers(body),
            rate_per_min=_positive_int(body.get("rate_per_min", BYPASS.rate_per_min)),
            burst=_positive_int(body.get("burst", BYPASS.burst)),
            input_timeout_ms=_timeout_ms(body, "input_timeout_ms", BYPASS.input_timeout_ms),
            output_timeout_ms=_timeout_ms(body, "output_timeout_ms", BYPASS.output_timeout_ms),
            reason="ok",
        )
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return GuardPolicy(reason="malformed")
