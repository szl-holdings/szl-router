"""Data-plane executor for the router_control rollout plan (ADR-0018 #3).

``szl_router`` only *executes* a plan that ``router_control`` publishes. It
never reads a free-form rollout config from the environment,
never invents weights and never promotes itself. Stdlib only.

Plan contract (schema ``szl.router.rollout-plan/v1``)
-----------------------------------------------------
``plan_id`` (owns the sticky salt), ``version`` (monotone per plan_id),
``issued_at``, ``ttl_s``, ``salt``, ``routes`` and ``sha256`` = sha256 of the
canonical JSON of every other field (sorted keys, compact, no NaN).

Authenticity and the data-plane ceiling
---------------------------------------
``sha256`` is integrity only. With a MAC key (``SZL_ROLLOUT_PLAN_MAC_KEY``,
shared with router_control) the plan must carry ``mac`` = HMAC-SHA256 of the
canonical JSON of every field except ``sha256`` and ``mac``; no valid ``mac`` ->
``bad_mac`` -> stable. Without a key the plan cannot be authenticated, so any
route above ``MAX_UNAUTHENTICATED_WEIGHT_PCT`` (1%) is refused
(``weight_above_ceiling``): whoever can write the plan file cannot forge a 100% canary.
A plan of a *different* plan_id must not be older (``issued_at``) than the newest
accepted one. Replay state is in memory only and resets on restart; within a
plan's TTL (max 24 h) an older authentic plan can still be replayed after a restart.

Fail to stable, never last-known-canary
---------------------------------------
* No plan location configured: every request passes through unchanged.
* Plan missing, unreadable JSON, bad hash, bad schema, a replayed older
  version, a changed salt under the same plan_id, or an ``issued_at`` in the
  future: 100% to the requested (stable) model.
* Plan past ``issued_at + ttl_s`` (including a controller that stopped
  republishing): 100% to that route's verified ``stable`` target.
* Latched route (rollback): 100% stable until a human reset in router_control.
* ``SZL_ROLLOUT_KILL=1``: 100% stable.

Sticky routing: bucket = sha256(salt | route | caller_key) mod 10_000. The
salt comes from the plan and rotates only with a new ``plan_id``. Raising the
weight only moves keys stable -> canary (monotone buckets).

Shadow is OFF unless the plan sets ``shadow: true``. The mirror is
fire-and-forget: its body is discarded, its errors are swallowed, and it can
never change, delay or fail the caller's answer.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

BUCKETS = 10_000
MAX_SHADOW_INFLIGHT = 8
PLAN_SCHEMA = "szl.router.rollout-plan/v1"
# Location of the plan artefact that router_control publishes. This names a
# file router_control writes; the data plane only verifies and executes it.
ENV_PLAN_PATH = "SZL_ROUTER_CONTROL_PLAN_PATH"
ENV_KILL = "SZL_ROLLOUT_KILL"
# Shared secret (not config) that authenticates plans; never logged or echoed.
ENV_MAC_KEY = "SZL_ROLLOUT_PLAN_MAC_KEY"
MAX_UNAUTHENTICATED_WEIGHT_PCT = 1.0
MIN_MAC_KEY_LEN = 16
MAX_SHADOW_RECORDS = 1000
MAX_TTL_S = 86_400.0
MAX_CLOCK_SKEW_S = 60.0
MIN_SALT_LEN = 16
_ROUTE_KEYS = {"stable", "canary", "canary_weight_pct", "shadow", "shadow_target", "latch"}
_PLAN_KEYS = {"schema", "plan_id", "version", "issued_at", "ttl_s", "salt", "routes", "sha256"}
_PLAN_KEYS_MAC = _PLAN_KEYS | {"mac"}


class RolloutPlanError(ValueError):
    """A plan that must not be executed. ``code`` is a short reason tag."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def canonical_bytes(body: Mapping[str, Any]) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def plan_sha256(doc: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes({k: v for k, v in doc.items() if k != "sha256"})).hexdigest()


