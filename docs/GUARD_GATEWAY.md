# Guard gateway (ADR-0018 #8) — scaffold

Separate ingress component in front of `szl-router` and `hatun-mcp`; `router_control` publishes the policy, the gateway only executes.

- Policy is a versioned, content-hashed plan (`plan_id`, `sha`, `issued_at`, `ttl`). Missing, stale, bad hash or malformed => **bypass** (100% bypass is the rollback). Canary share is clamped to 1% until a named yes.
- Default classifier pin `nvidia/Nemotron-3-Content-Safety` (Nemotron OML + Gemma terms; separate NOTICE lines needed). Llama Guard 3 is off by default.
- Tool calls fail closed in enforce mode (unsafe, unknown, timeout, classifier error => deny). Chat default is abstain; `chat_mode: pass` is explicit config. Shadow never changes the verdict.
- Rate limits: token buckets on operator key and caller IP; 429 + `Retry-After`, never 5xx.
- Every event is an UNSIGNED receipt event hashing the input (no cleartext), with `plan_id` and `arm`. Signing is a separate approved step.

NOT built / NOT_RUN: NeMo Guardrails rails, classifier serving, HTTP proxy layer, latency budget (input p95 150 ms / timeout 300 ms; output 200/400), Hatun wiring (shadow-only until szl-hatun-mcp-v3 + verify.sh), deploy. Classifier host (`d1a50da9` co-location) is UNKNOWN.
