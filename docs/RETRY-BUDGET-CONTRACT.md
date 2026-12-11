# Retry Budget Contract (szl-retry-budget/1.0.0)

PROPOSE-ONLY absorb artifact, OUROBOROS LAP180. New files only; `szl_router/core.py` is NOT modified in this PR. Owner-gated merge (Stephen Lutar), per estate doctrine.

## The gap no one closed

The repo already has per-request bounded backoff with full jitter (`core._post_with_retry`). The world leaders each hold one moat:

- **Google SRE "Handling Overload"** (https://sre.google/workbook/handling-overload/, https://sre.google/sre-book/chapters/addressing-capacity/) — retry **budgets**: a bucket where every request adds tokens and every retry consumes them, so retries are capped to a fraction of traffic and retry storms are structurally impossible.
- **gRPC retry design** (https://grpc.io/docs/guides/retry/) — a **token bucket with per-attempt cost** and retry policies bound to service config.
- **AWS SDK adaptive retry mode** (https://docs.aws.amazon.com/sdkref/latest/guide/feature-retry-behavior.html) — a **client rate-tracking budget cell** that dynamically throttles retries under load.

None of them makes every retry admission a **hash-chained, offline-verifiable receipt**, and none routes budget exhaustion to a **fail-closed HOLD** instead of a silent extra attempt. The estate already runs fail-closed receipts everywhere else; this contract closes the loop: retries become governed, receipted spend.

## Contract

- `BudgetConfig` / `RetryBudget`: SRE-style token bucket. `record_request()` adds `tokens_per_request` (capped at `max_tokens`); `admit_retry()` consumes `retry_cost` or returns `DENY` (never consumes, never negative). All config fail-closed (`ValueError` on bool/zero/negative/float/None/`retry_cost > max_tokens`).
- `BackoffSchedule`: exponential ceiling `min(max_delay, base_delay * 2**attempt)` with **full jitter** in `[min_delay, ceiling]`, `1 <= max_attempts <= 64`, attempts outside range fail closed. RNG is **injected**, never global.
- `RetryReceipt`: immutable, hash-chained (`sha256` over receipt version `|` prev digest `|` canonical sorted-keys JSON). GENESIS = 64 zeros. Canonicalization is the estate's honest sorted-keys JSON, **not** full RFC 8785 JCS (disclosed, same pattern as `hatun_mcp.formula_receipts`).
- `RetryGovernor`: single admission point. `plan(attempt)` returns exactly one of `RETRY`, `HOLD_BUDGET_EXHAUSTED` (fail-closed: no sleep, no retry), `STOP_MAX_ATTEMPTS`. Every decision emits a receipt into a verifiable chain.
- `verify_receipt_chain(...)`: offline verifier; detects tamper (first bad index), genesis mismatch, sequence gaps, and truncation via `expected_head` terminal commitment. Never raises on malformed input: returns a fail-closed verdict.

## Determinism doctrine

No `time`, no `random` imports. Clocks and RNG are injected. Two governors with the same seed produce byte-identical receipt chains. Tests prove it.

## Honesty / NOT RUN disclosures

- `experiments_run = 0`: no benchmarks, no load tests, no production rollout.
- Integration with `core._post_with_retry` is **described, not wired** (owner-gated follow-up): before each retry sleep, consult `RetryGovernor.plan(attempt)`; `HOLD` fails closed to the client error path, never a silent drop, never a bypass.
- Leader absorb is doctrine-level (budgets, token cost, full jitter); no leader code copied.

## Labor chain (estate doctrine: workers never gate)

- Draft: kimi-k3.1-pro:cloud (nonce `SZL-LAP180-KIMI-7D3K9Q`).
- Adversarial witness: nemotron-3-ultra:cloud (nonce `SZL-LAP180-NEMO-5T8W2C`).
- Adjudication, tests, PR, receipts: orchestrator (Vibe CTO seat, LAP180).