def plan_mac(doc: Mapping[str, Any], key: bytes) -> str:
    body = {k: v for k, v in doc.items() if k not in ("sha256", "mac")}
    return hmac.new(key, canonical_bytes(body), hashlib.sha256).hexdigest()


def _finite_number(v: Any) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)


def _nonempty_str(v: Any) -> bool:
    return isinstance(v, str) and bool(v)


@dataclass(frozen=True)
class RoutePlan:
    route: str
    stable: str
    canary: Optional[str] = None
    canary_weight_pct: float = 0.0
    shadow: bool = False
    shadow_target: Optional[str] = None
    latched: bool = False

    @property
    def mirror_target(self) -> Optional[str]:
        return (self.shadow_target or self.canary) if self.shadow else None


def _route_from_mapping(route: str, raw: Any) -> RoutePlan:
    if not _nonempty_str(route):
        raise RolloutPlanError("bad_route", "route name must be a non-empty string")
    if not isinstance(raw, Mapping):
        raise RolloutPlanError("bad_route", f"{route!r} must be an object")
    extra = set(raw) - _ROUTE_KEYS
    if extra:
        raise RolloutPlanError("bad_route", f"unknown keys for {route!r}: {sorted(extra)}")
    stable, canary = raw.get("stable"), raw.get("canary")
    weight = raw.get("canary_weight_pct", 0.0)
    shadow, shadow_target = raw.get("shadow", False), raw.get("shadow_target")
    latch = raw.get("latch")
    if not _nonempty_str(stable):
        raise RolloutPlanError("bad_route", f"{route!r}: stable must be a non-empty string")
    if canary is not None and not _nonempty_str(canary):
        raise RolloutPlanError("bad_route", f"{route!r}: canary must be a string or null")
    if not _finite_number(weight) or not 0.0 <= float(weight) <= 100.0:
        raise RolloutPlanError("bad_route", f"{route!r}: canary_weight_pct must be 0..100")
    if not isinstance(shadow, bool):
        raise RolloutPlanError("bad_route", f"{route!r}: shadow must be a boolean")
    if shadow_target is not None and not _nonempty_str(shadow_target):
        raise RolloutPlanError("bad_route", f"{route!r}: shadow_target must be a string or null")
    if shadow and not (shadow_target or canary):
        raise RolloutPlanError("bad_route", f"{route!r}: shadow=true needs a target")
    if latch is not None:
        if not (isinstance(latch, Mapping) and _nonempty_str(latch.get("latched_by"))
                and _nonempty_str(latch.get("reason"))):
            raise RolloutPlanError("bad_route", f"{route!r}: latch needs latched_by and reason")
    return RoutePlan(route=route, stable=stable, canary=canary,
                     canary_weight_pct=float(weight), shadow=shadow,
                     shadow_target=shadow_target, latched=latch is not None)


@dataclass(frozen=True)
class VerifiedPlan:
    plan_id: str
    version: int
    issued_at: float
    ttl_s: float
    salt: str
    sha256: str
    routes: Dict[str, RoutePlan]

    @property
    def expires_at(self) -> float:
        return self.issued_at + self.ttl_s

    def expired(self, now: float) -> bool:
        return now >= self.expires_at


