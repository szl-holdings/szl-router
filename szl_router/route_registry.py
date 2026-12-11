"""Route registry: receipt-gated route admission for SZL Router.

OURO work-map item 5 (nonce SZL-KIMI-OURO-AUDIT-20261210-A47C2E, Nemotron
witness GO 8C41DV guardrails): szl-gpu-bridge signed artifact handoff feeds a
router-side route registry, and the router REFUSES routes that lack a valid
handoff receipt. The receipt schema is in-toto/SLSA-shaped (subject digests +
predicate) and carries an explicit revocation mechanism.

Doctrine (non-negotiable, mirrors the estate fabric):
  * FAIL CLOSED. Malformed receipt, bad signature, expired receipt, revoked
    receipt, unknown route, or a missing verification key => the route is NOT
    admitted. Unlike inference receipts (UNSIGNED-honest is allowed), a route
    is an operational permission grant: an unverifiable grant is refused,
    never degraded to "probably fine".
  * Keys come ONLY from the caller/environment, never the repo; this module
    never reads, logs, or prints secret material.
  * Hash-chained receipts (khipu pattern): every receipt binds
    prev_body_sha256 so a handoff chain is replay-checkable via verify_chain.
  * Honest states only: ADMITTED / NO_VERIFICATION_KEY / SCHEMA_INVALID /
    SIGNATURE_INVALID / EXPIRED / REVOKED / UNKNOWN_ROUTE /
    ROUTE_ALREADY_REGISTERED / NOT_REGISTERED.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

KIND = "szl.route-handoff/v1"

ADMITTED = "ADMITTED"
NO_VERIFICATION_KEY = "NO_VERIFICATION_KEY"
SCHEMA_INVALID = "SCHEMA_INVALID"
SIGNATURE_INVALID = "SIGNATURE_INVALID"
EXPIRED = "EXPIRED"
REVOKED = "REVOKED"
UNKNOWN_ROUTE = "UNKNOWN_ROUTE"
ROUTE_ALREADY_REGISTERED = "ROUTE_ALREADY_REGISTERED"
NOT_REGISTERED = "NOT_REGISTERED"

_HEX64 = set("0123456789abcdef")


def _is_hex64(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in _HEX64 for ch in value)
    )


def canonical(obj: Any) -> str:
    """Stable finite-JSON encoding, never Python repr strings."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _body_sha256(claim: Dict[str, Any], sig: str) -> str:
    return hashlib.sha256(
        canonical({"claim": claim, "sig": sig}).encode("utf-8")
    ).hexdigest()


