# Guard gateway (ADR-0018 #8) — scaffold

Separate ingress component in front of `szl-router` and `hatun-mcp`; `router_control` publishes the policy, the gateway only executes.

- Policy is a versioned, content-hashed plan (`plan_id`, `sha`, `issued_at`, `ttl`). Missing, stale, bad hash or malformed (including NaN/Infinity values, an empty or non-string `classifiers` list, and a non-positive or non-numeric timeout) => **bypass** (100% bypass is the rollback). Canary share is clamped to 1% until a named yes.
- Default classifier pin `nvidia/Nemotron-3-Content-Safety` (Nemotron OML + Gemma terms; separate NOTICE lines needed). Llama Guard 3 is off by default.
- Tool calls fail closed in enforce mode (unsafe, unknown, timeout, classifier error => deny). Chat default is abstain; `chat_mode: pass` is explicit config. Shadow never changes the verdict: that includes rate limiting, so a limited request in shadow mode is allowed and recorded (`verdict: rate_limited`, `fail_mode: shadow`), never 429.
- Rate limits (canary traffic only; bypass traffic never touches the gateway and is not limited here): token buckets on operator key and caller IP; 429 + `Retry-After`, never 5xx (enforce mode only). The bucket table is bounded (`max_keys`, default 100000): refilled buckets are pruned, and when the table is still full new keys get 429 instead of evicting live buckets.
- Classifier deadline: each call waits at most `input_timeout_ms` / `output_timeout_ms` (plan values may only tighten the 300 / 400 ms defaults). An overrun, or a saturated worker pool (`max_inflight`, default 32), is recorded as `timeout` and fails closed with no categories; a classifier exception or malformed output is recorded as `classifier_error`. A hung classifier call cannot be killed, so its worker thread is abandoned; the pool bound caps how many can accumulate.
- Every event is an UNSIGNED receipt event hashing the input (no cleartext), with `plan_id` and `arm`. Signing is a separate approved step.

NOT built / NOT_RUN: NeMo Guardrails rails, classifier serving, HTTP proxy layer, latency p95 budget (input p95 150 ms; output 200 ms; only the per-call timeouts 300/400 ms are enforced), Hatun wiring (shadow-only until szl-hatun-mcp-v3 + verify.sh), deploy. Classifier host (`d1a50da9` co-location) is UNKNOWN.
