# Staged rollout, shadow mirror and auto-rollback (ADR-0018 #3)

Status: DRAFT PR. Not merged, not deployed, not signed. Author: Saywa.

ADR-0018 places rollout policy in `router_control` (control plane) and makes `szl_router`
(data plane) execute only. This branch implements that split.

## Pieces
- `router_control/rollout_plan.py`: `PlanPublisher`, the single writer of the rollout plan.
  `set_route()`, `set_canary_weight()` (refuses a weight above `max_auto_stage_pct`, default
  **1.0**, without `approved_by`), `rollback()` (weight 0 + latch with `latched_by`/`reason`),
  `reset_latch(reset_by=<named human>)`, `rotate_plan_id()` (new plan_id + new salt),
  `build()` / `publish(path)` (atomic write). No import of `szl_router`, so the
  `router_control` image stays self-contained.
- `router_control/promotion.py`: `PromotionController` state machine
  CANARY -> (PROMOTE_STEP)* -> PROMOTED, or -> ROLLED_BACK (latched; `reset()` is a human act).
  `apply_decision(decision, publisher)` latches the publisher on ROLLBACK and sets the stage
  weight on PROMOTE_STEP; the caller then republishes.
- `szl_router/rollout.py`: `verify_plan()`, `PlanConsumer` (verifies and caches the published
  plan, rejects replays), `Rollout.select()` (sticky salted buckets), `ShadowMirror`.
  It holds no weights and has no mutators.
- `szl_router/app.py`: `/v1/chat/completions` asks `_ROLLOUT.select()` after model validation.
  With no plan location the path is unchanged (no header, same receipt). Otherwise it serves the
  selected logical model and adds `x-szl-rollout` (arm, bucket, weight, reason, `plan_id`,
  `plan_version`). The same block appears in `x_szl_provenance.rollout` and in the receipt
  body as `rollout`. The receipt's `model` and `rollout.target` identify the final logical
  dispatch target after fallback. The request digest and `observer.requested_model` use the
  caller's original model. HTTP 502 includes the rollout header and provenance alongside the
  attempts, without a success receipt or shadow call. Mirroring runs only after a successful
  dispatch and only when the plan sets `shadow: true`.

