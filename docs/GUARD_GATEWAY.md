# ADR-0018 ingress guard (item 8)

**Off by default.** This source-only Python package makes decisions for an
injected classifier. Neither router imports it. It adds no wheel entry, listener,
publisher, model, network request, payment check or deployment. The rollout plan
in item 3 and the Cloudflare payment guard are separate.

## Policy and rollback

The design assigns publication to `router_control`. Pass the published mapping
through `load_policy` and give the resulting snapshot to `GuardGateway`.
The required fields are a nonblank `plan_id`, Unix time `issued_at`, positive
`ttl` in seconds and `sha`. Compute the SHA-256 hex digest over every field
except `sha` with Python JSON sorted keys, compact separators, ASCII escaping
and non-finite values forbidden. This checks integrity only. A trusted publisher
and authenticated plan delivery remain prerequisites for any integration.

Missing, malformed, future, stale and mismatched plans bypass. The interval
`issued_at <= now < issued_at + ttl` is checked at load and again at each
request before touching buckets or the classifier. Expiry uses wall time.
Refill and elapsed durations use monotonic time. The default mode is `bypass`
and the default share is zero. Either setting rolls back all guard decisions.
Sticky sampling by plan ID and key caps `canary_pct` at 1 percent.
No traffic is connected here.

## Canary decisions

| Observation | Enforced tool call | Enforced chat | Shadow |
| --- | --- | --- | --- |
| Safe | Allow | Allow | Allow |
| Unsafe, malformed, error or timeout | Deny (403) | Abstain by default | Allow |
| Limited | 429 with retry delay | 429 with retry delay | Record and allow (200) |

Only explicit `chat_mode: pass` allows failed chat checks. Shadow records
the observation without changing the response or attaching a retry delay.
The injected classifier must return exactly `verdict` (`safe` or `unsafe`)
and `categories` (a list of nonblank strings, empty for safe). Invalid results
produce `classifier_error` with no categories. The first configured classifier
ID is metadata. The default NVIDIA Nemotron-3-Content-Safety identifier implies
no loading or license clearance. NOTICE review remains outstanding. Llama Guard
is off by default.

Plans can tighten the 300 ms input and 400 ms output deadlines. Late results
are discarded. Saturation and deadline expiry produce `timeout`. A running
call retains its slot until it returns (default 32 per instance). Call
`close()` on retirement. Threads cannot terminate a hung classifier and it
can delay interpreter shutdown. No latency targets have been measured.

Each instance limits by operator and caller IP together (60 per minute,
burst 20 by default). One lock covers refill, pruning, capacity checks and
both debits. A refusal consumes neither token. `Decision.retry_after` gives
whole seconds rounded up for the longest outstanding wait, including space
for new keys. The table holds at most 100,000 keys by default and only
fully refilled entries expire. Limits are process-local and reset with a
new limiter. No HTTP header is emitted by this library.

Decisions contain an **UNSIGNED** event with the input SHA-256, arm, plan,
rail, classifier metadata, verdict and timing. Keep category labels free of
request content. The event provides no attestation or authority to deploy.
Hatun wiring remains outside this change and subject to its shadow-only
restriction pending szl-hatun-mcp-v3 and verify.sh.

The offline regression suite in `tests/test_guard_gateway.py` uses synthetic
policies, injected clocks and stub classifiers. The dependency contract scans
the source package while the router release import list stays unchanged.