def verify_plan(doc: Any, *, now: Optional[float] = None,
                mac_key: Optional[bytes] = None) -> VerifiedPlan:
    """Verify schema and content hash. Raises ``RolloutPlanError`` on any defect.

    Expiry is *not* an error here: an expired but authentic plan still names
    the stable targets the data plane falls back to.
    """
    if not isinstance(doc, Mapping):
        raise RolloutPlanError("bad_schema", "plan must be a JSON object")
    if set(doc) not in (_PLAN_KEYS, _PLAN_KEYS_MAC):
        raise RolloutPlanError("bad_schema", f"plan keys must be exactly {sorted(_PLAN_KEYS)} (+ optional mac)")
    if doc["schema"] != PLAN_SCHEMA:
        raise RolloutPlanError("bad_schema", "unknown schema")
    sha = doc["sha256"]
    if not (isinstance(sha, str) and len(sha) == 64):
        raise RolloutPlanError("bad_hash", "sha256 missing or malformed")
    try:
        actual = plan_sha256(doc)
    except (TypeError, ValueError) as exc:
        raise RolloutPlanError("bad_hash", f"not canonicalisable: {exc}") from None
    if actual != sha:
        raise RolloutPlanError("bad_hash", "sha256 does not match plan content")
    if mac_key is not None:
        mac = doc.get("mac")
        if not (isinstance(mac, str) and hmac.compare_digest(mac, plan_mac(doc, mac_key))):
            raise RolloutPlanError("bad_mac", "mac missing or does not authenticate this plan")
    plan_id, version = doc["plan_id"], doc["version"]
    issued_at, ttl_s, salt = doc["issued_at"], doc["ttl_s"], doc["salt"]
    if not _nonempty_str(plan_id):
        raise RolloutPlanError("bad_schema", "plan_id must be a non-empty string")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise RolloutPlanError("bad_schema", "version must be an integer >= 1")
    if not _finite_number(issued_at) or not _finite_number(ttl_s):
        raise RolloutPlanError("bad_schema", "issued_at and ttl_s must be finite numbers")
    if not 0.0 < float(ttl_s) <= MAX_TTL_S:
        raise RolloutPlanError("bad_schema", f"ttl_s must be within (0, {MAX_TTL_S:g}]")
    if not (isinstance(salt, str) and len(salt) >= MIN_SALT_LEN):
        raise RolloutPlanError("bad_schema", f"salt must be a string of >= {MIN_SALT_LEN} chars")
    if now is not None and float(issued_at) > now + MAX_CLOCK_SKEW_S:
        raise RolloutPlanError("issued_in_future", "issued_at is ahead of this clock")
    routes = doc["routes"]
    if not isinstance(routes, Mapping):
        raise RolloutPlanError("bad_schema", "routes must be an object")
    parsed = {r: _route_from_mapping(r, raw) for r, raw in routes.items()}
    if mac_key is None:
        for r, rp in parsed.items():
            if not rp.latched and rp.canary_weight_pct > MAX_UNAUTHENTICATED_WEIGHT_PCT:
                raise RolloutPlanError(
                    "weight_above_ceiling",
                    f"{r!r}: {rp.canary_weight_pct:g}% > {MAX_UNAUTHENTICATED_WEIGHT_PCT:g}% "
                    "and the plan cannot be authenticated (no MAC key)")
    return VerifiedPlan(plan_id=plan_id, version=version, issued_at=float(issued_at),
                        ttl_s=float(ttl_s), salt=salt, sha256=sha, routes=parsed)


PlanSource = Callable[[], Optional[bytes]]
# Used when SZL_ROLLOUT_PLAN_MAC_KEY is set but too short: authentication stays ON with a random
# key nobody holds, so every plan is rejected (fail to stable) instead of silently dropping the MAC.
_UNUSABLE_KEY = os.urandom(32)


def file_plan_source(path: str) -> PlanSource:
    """Read router_control's published plan file. Missing file -> ``None``."""

    def read() -> Optional[bytes]:
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except FileNotFoundError:
            return None

    return read


