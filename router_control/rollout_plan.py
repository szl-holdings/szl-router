"""Rollout plan publisher: router_control is the single writer (ADR-0018 #3).

``router_control`` owns rollout policy. It publishes a versioned,
content-hashed, TTL'd plan; ``szl_router`` (the data plane) only verifies and
executes it. Stdlib only, and deliberately free of any ``szl_router`` import
so the router_control image stays self-contained.

Plan document (schema ``szl.router.rollout-plan/v1``)::

    {"schema", "plan_id", "version", "issued_at", "ttl_s", "salt", "routes", "sha256"}

* ``sha256`` is the sha256 of the canonical JSON (sorted keys, compact,
  ``allow_nan=False``) of every other field.
* ``version`` increases on every publish; the data plane rejects a replayed
  older version of the same ``plan_id``.
* ``salt`` (the sticky-routing salt) is minted with the ``plan_id`` and only
  changes when ``rotate_plan_id()`` mints a new ``plan_id``.
* ``ttl_s``: the controller must republish before it lapses. A plan that is
  not refreshed in time sends the data plane 100% to stable.

Authenticity: ``sha256`` is integrity only (anyone who can write the file can
recompute it). When the publisher has a ``mac_key`` it adds ``mac`` = HMAC-SHA256
over the canonical JSON of every field except ``sha256`` and ``mac``; the data
plane, holding the same key, rejects a plan without a valid ``mac``. Without a
key the plan is unauthenticated and the data plane refuses any route above
``MAX_UNAUTHENTICATED_WEIGHT_PCT`` (1%), so ``build()`` refuses to emit one.

Rollback latch: ``rollback()`` sets the canary weight to 0 and records
``latched_by`` and ``reason``. While latched, no weight change is accepted.
Only ``reset_latch()`` by a named human clears it, and weight stays 0 until
the human sets it again. Shadow is off unless a route explicitly turns it on.
The publisher will not set a weight above ``max_auto_stage_pct`` (default 1.0)
without a named approval.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional

PLAN_SCHEMA = "szl.router.rollout-plan/v1"
DEFAULT_TTL_S = 300.0
MAX_TTL_S = 86_400.0
DEFAULT_CANARY_WEIGHT_PCT = 1.0
MAX_UNAUTHENTICATED_WEIGHT_PCT = 1.0  # the data plane enforces the same value (a test pins them equal)
# Actors that may never clear a latch: a reset is a human act.
AUTOMATED_ACTORS = frozenset({"", "auto", "router_control", "router_control.promotion",
                              "promotion", "controller", "system"})


class PlanPolicyError(ValueError):
    """A requested plan change that router_control refuses to publish."""


class LatchedError(PlanPolicyError):
    """The route is latched after a rollback; only a human reset clears it."""


class NeedsNamedApproval(PlanPolicyError):
    """The weight is above ``max_auto_stage_pct`` and no named approval was given."""


def canonical_bytes(body: Mapping[str, Any]) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def plan_sha256(doc: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes({k: v for k, v in doc.items() if k != "sha256"})).hexdigest()


def plan_mac(doc: Mapping[str, Any], key: bytes) -> str:
    body = {k: v for k, v in doc.items() if k not in ("sha256", "mac")}
    return hmac.new(key, canonical_bytes(body), hashlib.sha256).hexdigest()


def _nonempty_str(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


@dataclass
class RouteState:
    stable: str
    canary: Optional[str] = None
    canary_weight_pct: float = DEFAULT_CANARY_WEIGHT_PCT
    shadow: bool = False
    shadow_target: Optional[str] = None
    latch: Optional[Dict[str, Any]] = None

    def as_plan(self) -> Dict[str, Any]:
        return {
            "stable": self.stable,
            "canary": self.canary,
            "canary_weight_pct": 0.0 if self.latch else float(self.canary_weight_pct),
            "shadow": self.shadow,
            "shadow_target": self.shadow_target,
            "latch": dict(self.latch) if self.latch else None,
        }


@dataclass
class PlanPublisher:
    ttl_s: float = DEFAULT_TTL_S
    max_auto_stage_pct: float = 1.0
    clock: Callable[[], float] = time.time
    plan_id: str = field(default_factory=lambda: "plan-" + secrets.token_hex(8))
    salt: str = field(default_factory=lambda: secrets.token_hex(16))
    version: int = 0
    routes: Dict[str, RouteState] = field(default_factory=dict)
    audit: List[Dict[str, Any]] = field(default_factory=list)
    mac_key: Optional[bytes] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.mac_key is not None and (not isinstance(self.mac_key, (bytes, bytearray))
                                         or len(self.mac_key) < 16):
            raise PlanPolicyError("mac_key must be bytes of >= 16 bytes")
        if (isinstance(self.ttl_s, bool) or not isinstance(self.ttl_s, (int, float))
                or not math.isfinite(self.ttl_s) or not 0 < self.ttl_s <= MAX_TTL_S):
            raise PlanPolicyError(f"ttl_s must be within (0, {MAX_TTL_S:g}]")
        if not _nonempty_str(self.plan_id) or len(self.salt) < 16:
            raise PlanPolicyError("plan_id must be non-empty and salt >= 16 chars")

    # ---- policy ----------------------------------------------------------

    def set_route(self, route: str, *, stable: str, canary: Optional[str] = None,
                  canary_weight_pct: float = DEFAULT_CANARY_WEIGHT_PCT,
                  shadow: bool = False, shadow_target: Optional[str] = None,
                  approved_by: Optional[str] = None) -> RouteState:
        if not _nonempty_str(route) or not _nonempty_str(stable):
            raise PlanPolicyError("route and stable must be non-empty strings")
        if canary is not None and not _nonempty_str(canary):
            raise PlanPolicyError("canary must be a non-empty string or None")
        if not isinstance(shadow, bool):
            raise PlanPolicyError("shadow must be a boolean")
        if shadow and not (shadow_target or canary):
            raise PlanPolicyError("shadow=True needs shadow_target or canary")
        existing = self.routes.get(route)
        if existing is not None and existing.latch:
            raise LatchedError(f"{route!r} is latched; a human must reset_latch() first")
        self._check_weight(canary_weight_pct, approved_by)
        state = RouteState(stable=stable, canary=canary,
                           canary_weight_pct=float(canary_weight_pct), shadow=shadow,
                           shadow_target=shadow_target)
        self.routes[route] = state
        self._log("set_route", route, by=approved_by)
        return state

    def set_canary_weight(self, route: str, weight_pct: float, *,
                          approved_by: Optional[str] = None) -> float:
        state = self._route(route)
        if state.latch:
            raise LatchedError(f"{route!r} is latched; a human must reset_latch() first")
        self._check_weight(weight_pct, approved_by)
        state.canary_weight_pct = float(weight_pct)
        self._log("set_canary_weight", route, by=approved_by, weight_pct=float(weight_pct))
        return state.canary_weight_pct

    def rollback(self, route: str, *, latched_by: str, reason: str) -> None:
        if not _nonempty_str(latched_by) or not _nonempty_str(reason):
            raise PlanPolicyError("rollback needs latched_by and reason")
        state = self._route(route)
        state.canary_weight_pct = 0.0
        if not state.latch:
            state.latch = {"latched_by": latched_by, "reason": reason,
                           "latched_at": float(self.clock())}
        self._log("rollback", route, by=latched_by, reason=reason)

    def reset_latch(self, route: str, *, reset_by: str) -> None:
        """Human reset. Weight stays 0 until a human sets it again."""
        if not _nonempty_str(reset_by) or reset_by.strip().lower() in AUTOMATED_ACTORS:
            raise PlanPolicyError("only a named human may reset a rollback latch")
        state = self._route(route)
        state.latch = None
        state.canary_weight_pct = 0.0
        self._log("reset_latch", route, by=reset_by)

    def is_latched(self, route: str) -> bool:
        return bool(self._route(route).latch)

    def rotate_plan_id(self) -> str:
        """New plan_id and a fresh sticky salt (re-buckets every caller)."""
        self.plan_id = "plan-" + secrets.token_hex(8)
        self.salt = secrets.token_hex(16)
        self.version = 0
        self._log("rotate_plan_id", None)
        return self.plan_id

    # Compatibility with promotion.apply_decision's actuator interface.
    def plans(self) -> Dict[str, RouteState]:
        return dict(self.routes)

    # ---- publication -----------------------------------------------------

    def build(self, now: Optional[float] = None) -> Dict[str, Any]:
        """Bump the version and return the hashed (and, with a key, MAC'd) plan document."""
        if self.mac_key is None:
            over = sorted(r for r, st in self.routes.items()
                          if not st.latch and st.canary_weight_pct > MAX_UNAUTHENTICATED_WEIGHT_PCT)
            if over:
                raise PlanPolicyError(
                    f"routes {over} exceed {MAX_UNAUTHENTICATED_WEIGHT_PCT:g}% but the publisher has no "
                    "mac_key; the data plane refuses unauthenticated plans above that ceiling")
        self.version += 1
        doc: Dict[str, Any] = {
            "schema": PLAN_SCHEMA,
            "plan_id": self.plan_id,
            "version": self.version,
            "issued_at": float(self.clock() if now is None else now),
            "ttl_s": float(self.ttl_s),
            "salt": self.salt,
            "routes": {r: s.as_plan() for r, s in sorted(self.routes.items())},
        }
        if self.mac_key is not None:
            doc["mac"] = plan_mac(doc, bytes(self.mac_key))
        doc["sha256"] = plan_sha256(doc)
        return doc

    def publish(self, path: str, now: Optional[float] = None) -> Dict[str, Any]:
        """Atomically write the plan where the data plane reads it."""
        doc = self.build(now)
        directory = os.path.dirname(os.path.abspath(path)) or "."
        fd, tmp = tempfile.mkstemp(prefix=".plan-", dir=directory)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(canonical_bytes(doc))
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return doc

    # ---- helpers -----------------------------------------------------------

    def _route(self, route: str) -> RouteState:
        try:
            return self.routes[route]
        except KeyError:
            raise PlanPolicyError(f"unknown route {route!r}") from None

    def _check_weight(self, weight: Any, approved_by: Optional[str]) -> None:
        if (isinstance(weight, bool) or not isinstance(weight, (int, float))
                or not math.isfinite(weight) or not 0.0 <= float(weight) <= 100.0):
            raise PlanPolicyError("canary_weight_pct must be a finite number in 0..100")
        if float(weight) > self.max_auto_stage_pct and not _nonempty_str(approved_by):
            raise NeedsNamedApproval(
                f"weight {float(weight):g}% exceeds max_auto_stage_pct "
                f"{self.max_auto_stage_pct:g}%; needs a named approval")

    def _log(self, action: str, route: Optional[str], **extra: Any) -> None:
        self.audit.append({"action": action, "route": route, "plan_id": self.plan_id,
                           "at": float(self.clock()), **extra})