def mint_handoff(
    *,
    model_id: str,
    artifact_sha256: str,
    route_id: str,
    endpoint: str,
    expires_at: int,
    secret: str,
    prev_body_sha256: Optional[str] = None,
    predicate: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Mint a signed szl.route-handoff/v1 receipt (gpu-bridge side).

    predicate is an optional in-toto-style predicate block (e.g. SLSA build
    metadata); it is bound into the signed claim when present.
    """
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("model_id must be a nonempty string")
    if not isinstance(route_id, str) or not route_id.strip():
        raise ValueError("route_id must be a nonempty string")
    if not isinstance(endpoint, str) or not endpoint.startswith(("http://", "https://")):
        raise ValueError("endpoint must be an http(s) URL string")
    if not isinstance(expires_at, int) or isinstance(expires_at, bool):
        raise ValueError("expires_at must be a unix-seconds integer")
    if not _is_hex64(artifact_sha256):
        raise ValueError("artifact_sha256 must be a 64-hex sha256")
    if not isinstance(secret, str) or not secret:
        raise ValueError("secret must be a nonempty string")
    claim: Dict[str, Any] = {
        "kind": KIND,
        "subject": {"model_id": model_id, "artifact_sha256": artifact_sha256},
        "route": {"route_id": route_id, "endpoint": endpoint},
        "expires_at": expires_at,
    }
    if predicate is not None:
        if not isinstance(predicate, dict):
            raise ValueError("predicate must be a JSON object")
        claim["predicate"] = predicate
    if prev_body_sha256 is not None:
        if not _is_hex64(prev_body_sha256):
            raise ValueError("prev_body_sha256 must be 64-hex or None")
        claim["prev_body_sha256"] = prev_body_sha256
    sig = hmac.new(
        secret.encode("utf-8"), canonical(claim).encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return {
        "kind": KIND,
        "claim": claim,
        "sig": sig,
        "body_sha256": _body_sha256(claim, sig),
    }


def _schema_error(receipt: Any) -> Optional[str]:
    if not isinstance(receipt, dict):
        return "receipt must be a JSON object"
    if receipt.get("kind") != KIND:
        return "receipt kind must be " + KIND
    claim = receipt.get("claim")
    if not isinstance(claim, dict):
        return "claim must be a JSON object"
    subject = claim.get("subject")
    if not isinstance(subject, dict):
        return "claim.subject must be a JSON object"
    if not isinstance(subject.get("model_id"), str) or not subject["model_id"].strip():
        return "claim.subject.model_id must be a nonempty string"
    if not _is_hex64(subject.get("artifact_sha256")):
        return "claim.subject.artifact_sha256 must be 64-hex"
    route = claim.get("route")
    if not isinstance(route, dict):
        return "claim.route must be a JSON object"
    if not isinstance(route.get("route_id"), str) or not route["route_id"].strip():
        return "claim.route.route_id must be a nonempty string"
    if not isinstance(route.get("endpoint"), str) or not route["endpoint"].startswith(("http://", "https://")):
        return "claim.route.endpoint must be an http(s) URL"
    if not isinstance(claim.get("expires_at"), int) or isinstance(claim.get("expires_at"), bool):
        return "claim.expires_at must be a unix-seconds integer"
    if not _is_hex64(receipt.get("sig")):
        return "sig must be 64-hex"
    if not _is_hex64(receipt.get("body_sha256")):
        return "body_sha256 must be 64-hex"
    prev = claim.get("prev_body_sha256")
    if prev is not None and not _is_hex64(prev):
        return "claim.prev_body_sha256 must be 64-hex or absent"
    return None


def verify_receipt(receipt: Dict[str, Any], secret: Optional[str]) -> Tuple[bool, Optional[str]]:
    """Fail-closed receipt verification: schema, then signature, then digest."""
    err = _schema_error(receipt)
    if err is not None:
        return False, err
    if not isinstance(secret, str) or not secret:
        return False, "no verification key configured"
    claim = receipt["claim"]
    expect = hmac.new(
        secret.encode("utf-8"), canonical(claim).encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expect, receipt["sig"]):
        return False, "signature mismatch"
    if _body_sha256(claim, receipt["sig"]) != receipt["body_sha256"]:
        return False, "body digest mismatch"
    return True, None


def verify_chain(receipts: List[Dict[str, Any]], secret: Optional[str]) -> Tuple[bool, Optional[str]]:
    """Verify an ordered handoff chain (each receipt binds the previous body)."""
    prev: Optional[str] = None
    for i, receipt in enumerate(receipts):
        ok, err = verify_receipt(receipt, secret)
        if not ok:
            return False, "receipt[" + str(i) + "]: " + str(err)
        claim_prev = receipt["claim"].get("prev_body_sha256")
        if i > 0 and claim_prev != prev:
            return False, "receipt[" + str(i) + "]: chain link mismatch"
        prev = receipt["body_sha256"]
    return True, None


@dataclass(frozen=True)
class Admission:
    """One admission decision. admitted is True only for ADMITTED."""

    admitted: bool
    state: str
    reason: str
    route_id: str = ""
    model_id: str = ""


class RouteRegistry:
    """Registry of receipt-gated routes with an append-only revocation ledger."""

    def __init__(
        self,
        verification_secret: Optional[str] = None,
        *,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._secret = verification_secret
        self._now_fn = now_fn
        self._routes: Dict[str, Dict[str, Any]] = {}
        self._revocations: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def register(self, receipt: Dict[str, Any], *, rotate: bool = False) -> Admission:
        """Register (or rotate) a route. Fail-closed on any defect."""
        ok, err = verify_receipt(receipt, self._secret)
        if not ok:
            state = self._state_from_error(err)
            return Admission(False, state, str(err))
        claim = receipt["claim"]
        route_id = claim["route"]["route_id"]
        model_id = claim["subject"]["model_id"]
        if self._now_fn() >= claim["expires_at"]:
            return Admission(False, EXPIRED, "handoff receipt already expired", route_id, model_id)
        with self._lock:
            if route_id in self._routes and not rotate:
                return Admission(False, ROUTE_ALREADY_REGISTERED, "route_id already registered (pass rotate=True to replace)", route_id, model_id)
            if self._is_revoked_locked(receipt["body_sha256"], model_id, claim["subject"]["artifact_sha256"]):
                return Admission(False, REVOKED, "handoff receipt is revoked", route_id, model_id)
            self._routes[route_id] = receipt
        return Admission(True, ADMITTED, "route registered", route_id, model_id)

    def admit(self, route_id: str, receipt: Dict[str, Any]) -> Admission:
        """Admission decision for serving a route. The router refuses routes
        without a valid, unexpired, unrevoked handoff receipt."""
        if not isinstance(route_id, str) or not route_id.strip():
            return Admission(False, SCHEMA_INVALID, "route_id must be a nonempty string")
        ok, err = verify_receipt(receipt, self._secret)
        if not ok:
            return Admission(False, self._state_from_error(err), str(err), route_id)
        claim = receipt["claim"]
        model_id = claim["subject"]["model_id"]
        if claim["route"]["route_id"] != route_id:
            return Admission(False, UNKNOWN_ROUTE, "receipt route_id does not match the requested route", route_id, model_id)
        with self._lock:
            if self._is_revoked_locked(receipt["body_sha256"], model_id, claim["subject"]["artifact_sha256"]):
                return Admission(False, REVOKED, "handoff receipt is revoked", route_id, model_id)
            registered = self._routes.get(route_id)
            if registered is None:
                return Admission(False, NOT_REGISTERED, "route is not registered", route_id, model_id)
            if registered["body_sha256"] != receipt["body_sha256"]:
                return Admission(False, SIGNATURE_INVALID, "receipt differs from the registered handoff (rotate required)", route_id, model_id)
        if self._now_fn() >= claim["expires_at"]:
            return Admission(False, EXPIRED, "handoff receipt expired", route_id, model_id)
        return Admission(True, ADMITTED, "route admitted", route_id, model_id)

    def revoke(
        self,
        *,
        body_sha256: Optional[str] = None,
        model_id: Optional[str] = None,
        artifact_sha256: Optional[str] = None,
        reason: str = "",
    ) -> bool:
        """Append a revocation. Any later admission touching the target fails."""
        if body_sha256 is None and (model_id is None or artifact_sha256 is None):
            raise ValueError("revoke needs body_sha256, or both model_id and artifact_sha256")
        entry = {
            "body_sha256": body_sha256,
            "model_id": model_id,
            "artifact_sha256": artifact_sha256,
            "reason": reason if isinstance(reason, str) else "",
        }
        with self._lock:
            entry["revocation_sha256"] = hashlib.sha256(canonical({
                "index": len(self._revocations),
                "entry": entry,
                "prev": self._revocations[-1]["revocation_sha256"] if self._revocations else None,
            }).encode("utf-8")).hexdigest()
            self._revocations.append(entry)
            for rid in [rid for rid, r in self._routes.items() if r["body_sha256"] == body_sha256]:
                del self._routes[rid]
        return True

    @staticmethod
    def _state_from_error(err: Optional[str]) -> str:
        text = str(err)
        if "key" in text:
            return NO_VERIFICATION_KEY
        if "signature" in text or "digest" in text:
            return SIGNATURE_INVALID
        return SCHEMA_INVALID

    def _is_revoked_locked(self, body_sha256: str, model_id: str, artifact_sha256: str) -> bool:
        for entry in self._revocations:
            if entry["body_sha256"] == body_sha256:
                return True
            if entry["model_id"] == model_id and entry["artifact_sha256"] == artifact_sha256:
                return True
        return False

    def revocations(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in self._revocations]

    def registered_routes(self) -> List[str]:
        with self._lock:
            return sorted(self._routes)