class PlanConsumer:
    """Holds the last verified plan; decides whether it may be executed now."""

    def __init__(self, source: PlanSource, *, clock: Callable[[], float] = time.time,
                 refresh_interval_s: float = 1.0, mac_key: Optional[bytes] = None) -> None:
        if mac_key is not None and (not isinstance(mac_key, (bytes, bytearray))
                                    or len(mac_key) < MIN_MAC_KEY_LEN):
            raise ValueError(f"mac_key must be bytes of >= {MIN_MAC_KEY_LEN} bytes")
        self._mac_key = bytes(mac_key) if mac_key is not None else None
        self._latest: Optional[Tuple[float, str]] = None  # (issued_at, plan_id) of newest accepted
        self._source = source
        self._clock = clock
        self._refresh_interval_s = refresh_interval_s
        self._lock = threading.Lock()
        self._plan: Optional[VerifiedPlan] = None
        self._status = "plan_missing"
        self._last_refresh: Optional[float] = None
        # plan_id -> (highest version, salt) seen; rejects replays and salt swaps.
        self._seen: Dict[str, Tuple[int, str, str]] = {}

    def refresh(self, now: Optional[float] = None) -> str:
        now = self._clock() if now is None else now
        with self._lock:
            self._last_refresh = now
            try:
                raw = self._source()
            except OSError:
                # Controller/source unreachable: keep the last verified plan;
                # its ttl decides when we drop to stable.
                self._status = "source_unreachable" if self._plan else "plan_missing"
                return self._status
            if raw is None:
                self._plan, self._status = None, "plan_missing"
                return self._status
            try:
                doc = json.loads(raw, parse_constant=_reject_constant)
                plan = verify_plan(doc, now=now, mac_key=self._mac_key)
                self._check_lineage(plan)
            except RolloutPlanError as exc:
                self._plan, self._status = None, f"plan_invalid:{exc.code}"
                return self._status
            except ValueError:
                self._plan, self._status = None, "plan_invalid:bad_json"
                return self._status
            if self._latest is None or plan.issued_at >= self._latest[0]:
                self._latest = (plan.issued_at, plan.plan_id)
            seen = self._seen.get(plan.plan_id)
            if seen is None or plan.version > seen[0]:
                self._seen[plan.plan_id] = (plan.version, plan.salt, plan.sha256)
            self._plan, self._status = plan, "ok"
            return self._status

    def _check_lineage(self, plan: VerifiedPlan) -> None:
        if (self._latest is not None and plan.plan_id != self._latest[1]
                and plan.issued_at < self._latest[0]):
            raise RolloutPlanError("plan_id_older", "a different plan_id must not predate the newest accepted plan")
        seen = self._seen.get(plan.plan_id)
        if seen is None:
            return
        version, salt, sha = seen
        if plan.salt != salt:
            raise RolloutPlanError("salt_changed", "salt rotates only with a new plan_id")
        if plan.version < version:
            raise RolloutPlanError("version_replay", "older version of a seen plan_id")
        if plan.version == version and plan.sha256 != sha:
            raise RolloutPlanError("version_conflict", "same version, different content")

    def current(self, now: Optional[float] = None) -> Tuple[Optional[VerifiedPlan], str]:
        now = self._clock() if now is None else now
        with self._lock:
            due = (self._last_refresh is None
                   or now - self._last_refresh >= self._refresh_interval_s
                   or now < self._last_refresh)
        if due:
            self.refresh(now)
        with self._lock:
            plan, status = self._plan, self._status
        if plan is not None and plan.expired(now):
            return plan, "plan_expired"
        return plan, status


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant {name}")


@dataclass(frozen=True)
class Selection:
    route: str
    arm: str  # "stable" | "canary"
    target: str
    bucket: int
    canary_weight_pct: float
    shadow_target: Optional[str]
    reason: str
    plan_id: Optional[str] = None
    plan_version: Optional[int] = None
    stable_target: Optional[str] = None  # the route's verified stable target, when a plan names one

    def as_receipt_block(self) -> Dict[str, Any]:
        return {
            "route": self.route,
            "arm": self.arm,
            "target": self.target,
            "bucket": self.bucket,
            "canary_weight_pct": self.canary_weight_pct,
            "shadow": self.shadow_target is not None,
            "reason": self.reason,
            "plan_id": self.plan_id,
            "plan_version": self.plan_version,
        }


