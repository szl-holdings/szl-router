"""Weighted stable/canary routing with sticky hashing and an optional shadow mirror.

Frontier-practices plan item #3 (draft, Saywa). Stdlib only.

Contract
--------
* A *route plan* maps one logical model name to a ``stable`` target and an
  optional ``canary`` target with a weight in percent (0..100, default 1.0).
* Selection is sticky: the bucket is ``sha256(salt | route | sticky_key)``
  mod 10_000, so a tenant (or request id when no tenant is known) always lands
  on the same arm while the weight is unchanged. Raising the weight only moves
  keys stable -> canary, never canary -> stable (monotone buckets).
* Shadow mode is OFF by default. When a plan sets ``shadow: true`` the request
  is mirrored to the shadow target on a background thread. The mirror is
  fire-and-forget: its response is discarded, its errors are swallowed and
  counted, and it can never change, delay or fail the caller's answer. Only a
  small metadata record (arm, latency, ok/error) is handed to an optional
  observer callback; the mirrored response body is never returned.
* Fail closed toward stable: a missing, malformed or disabled plan, a bad
  weight, or ``SZL_ROLLOUT_KILL=1`` routes everything to stable.
* Nothing here dispatches provider traffic by itself; the caller passes the
  selected logical model to ``core.chat`` as before.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional

BUCKETS = 10_000
DEFAULT_CANARY_WEIGHT_PCT = 1.0
MAX_SHADOW_INFLIGHT = 8
ENV_CONFIG = "SZL_ROLLOUT_CONFIG"
ENV_KILL = "SZL_ROLLOUT_KILL"


class RolloutConfigError(ValueError):
    """Raised for a malformed rollout plan; callers fall back to stable."""


@dataclass(frozen=True)
class RoutePlan:
    route: str
    stable: str
    canary: Optional[str] = None
    canary_weight_pct: float = DEFAULT_CANARY_WEIGHT_PCT
    shadow: bool = False
    shadow_target: Optional[str] = None
    salt: str = "szl-rollout-v1"

    def __post_init__(self) -> None:
        if not isinstance(self.route, str) or not self.route:
            raise RolloutConfigError("route must be a non-empty string")
        if not isinstance(self.stable, str) or not self.stable:
            raise RolloutConfigError("stable must be a non-empty string")
        if self.canary is not None and (not isinstance(self.canary, str) or not self.canary):
            raise RolloutConfigError("canary must be a non-empty string or null")
        w = self.canary_weight_pct
        if isinstance(w, bool) or not isinstance(w, (int, float)) or not math.isfinite(w):
            raise RolloutConfigError("canary_weight_pct must be a finite number")
        if not 0.0 <= float(w) <= 100.0:
            raise RolloutConfigError("canary_weight_pct must be within 0..100")
        if not isinstance(self.shadow, bool):
            raise RolloutConfigError("shadow must be a boolean")
        if self.shadow and not (self.shadow_target or self.canary):
            raise RolloutConfigError("shadow=true needs shadow_target or canary")

    @property
    def mirror_target(self) -> Optional[str]:
        return (self.shadow_target or self.canary) if self.shadow else None


@dataclass(frozen=True)
class Selection:
    route: str
    arm: str  # "stable" | "canary"
    target: str
    bucket: int
    canary_weight_pct: float
    shadow_target: Optional[str]
    reason: str

    def as_receipt_block(self) -> Dict[str, Any]:
        return {
            "route": self.route,
            "arm": self.arm,
            "target": self.target,
            "bucket": self.bucket,
            "canary_weight_pct": self.canary_weight_pct,
            "shadow": self.shadow_target is not None,
            "reason": self.reason,
        }


def bucket_of(route: str, sticky_key: str, salt: str = "szl-rollout-v1") -> int:
    digest = hashlib.sha256(f"{salt}|{route}|{sticky_key}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % BUCKETS


def sticky_key_for(tenant_id: Optional[str], request_id: Optional[str]) -> str:
    """Tenant id wins (per-tenant stickiness); else request id; else a fixed key."""
    if tenant_id:
        return f"t:{tenant_id}"
    if request_id:
        return f"r:{request_id}"
    return "anon"


def plan_from_mapping(route: str, raw: Mapping[str, Any]) -> RoutePlan:
    if not isinstance(raw, Mapping):
        raise RolloutConfigError(f"plan for {route!r} must be an object")
    allowed = {"stable", "canary", "canary_weight_pct", "shadow", "shadow_target", "salt"}
    extra = set(raw) - allowed
    if extra:
        raise RolloutConfigError(f"unknown plan keys for {route!r}: {sorted(extra)}")
    return RoutePlan(
        route=route,
        stable=raw.get("stable"),
        canary=raw.get("canary"),
        canary_weight_pct=raw.get("canary_weight_pct", DEFAULT_CANARY_WEIGHT_PCT),
        shadow=raw.get("shadow", False),
        shadow_target=raw.get("shadow_target"),
        salt=raw.get("salt", "szl-rollout-v1"),
    )


def load_plans(source: Optional[str] = None) -> Dict[str, RoutePlan]:
    """Load plans from a JSON file path (or ``$SZL_ROLLOUT_CONFIG``).

    Unset -> no plans (every model passes through unchanged). Malformed ->
    ``RolloutConfigError``; the router should refuse to start rather than
    guess (fail closed at boot, never at request time).
    """
    path = source if source is not None else os.environ.get(ENV_CONFIG, "").strip()
    if not path:
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    routes = data.get("routes") if isinstance(data, dict) else None
    if not isinstance(routes, dict):
        raise RolloutConfigError("rollout config needs a top-level 'routes' object")
    return {name: plan_from_mapping(name, raw) for name, raw in routes.items()}


class Rollout:
    """Holds plans and current weights; the promotion controller mutates weights."""

    def __init__(self, plans: Optional[Mapping[str, RoutePlan]] = None) -> None:
        self._lock = threading.Lock()
        self._plans: Dict[str, RoutePlan] = dict(plans or {})

    def plans(self) -> Dict[str, RoutePlan]:
        with self._lock:
            return dict(self._plans)

    def set_canary_weight(self, route: str, weight_pct: float) -> RoutePlan:
        with self._lock:
            old = self._plans[route]
            new = RoutePlan(route=old.route, stable=old.stable, canary=old.canary,
                            canary_weight_pct=weight_pct, shadow=old.shadow,
                            shadow_target=old.shadow_target, salt=old.salt)
            self._plans[route] = new
            return new

    def select(self, route: str, *, tenant_id: Optional[str] = None,
               request_id: Optional[str] = None) -> Selection:
        with self._lock:
            plan = self._plans.get(route)
        if plan is None:
            return Selection(route, "stable", route, -1, 0.0, None, "no_plan")
        if os.environ.get(ENV_KILL, "").strip() == "1":
            return Selection(route, "stable", plan.stable, -1, 0.0, None, "kill_switch")
        key = sticky_key_for(tenant_id, request_id)
        b = bucket_of(route, key, plan.salt)
        threshold = int(round(float(plan.canary_weight_pct) * BUCKETS / 100.0))
        if plan.canary and b < threshold:
            return Selection(route, "canary", plan.canary, b, float(plan.canary_weight_pct),
                             plan.mirror_target if plan.mirror_target != plan.canary else None,
                             "weighted")
        return Selection(route, "stable", plan.stable, b, float(plan.canary_weight_pct),
                         plan.mirror_target, "weighted" if plan.canary else "stable_only")


@dataclass
class ShadowStats:
    started: int = 0
    ok: int = 0
    errors: int = 0
    dropped: int = 0
    records: list = field(default_factory=list)


class ShadowMirror:
    """Fire-and-forget mirror. ``mirror`` never raises and never returns a body."""

    def __init__(self, send: Callable[[str, Any], Any], *,
                 observer: Optional[Callable[[Dict[str, Any]], None]] = None,
                 max_inflight: int = MAX_SHADOW_INFLIGHT) -> None:
        self._send = send
        self._observer = observer
        self._sem = threading.BoundedSemaphore(max_inflight)
        self.stats = ShadowStats()
        self._threads: list = []
        self._lock = threading.Lock()

    def mirror(self, target: Optional[str], payload: Any) -> None:
        if not target:
            return None
        if not self._sem.acquire(blocking=False):
            with self._lock:
                self.stats.dropped += 1
            return None
        t = threading.Thread(target=self._run, args=(target, payload), daemon=True)
        with self._lock:
            self.stats.started += 1
            self._threads.append(t)
        t.start()
        return None

    def _run(self, target: str, payload: Any) -> None:
        started = time.monotonic()
        ok = False
        try:
            self._send(target, payload)  # response intentionally discarded
            ok = True
        except Exception:  # noqa: BLE001 - shadow errors must never surface
            ok = False
        finally:
            rec = {"arm": "shadow", "target": target, "ok": ok,
                   "latency_ms": int((time.monotonic() - started) * 1000)}
            with self._lock:
                if ok:
                    self.stats.ok += 1
                else:
                    self.stats.errors += 1
                self.stats.records.append(rec)
            self._sem.release()
            if self._observer is not None:
                try:
                    self._observer(rec)
                except Exception:  # noqa: BLE001
                    pass

    def join(self, timeout: float = 5.0) -> None:
        with self._lock:
            threads = list(self._threads)
        for t in threads:
            t.join(timeout)
