#!/usr/bin/env python3
"""Offline replay harness for SZL Router inference.route receipts.

Replays SAVED receipts (and, optionally, saved requests) fully offline and
re-derives the recorded evidence: it recomputes request digests, checks
receipt-body honesty invariants (energy UNAVAILABLE doctrine, required
provenance fields, attempt-trail shape) and reports PASS / FAIL /
UNVERIFIABLE per check. It never contacts a network, never routes a
request, never qualifies a provider, and never fabricates a verdict.
stdlib-only: ECDSA signature verification is reported UNVERIFIABLE unless
the optional szl-receipt library is importable AND a public key is given.
A replay result is NOT a correctness claim about the route and NOT a
permission grant; replay means the recorded evidence is internally
consistent and digest-reproducible, nothing more.

Fail-closed: any FAIL exits 1; a missing required provenance field is a
FAIL, not an UNVERIFIABLE; zero receipts processed exits 3; malformed or
unreadable input exits 2 (usage error). UNVERIFIABLE never counts as a
pass and is always disclosed with counts.

Usage:
  python scripts/router_replay.py --receipts receipts.jsonl
  python scripts/router_replay.py --receipts r.jsonl --requests q.jsonl --out report.json
  python scripts/router_replay.py --self-test

Receipt input forms, auto-detected per line (or one JSON array per file):
  * base64 x-szl-receipt header values (one per line); the decoded value is
    the envelope, whose receipt body may sit in a base64 `payload` field
    (szl-receipt DSSE shape) or in a plain `body` object
  * JSON envelope objects (one per line), same payload/body handling
  * bare receipt bodies (noted as ENVELOPE_ABSENT, never a silent pass)
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import sys
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

RECEIPT_KIND = 'inference.route'
REQUIRED_STR_FIELDS = ('served_by', 'sovereign', 'tier', 'energy_source', 'model')


def canonical_request_digest(model: str, messages: Any) -> str:
    'Stable SHA-256 over finite JSON model/messages (szl_router.receipts contract).' + ''
    if type(model) is not str or not model:
        raise ValueError('request model must be a nonempty string')
    blob = json.dumps({'model': model, 'messages': messages},
                      sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()


def _is_hex64(value: Any) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(c in '0123456789abcdef' for c in value))


def _single_line_str(value: Any) -> bool:
    return (isinstance(value, str) and bool(value.strip())
            and value.splitlines() == [value])


def _finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def _result(check: str, verdict: str, detail: str = '') -> Dict[str, str]:
    return {'check': check, 'verdict': verdict, 'detail': detail}


def load_receipts(path: str) -> List[Dict[str, Any]]:
    'Load receipts from a file of base64 lines, JSON lines, or a JSON array.' + ''
    raw = open(path, 'r', encoding='utf-8').read()
    out: List[Dict[str, Any]] = []
    stripped = raw.strip()
    if stripped.startswith('['):
        arr = json.loads(stripped)
        if not isinstance(arr, list):
            raise ValueError('JSON array file must contain an array')
        for i, entry in enumerate(arr):
            if not isinstance(entry, dict):
                raise ValueError('receipt array entry %d is not an object' % i)
            out.append(entry)
        return out
    for line in stripped.splitlines():
        line = line.strip()
        if not line:
            continue
        obj: Optional[Dict[str, Any]] = None
        try:
            obj = json.loads(base64.b64decode(line, validate=True).decode('utf-8'))
        except Exception:
            try:
                obj = json.loads(line)
            except Exception:
                obj = None
        if not isinstance(obj, dict):
            raise ValueError('unparseable receipt line: ' + line[:80])
        out.append(obj)
    return out


def load_requests(path: str) -> List[Tuple[str, Any]]:
    'Load saved requests as (model, messages) pairs from JSON/JSONL.' + ''
    raw = open(path, 'r', encoding='utf-8').read()
    stripped = raw.strip()
    items: List[Dict[str, Any]] = []
    if stripped.startswith('['):
        items = json.loads(stripped)
    else:
        for line in stripped.splitlines():
            line = line.strip()
            if line:
                items.append(json.loads(line))
    pairs: List[Tuple[str, Any]] = []
    for it in items:
        if not isinstance(it, dict) or 'model' not in it or 'messages' not in it:
            raise ValueError('request items must be objects with model and messages')
        pairs.append((it['model'], it['messages']))
    return pairs


def split_envelope(obj: Dict[str, Any]) -> Dict[str, Any]:
    'Normalize an input object into kind / body / envelope flags.' + ''
    info: Dict[str, Any] = {'envelope_absent': False, 'kind': None,
                            'signed': None, 'signature_present': False,
                            'payload_error': None, 'body': None}
    body = obj.get('body') if isinstance(obj.get('body'), dict) else None
    payload_kind: Optional[str] = None
    payload = obj.get('payload') if 'payload' in obj else None
    if body is None and isinstance(payload, str) and payload.strip():
        # szl-receipt DSSE envelope shape: the receipt (kind + body) rides in a
        # base64 `payload` field, not a plain `body` object.
        try:
            decoded = json.loads(base64.b64decode(payload, validate=True).decode('utf-8'))
        except Exception as ex:
            info['payload_error'] = 'undecodable base64 payload: ' + repr(ex)[:80]
            decoded = None
        if isinstance(decoded, dict):
            payload_kind = decoded.get('kind') if isinstance(decoded.get('kind'), str) else None
            inner = decoded.get('body') if isinstance(decoded.get('body'), dict) else None
            body = inner if inner is not None else decoded
    elif body is None and payload is not None:
        info['payload_error'] = 'payload present but not a base64 string'
    if body is None:
        body = obj
        info['envelope_absent'] = True
    info['kind'] = payload_kind or (obj.get('kind') if isinstance(obj.get('kind'), str) else None)
    signed = obj.get('signed')
    if isinstance(signed, bool):
        info['signed'] = signed
    for key in ('signature', 'sig', 'signatures'):
        if obj.get(key):
            info['signature_present'] = True
    info['body'] = body
    return info


def check_body(body: Dict[str, Any]) -> List[Dict[str, str]]:
    'Honesty-invariant checks over one inference.route receipt body.' + ''
    results: List[Dict[str, str]] = []
    for field in REQUIRED_STR_FIELDS:
        val = body.get(field)
        if _single_line_str(val) or (field == 'sovereign' and isinstance(val, bool)):
            results.append(_result('field:' + field, 'PASS'))
        elif val is None:
            results.append(_result('field:' + field, 'FAIL',
                                  'required provenance field absent (fail-closed)'))
        else:
            results.append(_result('field:' + field, 'FAIL', 'not a single-line nonempty string (sovereign may be boolean)'))
    energy = body.get('energy')
    if energy == 'UNAVAILABLE':
        results.append(_result('energy-doctrine', 'PASS', 'UNAVAILABLE as contracted'))
    elif energy is None:
        results.append(_result('energy-doctrine', 'FAIL',
                              'energy absent: contract says the literal UNAVAILABLE, never a number and never omitted'))
    else:
        results.append(_result('energy-doctrine', 'FAIL', 'FABRICATED_ENERGY: contract says UNAVAILABLE, never a number'))
    digest = body.get('request_digest')
    if _is_hex64(digest):
        results.append(_result('digest-format', 'PASS'))
    else:
        results.append(_result('digest-format', 'FAIL', 'request_digest must be 64 lowercase hex chars'))
    attempts = body.get('attempts')
    if attempts is None:
        results.append(_result('attempts-shape', 'PASS', 'None is contract-valid (no attempts recorded)'))
    elif not isinstance(attempts, list):
        results.append(_result('attempts-shape', 'FAIL', 'attempts must be a list when present'))
    else:
        bad: List[str] = []
        prev_ts: Optional[float] = None
        for i, at in enumerate(attempts):
            if not isinstance(at, dict):
                bad.append('attempt %d not an object' % i)
                continue
            if not isinstance(at.get('ok'), bool):
                bad.append('attempt %d ok not boolean' % i)
            if not _single_line_str(at.get('provider')):
                bad.append('attempt %d provider not single-line string' % i)
            # Contract field names match szl_router.core.Attempt.__dict__:
            # upstream_model and latency_ms (serialized as-is by the router).
            if not _single_line_str(at.get('upstream_model')):
                bad.append('attempt %d upstream_model not single-line string' % i)
            lat = at.get('latency_ms')
            if lat is not None and not _finite_number(lat):
                bad.append('attempt %d latency_ms not finite' % i)
            ts = at.get('ts')
            if ts is not None:
                if not _finite_number(ts):
                    bad.append('attempt %d ts not finite' % i)
                elif prev_ts is not None and ts < prev_ts:
                    bad.append('attempt %d ts regresses (non-monotonic trail)' % i)
                if _finite_number(ts):
                    prev_ts = float(ts)
        if bad:
            results.append(_result('attempts-shape', 'FAIL', '; '.join(bad[:4])))
        else:
            results.append(_result('attempts-shape', 'PASS'))
    usage = body.get('usage')
    if usage is None or isinstance(usage, dict):
        results.append(_result('usage-shape', 'PASS'))
    else:
        results.append(_result('usage-shape', 'FAIL', 'usage must be an object or null'))
    for block in ('routing', 'cost', 'observer', 'grid_context'):
        val = body.get(block)
        if val is None or isinstance(val, dict):
            results.append(_result('block:' + block, 'PASS'))
        else:
            results.append(_result('block:' + block, 'FAIL', 'must be an object or null when present'))
    return results


def signature_verdicts(infos: List[Dict[str, Any]], pubkey_pem: Optional[str]) -> List[Dict[str, str]]:
    'Signature checks: honest UNVERIFIABLE in stdlib-only mode.' + ''
    results: List[Dict[str, str]] = []
    sr = None
    try:
        import szl_receipt  # type: ignore  # noqa: PLC0415
        sr = szl_receipt
    except Exception:
        sr = None
    for i, info in enumerate(infos):
        if sr is None or pubkey_pem is None:
            results.append(_result('receipt[%d]:signature' % i, 'UNVERIFIABLE',
                                   'stdlib harness cannot verify ECDSA; use szl_router.verify with a public key'))
            continue
        ok, note = sr.verify_receipt(info.get('_obj'), public_key_pem=pubkey_pem)
        results.append(_result('receipt[%d]:signature' % i, 'PASS' if ok else 'FAIL', str(note)))
    return results


def replay(receipts: List[Dict[str, Any]], requests: Optional[List[Tuple[str, Any]]],
            pubkey_pem: Optional[str] = None) -> Dict[str, Any]:
    'Run the full offline replay and build the report.' + ''
    per_receipt: List[Dict[str, Any]] = []
    infos: List[Dict[str, Any]] = []
    for i, obj in enumerate(receipts):
        info = split_envelope(obj)
        info['_obj'] = obj
        info['_index'] = i
        infos.append(info)
        checks: List[Dict[str, str]] = []
        if info.get('payload_error'):
            checks.append(_result('envelope', 'FAIL', str(info['payload_error'])))
        elif info['envelope_absent']:
            checks.append(_result('envelope', 'UNVERIFIABLE', 'ENVELOPE_ABSENT: bare body supplied'))
        else:
            checks.append(_result('envelope', 'PASS', 'envelope object present'))
        if info['kind'] == RECEIPT_KIND:
            checks.append(_result('kind', 'PASS', RECEIPT_KIND))
        elif info['kind'] is None:
            checks.append(_result('kind', 'UNVERIFIABLE', 'kind absent'))
        else:
            checks.append(_result('kind', 'FAIL', 'unexpected kind: ' + str(info['kind'])[:60]))
        checks.extend(check_body(info['body']))
        per_receipt.append({'index': i, 'checks': checks})
    # digest replay across the whole batch
    batch_checks: List[Dict[str, str]] = []
    receipt_digests = [info['body'].get('request_digest') for info in infos]
    if requests is None:
        batch_checks.append(_result('digest-replay', 'UNVERIFIABLE', 'no saved requests supplied; digest recompute not possible'))
    else:
        req_digests: List[str] = []
        for model, messages in requests:
            try:
                req_digests.append(canonical_request_digest(model, messages))
            except ValueError as ex:
                batch_checks.append(_result('request-parse', 'FAIL', str(ex)))
        want = Counter(d for d in receipt_digests if _is_hex64(d))
        got = Counter(req_digests)
        matched = sum((want & got).values())
        receipt_only = want - got
        request_only = got - want
        detail = 'matched=%d receipt_only=%d request_only=%d' % (matched, sum(receipt_only.values()), sum(request_only.values()))
        if sum(receipt_only.values()) == 0 and sum(request_only.values()) == 0 and matched > 0:
            batch_checks.append(_result('digest-replay', 'PASS', detail))
        else:
            batch_checks.append(_result('digest-replay', 'FAIL', detail))
    all_checks = signature_verdicts(infos, pubkey_pem)
    flat: List[Dict[str, str]] = []
    for pr in per_receipt:
        flat.extend(pr['checks'])
    flat.extend(batch_checks)
    flat.extend(all_checks)
    counts = Counter(c['verdict'] for c in flat)
    report = {
        'schema': 'szl.router.replay/v1',
        'receipts': len(receipts),
        'requests': len(requests) if requests is not None else 0,
        'counts': {'PASS': counts.get('PASS', 0), 'FAIL': counts.get('FAIL', 0),
                   'UNVERIFIABLE': counts.get('UNVERIFIABLE', 0)},
        'per_receipt': per_receipt,
        'batch_checks': batch_checks,
        'signature_checks': all_checks,
        'limits': ['offline only; no network, no routing, no qualification',
                   'signature verification UNVERIFIABLE in stdlib-only mode',
                   'replay consistency is not route correctness and not a permission grant'],
    }
    return report


def _print_report(report: Dict[str, Any]) -> None:
    c = report['counts']
    print('router replay: receipts=%d requests=%d' % (report['receipts'], report['requests']))
    print('PASS=%d FAIL=%d UNVERIFIABLE=%d' % (c['PASS'], c['FAIL'], c['UNVERIFIABLE']))
    for bc in report['batch_checks']:
        print('batch %s: %s %s' % (bc['check'], bc['verdict'], bc['detail']))
    fails = [c2 for c2 in report['signature_checks'] if c2['verdict'] == 'FAIL']
    for f in fails[:5]:
        print('FAIL %s: %s' % (f['check'], f['detail']))
    for pr in report['per_receipt']:
        for ch in pr['checks']:
            if ch['verdict'] == 'FAIL':
                print('FAIL receipt[%d] %s: %s' % (pr['index'], ch['check'], ch['detail']))


def _synthetic_body(model: str = 'szl-large', digest: Optional[str] = None, energy: Any = 'UNAVAILABLE',
                   attempts: Any = None) -> Dict[str, Any]:
    body = {'served_by': 'szl-sovereign-1', 'sovereign': True, 'tier': 'sovereign',
            'energy_source': 'UNAVAILABLE', 'energy': energy, 'model': model,
            'attempts': attempts, 'usage': {'total_tokens': 1},
            'request_digest': digest or canonical_request_digest(model, [{'role': 'user', 'content': 'hi'}])}
    return body


def self_test() -> int:
    'Synthetic self-test: the harness must catch every seeded defect class.' + ''
    ok = True
    good = _synthetic_body()
    rep = replay([{'kind': RECEIPT_KIND, 'body': good, 'signed': False}],
                 [('szl-large', [{'role': 'user', 'content': 'hi'}])])
    ok = ok and rep['counts']['FAIL'] == 0 and rep['counts']['PASS'] > 0
    ok = ok and rep['counts']['UNVERIFIABLE'] >= 1  # signature UNVERIFIABLE honestly
    # genuine contract attempt trail (szl_router.core.Attempt field names) must PASS
    good_attempts = _synthetic_body(attempts=[{'provider': 'p', 'upstream_model': 'm',
                                               'ok': True, 'latency_ms': 12}])
    rep_contract = replay([{'kind': RECEIPT_KIND, 'body': good_attempts}], None)
    ok = ok and rep_contract['counts']['FAIL'] == 0
    # DSSE-style envelope: receipt body inside a base64 payload must be decoded
    envelope = {'payload': base64.b64encode(json.dumps({'kind': RECEIPT_KIND, 'body': good})
                                            .encode('utf-8')).decode('ascii'),
                'signed': False}
    rep_env = replay([envelope], None)
    env_checks = rep_env['per_receipt'][0]['checks']
    ok = ok and any(c2['check'] == 'envelope' and c2['verdict'] == 'PASS' for c2 in env_checks)
    ok = ok and any(c2['check'] == 'kind' and c2['verdict'] == 'PASS' for c2 in env_checks)
    # undecodable payload must FAIL closed, never silently pass
    rep_badenv = replay([{'payload': '!!!not-base64!!!', 'signed': False}], None)
    ok = ok and any(c2['check'] == 'envelope' and c2['verdict'] == 'FAIL'
                    for c2 in rep_badenv['per_receipt'][0]['checks'])
    # missing required provenance field must FAIL closed
    stripped = dict(good)
    stripped.pop('served_by')
    rep_stripped = replay([{'kind': RECEIPT_KIND, 'body': stripped}], None)
    ok = ok and any(c2['check'] == 'field:served_by' and c2['verdict'] == 'FAIL'
                    for c2 in rep_stripped['per_receipt'][0]['checks'])
    bad_digest = _synthetic_body(digest='0' * 64)
    rep2 = replay([{'kind': RECEIPT_KIND, 'body': bad_digest}],
                  [('szl-large', [{'role': 'user', 'content': 'hi'}])])
    ok = ok and rep2['counts']['FAIL'] >= 1  # digest-replay must FAIL
    fab_energy = _synthetic_body(energy=42)
    rep3 = replay([{'kind': RECEIPT_KIND, 'body': fab_energy}], None)
    ok = ok and any(c2['verdict'] == 'FAIL' and c2['check'] == 'energy-doctrine' for c2 in rep3['per_receipt'][0]['checks'])
    bad_attempts = _synthetic_body(attempts=[{'provider': 'p', 'upstream_model': 'm', 'ok': True, 'ts': 2.0},
                                             {'provider': 'p', 'upstream_model': 'm', 'ok': True, 'ts': 1.0}])
    rep4 = replay([{'kind': RECEIPT_KIND, 'body': bad_attempts}], None)
    ok = ok and any(c2['verdict'] == 'FAIL' and c2['check'] == 'attempts-shape' for c2 in rep4['per_receipt'][0]['checks'])
    import tempfile, os
    b64line = base64.b64encode(json.dumps({'kind': RECEIPT_KIND, 'body': good, 'signed': False})
                              .encode('utf-8')).decode('ascii')
    fd, path = tempfile.mkstemp(suffix='.jsonl')
    os.write(fd, (b64line + chr(10)).encode('ascii'))
    os.close(fd)
    loaded = load_receipts(path)
    os.unlink(path)
    ok = ok and len(loaded) == 1 and loaded[0]['kind'] == RECEIPT_KIND
    # a JSON array with a non-object entry must be rejected, not silently dropped
    arr = '[' + json.dumps({'kind': RECEIPT_KIND, 'body': good}) + ', 42]'
    fd, arr_path = tempfile.mkstemp(suffix='.json')
    os.write(fd, arr.encode('utf-8'))
    os.close(fd)
    try:
        load_receipts(arr_path)
        ok = False
    except ValueError:
        pass
    os.unlink(arr_path)
    print('SELF_TEST ' + ('PASS' if ok else 'FAIL'))
    return 0 if ok else 1


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description='Offline SZL Router receipt replay harness')
    ap.add_argument('--receipts', help='receipt file: base64 lines, JSON lines, or JSON array')
    ap.add_argument('--requests', help='optional saved requests (JSON/JSONL of model+messages)')
    ap.add_argument('--pubkey', help='optional public key PEM path (signature verify only with szl-receipt installed)')
    ap.add_argument('--out', help='optional JSON report output path')
    ap.add_argument('--self-test', action='store_true', help='run the synthetic self-test')
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.receipts:
        ap.print_usage()
        return 2
    try:
        receipts = load_receipts(args.receipts)
        requests = load_requests(args.requests) if args.requests else None
        pubkey = open(args.pubkey, 'r', encoding='utf-8').read() if args.pubkey else None
    except (OSError, ValueError) as ex:
        print('usage error: %s' % ex, file=sys.stderr)
        return 2
    report = replay(receipts, requests, pubkey)
    _print_report(report)
    if args.out:
        with open(args.out, 'w', encoding='utf-8') as fh:
            json.dump(report, fh, indent=1)
    if report['receipts'] == 0:
        return 3
    return 1 if report['counts']['FAIL'] > 0 else 0


if __name__ == '__main__':
    sys.exit(main())