def bucket_of(route: str, caller_key: str, salt: str) -> int:
    digest = hashlib.sha256(f"{salt}|{route}|{caller_key}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % BUCKETS


def caller_key_for(tenant_id: Optional[str] = None, request_id: Optional[str] = None) -> str:
    """The caller key that is salted and hashed into a bucket.

    Tenant id (``x-szl-tenant``) gives per-tenant stickiness; without it the
    request id is used. The operator bearer token is shared, so it is *not* a
    caller key (it would put every caller in one bucket).
    """
    if tenant_id:
        return f"t:{tenant_id}"
    if request_id:
        return f"r:{request_id}"
    return "anon"


class Rollout:
    """Executes the current verified plan. Holds no weights of its own."""

    def __init__(self, consumer: Optional[PlanConsumer] = None) -> None:
        self._consumer = consumer

    @classmethod
    def from_env(cls) -> "Rollout":
        path = os.environ.get(ENV_PLAN_PATH, "").strip()
        if not path:
            return cls(None)
        raw_key = os.environ.get(ENV_MAC_KEY, "")
        key: Optional[bytes] = raw_key.encode("utf-8") if raw_key else None
        if key is not None and len(key) < MIN_MAC_KEY_LEN:
            key = _UNUSABLE_KEY  # set but too short: stay authenticated, reject every plan
        return cls(PlanConsumer(file_plan_source(path), mac_key=key))

    @property
    def enabled(self) -> bool:
        return self._consumer is not None

    def select(self, route: str, *, caller_key: str = "anon",
               now: Optional[float] = None) -> Selection:
        if self._consumer is None:
            return Selection(route, "stable", route, -1, 0.0, None, "no_plan")
        plan, status = self._consumer.current(now)
        pid = plan.plan_id if plan else None
        ver = plan.version if plan else None
        if plan is None:
            # Missing / invalid plan: nothing trustworthy -> requested (stable) model.
            return Selection(route, "stable", route, -1, 0.0, None, status)
        rp = plan.routes.get(route)
        if rp is None:
            return Selection(route, "stable", route, -1, 0.0, None, "route_not_in_plan", pid, ver, stable_target=route)
        if status != "ok" and status != "source_unreachable":
            # Expired: verified stable target, never the cached canary weight.
            return Selection(route, "stable", rp.stable, -1, 0.0, None, status, pid, ver, stable_target=rp.stable)
        if os.environ.get(ENV_KILL, "").strip() == "1":
            return Selection(route, "stable", rp.stable, -1, 0.0, None, "kill_switch", pid, ver, stable_target=rp.stable)
        if rp.latched:
            return Selection(route, "stable", rp.stable, -1, 0.0, None, "latched", pid, ver, stable_target=rp.stable)
        b = bucket_of(route, caller_key, plan.salt)
        threshold = int(round(rp.canary_weight_pct * BUCKETS / 100.0))
        if rp.canary and b < threshold:
            mirror = rp.mirror_target if rp.mirror_target != rp.canary else None
            return Selection(route, "canary", rp.canary, b, rp.canary_weight_pct, mirror,
                             "weighted", pid, ver, stable_target=rp.stable)
        return Selection(route, "stable", rp.stable, b, rp.canary_weight_pct, rp.mirror_target,
                         "weighted" if rp.canary else "stable_only", pid, ver,
                         stable_target=rp.stable)


@dataclass
class ShadowStats:
    started: int = 0
    ok: int = 0
    errors: int = 0
    dropped: int = 0
    # Bounded: counters above keep the totals; only the newest MAX_SHADOW_RECORDS are retained.
    records: deque = field(default_factory=lambda: deque(maxlen=MAX_SHADOW_RECORDS))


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
            self._threads = [x for x in self._threads if x.is_alive()]  # finished threads are not retained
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
        deadline = time.monotonic() + timeout  # one overall budget, not `timeout` per thread
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))
