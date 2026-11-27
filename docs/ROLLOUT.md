# Staged rollout, shadow mirror and auto-rollback (plan item #3)

Status: DRAFT on local branch `saywa/frontier-3-rollout`. Not pushed. Author: Saywa.

## Pieces
- `szl_router/rollout.py`: `RoutePlan` (stable, canary, `canary_weight_pct` default **1.0**,
  `shadow` default **false**), `Rollout.select()` with sticky sha256 buckets (10,000 buckets,
  salt|route|key), `ShadowMirror` (daemon thread, bounded to 8 in flight, drops beyond that,
  swallows errors, discards the response, reports only arm/target/ok/latency).
- `szl_router/app.py`: `/v1/chat/completions` asks `_ROLLOUT.select()` after model validation.
  With no `SZL_ROLLOUT_CONFIG` the path is unchanged (no header, same receipt). With a plan it
  serves the selected logical model, adds `x-szl-rollout` (arm, bucket, weight) and, only if
  `shadow: true`, mirrors after the answer is built. `observer.requested_model` keeps the
  caller's original model name.
- `router_control/promotion.py`: `PromotionController` state machine
  CANARY -> (PROMOTE_STEP)* -> PROMOTED, or -> ROLLED_BACK (latched; `reset()` is a human act).
  `apply_decision()` sets weight 0 on rollback.

## Decision rules
| Check | FAIL (rollback, needs >= 50 canary requests) | PASS (needs >= 500 requests) |
|---|---|---|
| error rate | canary > 2% or > stable + 0.5 pt | otherwise |
| p95 latency | canary > 8,000 ms or > 1.25 x stable | otherwise |
| refusal rate | canary > stable + 3 pt | otherwise |
| held-out delta | canary - stable < -0.01 (>= 50 items) | >= 200 items |
| evidence age | stale (> 900 s) evidence can neither roll back nor promote | <= 900 s |

Missing / non-finite / under-sampled = UNKNOWN = HOLD. UNKNOWN never promotes.
The controller will not move past `max_auto_stage_pct` (1.0) on its own: a step to 10% returns
HOLD `needs_named_approval:stage_10pct`.

## Decision records
Canonical JSON (sorted keys, no NaN), sha256, `prev_sha256` chain, `signature: "UNSIGNED"`.
`verify_chain()` detects tampering. Signing is a separate approved step.

## ADR alignment
- ADR-0007 (progressive delivery, tested rollback per lane): staged split with success/failure
  metrics and an automatic, tested rollback; config changes ride the same path.
- ADR-0012 §3/§7: serving stays behind the edge gateway; approvals are machine checks
  (`max_auto_stage_pct`). No dedicated placement ADR from Chakana was found (see report).

## Kill switch / rollback
`SZL_ROLLOUT_KILL=1` (env) -> 100% stable immediately. Or unset `SZL_ROLLOUT_CONFIG`.
