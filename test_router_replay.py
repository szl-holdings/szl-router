"""Tests for the offline router receipt replay harness (stdlib-only).

No network, no keys, no routing: the tests exercise the harness on
synthetic receipts only and check contract fidelity of the digest
against szl_router.receipts.request_digest (which is dependency-free).
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import tempfile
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
    body = rr._synthetic_body(digest='0' * 64)
    rep = rr.replay([{'kind': rr.RECEIPT_KIND, 'body': body}],
                    [('szl-large', [{'role': 'user', 'content': 'hi'}])])
    assert rep['counts']['FAIL'] >= 1


def test_dsse_payload_envelope_decodes_body():
    """An envelope whose receipt rides in a base64 `payload` (the shape
    szl_router.receipts.build_envelope emits via szl-receipt) must be decoded,
    not mistaken for a bare body."""
    rr = _load_harness()
    body = rr._synthetic_body()
    envelope = {'payload': base64.b64encode(
        json.dumps({'kind': rr.RECEIPT_KIND, 'body': body}).encode('utf-8')
    ).decode('ascii'), 'signed': False}
    rep = rr.replay([envelope], None)
    checks = rep['per_receipt'][0]['checks']
    assert any(c['check'] == 'envelope' and c['verdict'] == 'PASS' for c in checks)
    assert any(c['check'] == 'kind' and c['verdict'] == 'PASS' for c in checks)
    assert any(c['check'] == 'field:served_by' and c['verdict'] == 'PASS' for c in checks)
    assert rep['counts']['FAIL'] == 0


def test_undecodable_payload_fails_closed():
    rr = _load_harness()
    rep = rr.replay([{'payload': '%%%not-base64%%%', 'signed': False}], None)
    checks = rep['per_receipt'][0]['checks']
    assert any(c['check'] == 'envelope' and c['verdict'] == 'FAIL' for c in checks)


def test_contract_attempt_trail_passes():
    """Genuine szl_router.core.Attempt serialization uses upstream_model and
    latency_ms; a valid trail must PASS attempts-shape."""
    rr = _load_harness()
    body = rr._synthetic_body(attempts=[
        {'provider': 'box_gpu', 'upstream_model': 'kimi-k3.1-pro', 'ok': True, 'latency_ms': 812},
        {'provider': 'box_gpu', 'upstream_model': 'kimi-k3.1-pro', 'ok': False, 'latency_ms': 3},
    ])
    rep = rr.replay([{'kind': rr.RECEIPT_KIND, 'body': body}], None)
    checks = rep['per_receipt'][0]['checks']
    assert any(c['check'] == 'attempts-shape' and c['verdict'] == 'PASS' for c in checks)
    assert rep['counts']['FAIL'] == 0


def test_missing_required_provenance_field_fails():
    rr = _load_harness()
    body = rr._synthetic_body()
    body.pop('served_by')
    rep = rr.replay([{'kind': rr.RECEIPT_KIND, 'body': body}], None)
    checks = rep['per_receipt'][0]['checks']
    assert any(c['check'] == 'field:served_by' and c['verdict'] == 'FAIL' for c in checks)
    assert rep['counts']['FAIL'] >= 1


def test_array_with_non_object_entry_is_rejected():
    rr = _load_harness()
    body = rr._synthetic_body()
    arr = '[' + json.dumps({'kind': rr.RECEIPT_KIND, 'body': body}) + ', 42]'
    fd, path = tempfile.mkstemp(suffix='.json')
    os.write(fd, arr.encode('utf-8'))
    os.close(fd)
    try:
        with pytest.raises(ValueError):
            rr.load_receipts(path)
    finally:
        os.unlink(path)


def test_malformed_receipt_file_exits_two():
    rr = _load_harness()
    fd, path = tempfile.mkstemp(suffix='.jsonl')
    os.write(fd, b'this is not json or base64\n')
    os.close(fd)
    try:
        assert rr.main(['--receipts', path]) == 2
    finally:
        os.unlink(path)


def test_missing_receipt_file_exits_two():
    rr = _load_harness()
    assert rr.main(['--receipts', '/nonexistent/no-such-file.jsonl']) == 2
