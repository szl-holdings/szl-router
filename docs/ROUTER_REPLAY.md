# Router replay harness (offline, stdlib-only)

`scripts/router_replay.py` replays SAVED `inference.route` receipts fully offline
and re-derives the recorded evidence. It is the batch replay companion to
`python -m szl_router.verify` (which verifies one envelope's signature).

## What it checks (per receipt, verdicts PASS / FAIL / UNVERIFIABLE)

- envelope presence and `kind == inference.route`
- required provenance fields (`served_by`, `sovereign`, `tier`, `energy_source`, `model`)
- energy doctrine: the router runs no joules meter, so `energy` must be the literal
  `UNAVAILABLE`; any number is flagged `FABRICATED_ENERGY` (measured-or-UNAVAILABLE, never invented)
- `request_digest` format (64 lowercase hex)
- attempt-trail shape: booleans are booleans, identifiers are single-line strings,
  latencies are finite, timestamps are monotonic
- optional blocks (`routing`, `cost`, `observer`, `grid_context`) must be objects or null
- batch digest replay: with `--requests`, re-computes the canonical SHA-256 over each saved
  `{model, messages}` and matches it against the receipt digests (both directions counted)
- signature: honestly `UNVERIFIABLE` in stdlib-only mode; with `--pubkey` AND the optional
  `szl-receipt` library installed it delegates to `szl_receipt.verify_receipt`

## Honest limits (non-negotiable)

- Offline only: no network, no routing, no provider qualification, no spending.
- A replay result is NOT a correctness claim about the route and NOT a permission grant.
- `UNVERIFIABLE` is disclosed with counts and never counted as a pass.
- Fail-closed exits: 0 = no FAIL, 1 = any FAIL, 2 = usage error, 3 = zero receipts.

## Usage

    python scripts/router_replay.py --receipts receipts.jsonl
    python scripts/router_replay.py --receipts receipts.jsonl --requests saved_requests.jsonl --out report.json
    python scripts/router_replay.py --self-test

Receipt input accepts base64 `x-szl-receipt` header values (one per line), JSON
envelope objects (one per line), or a single JSON array. Bare bodies are accepted
and labelled `ENVELOPE_ABSENT`, never silently passed.

## Provenance

- Propose-only draft, single commit, strictly additive (3 new files, 0 edits).
- Governed under Kimi nonce LAP10-OPS-20261206-KIMI after a CLEAR occupied-terrain
  verification lap (szl-router: 0 open PRs, no replay harness anywhere in the tree,
  code-search negative for replay tooling).
- Revert by reverting the single commit that added these files.
