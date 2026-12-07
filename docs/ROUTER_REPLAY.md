# Router replay harness (offline, stdlib-only)

`scripts/router_replay.py` replays SAVED `inference.route` receipts fully offline
and re-derives the recorded evidence. It is the batch replay companion to
`python -m szl_router.verify` (which verifies one envelope's signature).

## What it checks (per receipt, verdicts PASS / FAIL / UNVERIFIABLE)

- envelope presence and `kind == inference.route`; envelopes whose receipt rides
  in a base64 `payload` field (the szl-receipt DSSE shape emitted by
  `szl_router.receipts.build_envelope`) are decoded, and an undecodable payload
  is a FAIL, never a silent pass
- required provenance fields (`served_by`, `sovereign`, `tier`, `energy_source`,
  `model`); a missing required field is a FAIL (fail-closed), not an UNVERIFIABLE
- energy doctrine: the router runs no joules meter, so `energy` must be the literal
  `UNAVAILABLE`; any number is flagged `FABRICATED_ENERGY` (measured-or-UNAVAILABLE, never invented)
- `request_digest` format (64 lowercase hex)
- attempt-trail shape against the real `szl_router.core.Attempt` serialization:
  `provider` and `upstream_model` are single-line strings, `ok` is boolean,
  `latency_ms` is finite when present, optional `ts` is finite and monotonic
- optional blocks (`routing`, `cost`, `observer`, `grid_context`) must be objects or null
- batch digest replay: with `--requests`, re-computes the canonical SHA-256 over each saved
  `{model, messages}` and matches it against the receipt digests (both directions counted)
- signature: honestly `UNVERIFIABLE` in stdlib-only mode; with `--pubkey` AND the optional
  `szl-receipt` library installed it delegates to `szl_receipt.verify_receipt`

## Fail-closed behavior (non-negotiable)

- any FAIL exits 1; a missing required provenance field is a FAIL
- malformed, unreadable, or non-object input exits 2 (usage error), including a
  JSON array containing non-object entries (rejected, never silently dropped)
- zero receipts processed exits 3
- `UNVERIFIABLE` is disclosed with counts and never counted as a pass

## Honest limits (non-negotiable)

- Offline only: no network, no routing, no provider qualification, no spending.
- A replay result is NOT a correctness claim about the route and NOT a permission grant.
- `UNVERIFIABLE` is disclosed with counts and never counted as a pass.

## Usage

    python scripts/router_replay.py --receipts receipts.jsonl
    python scripts/router_replay.py --receipts receipts.jsonl --requests saved_requests.jsonl --out report.json
    python scripts/router_replay.py --self-test

Receipt input accepts base64 `x-szl-receipt` header values (one per line), JSON
envelope objects (one per line), or a single JSON array. Bare bodies are accepted
and labelled `ENVELOPE_ABSENT`, never silently passed. Envelopes carrying the
receipt in a base64 `payload` are decoded to the receipt body before checking.

## Provenance

- Propose-only draft, single commit, strictly additive (3 new files, 0 edits).
- Governed under Kimi nonce LAP10-OPS-20261206-KIMI after a CLEAR occupied-terrain
  verification lap (szl-router: 0 open PRs, no replay harness anywhere in the tree,
  code-search negative for replay tooling).
- Follow-up commit fixes review findings against the measured contract
  (payload-envelope decoding, `upstream_model`/`latency_ms` attempt fields,
  fail-closed missing provenance fields, non-object array entry rejection,
  documented exit 2 for malformed input); test suite extended to 11 tests.
- Revert by reverting the commits that added these files.
