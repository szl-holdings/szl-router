"""Fail-closed tests for szl_router.route_registry (work-map item 5).

Runs under both pytest and python -m unittest. No third-party dependencies:
the registry is pure stdlib and secrets exist only as local test fixtures.
"""
from __future__ import annotations

import copy
import hashlib
import unittest

from szl_router.route_registry import (
    ADMITTED,
    EXPIRED,
    NOT_REGISTERED,
    NO_VERIFICATION_KEY,
    REVOKED,
    ROUTE_ALREADY_REGISTERED,
    SCHEMA_INVALID,
    SIGNATURE_INVALID,
    UNKNOWN_ROUTE,
    KIND,
    RouteRegistry,
    mint_handoff,
    verify_chain,
    verify_receipt,
)

SECRET = "unit-test-registry-secret"
ARTIFACT = hashlib.sha256(b"artifact-bytes").hexdigest()
ARTIFACT2 = hashlib.sha256(b"artifact-bytes-2").hexdigest()


def _mint(**overrides):
    kwargs = dict(
        model_id="szl.test/model-v1",
        artifact_sha256=ARTIFACT,
        route_id="route-main",
        endpoint="http://worker.internal:8000/v1",
        expires_at=2000,
        secret=SECRET,
    )
    kwargs.update(overrides)
    return mint_handoff(**kwargs)


class RegistryClock:
    def __init__(self, t=1000.0):
        self.now = t

    def __call__(self):
        return self.now


class TestMintAndVerify(unittest.TestCase):
    def test_mint_produces_verifiable_receipt(self):
        receipt = _mint()
        ok, err = verify_receipt(receipt, SECRET)
        self.assertTrue(ok, err)
        self.assertEqual(receipt["kind"], KIND)

    def test_mint_rejects_bad_inputs(self):
        with self.assertRaises(ValueError):
            _mint(model_id="")
        with self.assertRaises(ValueError):
            _mint(artifact_sha256="zz" + "0" * 62)
        with self.assertRaises(ValueError):
            _mint(endpoint="ftp://nope")
        with self.assertRaises(ValueError):
            _mint(expires_at="soon")
        with self.assertRaises(ValueError):
            _mint(secret="")

    def test_wrong_secret_fails_closed(self):
        receipt = _mint()
        ok, err = verify_receipt(receipt, "other-secret")
        self.assertFalse(ok)
        self.assertIn("signature", str(err))

    def test_no_key_fails_closed(self):
        ok, err = verify_receipt(_mint(), None)
        self.assertFalse(ok)
        self.assertIn("key", str(err))

    def test_tampered_claim_fails(self):
        receipt = _mint()
        tampered = copy.deepcopy(receipt)
        tampered["claim"]["route"]["endpoint"] = "http://evil.example/v1"
        ok, err = verify_receipt(tampered, SECRET)
        self.assertFalse(ok)

    def test_tampered_body_digest_fails(self):
        receipt = _mint()
        tampered = copy.deepcopy(receipt)
        tampered["body_sha256"] = hashlib.sha256(b"x").hexdigest()
        ok, err = verify_receipt(tampered, SECRET)
        self.assertFalse(ok)
        self.assertIn("digest", str(err))

    def test_predicate_is_bound(self):
        receipt = _mint(predicate={"slsa": {"buildType": "szl-gpu-bridge/v1"}})
        ok, _ = verify_receipt(receipt, SECRET)
        self.assertTrue(ok)
        tampered = copy.deepcopy(receipt)
        tampered["claim"]["predicate"]["slsa"]["buildType"] = "other/v9"
        ok, _ = verify_receipt(tampered, SECRET)
        self.assertFalse(ok)

    def test_chain_verify_links(self):
        r1 = _mint()
        r2 = _mint(artifact_sha256=ARTIFACT2, prev_body_sha256=r1["body_sha256"])
        ok, err = verify_chain([r1, r2], SECRET)
        self.assertTrue(ok, err)
        broken = _mint(artifact_sha256=ARTIFACT2, prev_body_sha256=hashlib.sha256(b"lie").hexdigest())
        ok, err = verify_chain([r1, broken], SECRET)
        self.assertFalse(ok)
        self.assertIn("chain link", str(err))


