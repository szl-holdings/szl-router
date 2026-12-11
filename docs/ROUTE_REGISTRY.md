# Route Registry: receipt-gated route admission (work-map item 5)

OURO audit work-map item 5 (Kimi nonce SZL-KIMI-OURO-AUDIT-20261210-A47C2E,
Nemotron witness GO 8C41DV guardrails): the szl-gpu-bridge signed artifact
handoff feeds a router-side route registry, and **the router refuses routes
without a valid handoff receipt** (in-toto/SLSA-shaped schema + explicit
revocation mechanism).

## Contract

- Receipt kind: `szl.route-handoff/v1` (see `szl_router/route_registry.py`).
- Subject: `model_id` + `artifact_sha256` (64-hex). Route: `route_id` +
  `endpoint` (http/https). Expiry: `expires_at` unix seconds. Optional
  in-toto-style `predicate` block (e.g. SLSA build metadata) is bound into
  the signed claim. Hash-chained via optional `prev_body_sha256`
  (khipu pattern); `verify_chain` replays an ordered handoff chain.
- Signature: HMAC-SHA256 over the canonical-JSON claim with the registry
  secret. The secret lives ONLY in the environment of the minting
  (gpu-bridge) and verifying (router) sides — never in this repo, never
  logged.

## Fail-closed doctrine

A route is an operational permission grant, not an inference receipt, so
there is no UNSIGNED-honest admission path. Every defect refuses admission:

| State | Meaning |
| --- | --- |
| `ADMITTED` | valid, unexpired, unrevoked, matches the registered handoff |
| `NO_VERIFICATION_KEY` | registry has no secret configured — refuse everything |
| `SCHEMA_INVALID` | malformed receipt (wrong kind, bad hex, bad URL, ...) |
| `SIGNATURE_INVALID` | bad HMAC, tampered claim, body-digest mismatch, stale handoff after rotation |
| `EXPIRED` | `now >= expires_at` (checked at register AND at admit) |
| `REVOKED` | receipt body or subject (model_id + artifact) appears in the revocation ledger |
| `UNKNOWN_ROUTE` / `NOT_REGISTERED` | receipt/route mismatch or no registration |
| `ROUTE_ALREADY_REGISTERED` | duplicate registration without `rotate=True` |

Revocations are append-only and hash-chained (`revocation_sha256`), so a
revocation history is replay-checkable. Revoking by receipt body also
de-registers the route.

## Bug caught by the contract tests (disclosed)

The first implementation checked registration before revocation, so a
revoked (and therefore de-registered) route reported `NOT_REGISTERED`
instead of `REVOKED`. The tests caught it; the honest state is `REVOKED`,
and admission now checks the revocation ledger first.

## Gitleaks baseline wiring (same PR)

The pinned dockerized `gitleaks detect` job previously ran WITHOUT
`--config`, so the repo's `.gitleaks.toml` baseline (#211) was silently
dead weight (gitleaks auto-discovers config only in its cwd, never in
`--source`). This PR wires `--config /repo/.gitleaks.toml` into the job
per the estate-wide DEC21 doctrine (fail-closed if the file is missing).
