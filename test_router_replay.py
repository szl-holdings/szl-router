"""Tests for the offline router receipt replay harness (stdlib-only).

No network, no keys, no routing: the tests exercise the harness on
synthetic receipts only and check contract fidelity of the digest
against szl_router.receipts.request_digest (which is dependency-free).
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent
HARNESS = REPO_ROOT / 'scripts' / 'router_replay.py'


def _load_harness():
    spec = importlib.util.spec_from_file_location('router_replay_under_test', HARNESS)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_self_test_passes():
    rr = _load_harness()
    assert rr.self_test() == 0


def test_digest_contract_matches_router_module():
    rr = _load_harness()
    from szl_router import receipts
    vectors = [
        ('szl-large', [{'role': 'user', 'content': 'hi'}]),
        ('szl-auto', []),
        ('m', [{'role': 'user', 'content': 'unicode: éè ✅ check'}]),
    ]
    for model, messages in vectors:
        assert rr.canonical_request_digest(model, messages) == receipts.request_digest(model, messages)


def test_fabricated_energy_is_flagged():
    rr = _load_harness()
    body = rr._synthetic_body(energy=42)
    rep = rr.replay([{'kind': rr.RECEIPT_KIND, 'body': body}], None)
    checks = rep['per_receipt'][0]['checks']
    assert any(c['verdict'] == 'FAIL' and c['check'] == 'energy-doctrine' for c in checks)


def test_tampered_digest_fails_replay():
    rr = _load_harness()
    body = rr._synthetic_body(digest='0' * 0 or '0' * 64)
    rep = rr.replay([{'kind': rr.RECEIPT_KIND, 'body': body}],
                    [('szl-large', [{'role': 'user', 'content': 'hi'}])])
    assert rep['counts']['FAIL'] >= 1