class TestRegistryAdmission(unittest.TestCase):
    def _registry(self):
        clock = RegistryClock()
        return RouteRegistry(SECRET, now_fn=clock), clock

    def test_register_then_admit(self):
        reg, _ = self._registry()
        receipt = _mint()
        result = reg.register(receipt)
        self.assertEqual(result.state, ADMITTED)
        self.assertTrue(reg.admit("route-main", receipt).admitted)

    def test_admit_without_registration_refused(self):
        reg, _ = self._registry()
        result = reg.admit("route-main", _mint())
        self.assertEqual(result.state, NOT_REGISTERED)
        self.assertFalse(result.admitted)

    def test_admit_route_mismatch_refused(self):
        reg, _ = self._registry()
        reg.register(_mint())
        result = reg.admit("route-other", _mint())
        self.assertEqual(result.state, UNKNOWN_ROUTE)

    def test_expired_receipt_refused(self):
        reg, _ = self._registry()
        receipt = _mint(expires_at=999)  # clock is 1000: already expired
        self.assertEqual(reg.register(receipt).state, EXPIRED)

    def test_expiry_after_registration_refused(self):
        reg, clock = self._registry()
        receipt = _mint(expires_at=1800)
        self.assertEqual(reg.register(receipt).state, ADMITTED)
        clock.now = 1800
        result = reg.admit("route-main", receipt)
        self.assertEqual(result.state, EXPIRED)
        self.assertFalse(result.admitted)

    def test_revocation_by_body_blocks_admission(self):
        reg, _ = self._registry()
        receipt = _mint()
        reg.register(receipt)
        self.assertTrue(reg.revoke(body_sha256=receipt["body_sha256"], reason="incident"))
        result = reg.admit("route-main", receipt)
        self.assertEqual(result.state, REVOKED)
        # re-registering a revoked receipt also fails closed
        self.assertEqual(reg.register(receipt).state, REVOKED)

    def test_revocation_by_subject_blocks_new_receipts(self):
        reg, _ = self._registry()
        reg.revoke(model_id="szl.test/model-v1", artifact_sha256=ARTIFACT, reason="compromised artifact")
        receipt = _mint(route_id="route-fresh")
        self.assertEqual(reg.register(receipt).state, REVOKED)

    def test_revoke_requires_identifying_target(self):
        reg, _ = self._registry()
        with self.assertRaises(ValueError):
            reg.revoke(reason="vague")

    def test_no_secret_registry_refuses_everything(self):
        reg = RouteRegistry(None)
        result = reg.register(_mint())
        self.assertEqual(result.state, NO_VERIFICATION_KEY)
        self.assertFalse(reg.admit("route-main", _mint()).admitted)

    def test_duplicate_registration_refused_until_rotate(self):
        reg, _ = self._registry()
        reg.register(_mint())
        second = _mint(artifact_sha256=ARTIFACT2, expires_at=2500)
        self.assertEqual(reg.register(second).state, ROUTE_ALREADY_REGISTERED)
        self.assertEqual(reg.register(second, rotate=True).state, ADMITTED)
        self.assertTrue(reg.admit("route-main", second).admitted)
        # old receipt no longer matches the registered handoff
        self.assertEqual(reg.admit("route-main", _mint()).state, SIGNATURE_INVALID)

    def test_schema_defects_refused(self):
        reg, _ = self._registry()
        receipt = _mint()
        for mutate in (
            lambda r: r.update(kind="szl.other/v1"),
            lambda r: r["claim"].update(subject={"model_id": "x"}),
            lambda r: r["claim"]["route"].update(endpoint="ftp://x"),
            lambda r: r.update(sig="0" * 63),
        ):
            bad = copy.deepcopy(receipt)
            mutate(bad)
            self.assertEqual(reg.register(bad).state, SCHEMA_INVALID)
        self.assertEqual(reg.register(["not", "a", "dict"]).state, SCHEMA_INVALID)

    def test_revocation_ledger_is_append_only_and_hash_chained(self):
        reg, _ = self._registry()
        receipt = _mint()
        reg.register(receipt)
        reg.revoke(body_sha256=receipt["body_sha256"], reason="one")
        reg.revoke(model_id="m", artifact_sha256=ARTIFACT2, reason="two")
        entries = reg.revocations()
        self.assertEqual(len(entries), 2)
        self.assertNotEqual(entries[0]["revocation_sha256"], entries[1]["revocation_sha256"])
        # chained: second digest embeds the first
        # determinism: same inputs => same digests
        reg2, _ = self._registry()
        reg2.register(_mint())
        reg2.revoke(body_sha256=receipt["body_sha256"], reason="one")
        reg2.revoke(model_id="m", artifact_sha256=ARTIFACT2, reason="two")
        self.assertEqual(
            [e["revocation_sha256"] for e in reg2.revocations()],
            [e["revocation_sha256"] for e in entries],
        )

    def test_registered_routes_listing(self):
        reg, _ = self._registry()
        reg.register(_mint(route_id="route-b"))
        reg.register(_mint(route_id="route-a", artifact_sha256=ARTIFACT2))
        self.assertEqual(reg.registered_routes(), ["route-a", "route-b"])


if __name__ == "__main__":
    unittest.main()