## Plan contract (`szl.router.rollout-plan/v1`)
```
{"schema", "plan_id", "version", "issued_at", "ttl_s", "salt", "routes", "sha256"}
routes.<name> = {"stable", "canary", "canary_weight_pct", "shadow", "shadow_target", "latch"}
```
`sha256` = sha256 of the canonical JSON (sorted keys, compact, no NaN) of every other field.
`sha256` is **integrity only**: anyone who can write the plan file can recompute it. Authenticity:
if router_control has a `mac_key` it adds `mac` = HMAC-SHA256 over every field except `sha256`
and `mac`, and the data plane (key in `SZL_ROLLOUT_PLAN_MAC_KEY`, >= 16 bytes, a shared secret,
never logged) rejects a plan without a valid `mac` (`plan_invalid:bad_mac`). A set but too-short
key rejects every plan; it never downgrades to unauthenticated. **Data-plane ceiling:** without a
key the plan cannot be authenticated, so the data plane refuses any route above 1% canary weight
(`plan_invalid:weight_above_ceiling`) and `PlanPublisher.build()` refuses to emit one. Weights
above 1% therefore need a key on both sides (and the publisher's named approval).
`version` rises on every publish. `ttl_s` is at most 86,400 s (default 300 s); the controller
republishes before it lapses. The data plane reads the file named by
`SZL_ROUTER_CONTROL_PLAN_PATH`. It never reads `SZL_ROLLOUT_CONFIG` or any free-form rollout
config, and an unhashed legacy file at that path is rejected.

## Fail to stable, never last-known-canary
| Condition | Data plane serves | `reason` |
|---|---|---|
| no plan path configured | requested model, unchanged | `no_plan` (no header) |
| plan file missing / unset | requested model | `plan_missing` |
| bad JSON, NaN, bad schema, bad hash | requested model | `plan_invalid:<code>` |
| older version of a seen plan_id; same version different hash | requested model | `plan_invalid:version_replay` / `version_conflict` |
| salt changed under the same plan_id | requested model | `plan_invalid:salt_changed` |
| different plan_id with an older `issued_at` than the newest accepted plan | requested model | `plan_invalid:plan_id_older` |
| MAC key configured and `mac` missing/wrong | requested model | `plan_invalid:bad_mac` |
| no MAC key and a route above 1% | requested model | `plan_invalid:weight_above_ceiling` |
| `issued_at` more than 60 s in the future | requested model | `plan_invalid:issued_in_future` |
| past `issued_at + ttl_s` (incl. controller unreachable > ttl) | route's verified `stable` | `plan_expired` |
| route latched | route's `stable` | `latched` |
| `SZL_ROLLOUT_KILL=1` | route's `stable` | `kill_switch` |

A source read error within ttl keeps the last verified plan; past ttl it is stable.
Replay state (`plan_id` versions, newest `issued_at`) lives in memory and resets on restart, so
within a plan's ttl an older authentic plan can be replayed after a restart. A plan target that
is not a known chat model is served as the route's verified `stable` target
(`target_unknown_fallback_stable`), or the requested model if that is unknown too.

## Sticky salted routing
bucket = sha256(`salt | route | caller_key`) mod 10,000. `caller_key` is `t:<x-szl-tenant>`,
else `r:<x-request-id>` (else a fresh uuid). The shared operator bearer token is not used as a
caller key. The salt is minted with the `plan_id` and only changes with `rotate_plan_id()`.
Raising the weight only moves keys stable -> canary.

## Rollback latch
`rollback()` sets weight 0 and records `latched_by`, `reason`, `latched_at` (the first reason
is kept). While latched, `set_route()` / `set_canary_weight()` raise `LatchedError`.
`reset_latch()` refuses automated actors (`auto`, `router_control`, `router_control.promotion`,
`controller`, ...) and leaves weight at 0 until a human sets it.

## Shadow
Off by default in `PlanPublisher.set_route()`, in the plan and in `config.example.yaml`.
When on, the mirror is a daemon thread, bounded to 8 in flight, drops beyond that, swallows
errors, discards the response and reports only arm/target/ok/latency. Finished threads are not
retained and only the newest 1,000 records are kept (the counters keep the totals); `join()`
uses one overall timeout.

## Decision rules (promotion controller)
| Check | FAIL (rollback, needs >= 50 canary requests) | PASS (needs >= 500 requests) |
|---|---|---|
| error rate | canary > 2% or > stable + 0.5 pt | otherwise |
| p95 latency | canary > 8,000 ms or > 1.25 x stable | otherwise |
| refusal rate | canary > stable + 3 pt | otherwise |
| held-out delta | canary - stable < -0.01 (>= 50 items) | >= 200 items |
| evidence age | stale (> 900 s) evidence can neither roll back nor promote | <= 900 s |
| stable-arm samples | comparisons (stable + margin, x stable) need >= 50 stable requests to roll back; absolute ceilings do not | >= 500 stable requests (`min_stable_samples_promote`) |
| evidence source | blank or `UNKNOWN` source cannot promote (rollback still allowed) | named source |

Missing, non-finite or under-sampled metrics and refusal rates outside [0, 1] are UNKNOWN.
An UNKNOWN blocks promotion. A fresh, sufficiently sampled canary breach of an absolute
ceiling still rolls back even when the corresponding stable metric or entire arm is missing. Thresholds are
NOT_RUN until baselined. Decision records: canonical JSON, sha256, `prev_sha256` chain,
`signature: "UNSIGNED"`; signing is a separate approved step.

## Rollback
`rollback()` + republish (latched, 100% stable), or delete the published plan (100% stable),
or `SZL_ROLLOUT_KILL=1`. Revert the published plan rather than hot-patching the data plane.
