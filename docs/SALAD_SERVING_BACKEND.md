# Salad serving backend for inference.a-11-oy.com (config-selected, draft)

Status: **proposal, not deployed.** Nothing here changes Cloudflare, DNS, the
laptop launcher, or any secret.

## Current request path (as restored 2026-12-03 8:12 AM ET)

```
caller / browser
  -> Cloudflare edge: szl-inference-guard Worker (enforce) + x402 rule 6babfd10
       - public GET/HEAD: /health, /v1/models, /models, /.well-known/*
       - UI paths (/, /index.html, ...): UI_MODE=pass, forwarded
       - paid: POST /v1/completions, /v1/chat/*, /v1/responses -> 402 unless PAYMENT-CONTEXT
       - CORS: set by the guard (Allow-Headers: Content-Type, Payment-Signature,
         Payment-Context, X-PAYMENT; Authorization is NOT listed)
  -> DNS CNAME -> tunnel szl-laptop-mesh (ingress inference.a-11-oy.com -> localhost:8081)
  -> BETTERWITHAGE 127.0.0.1:8081  szl_router.app  (scheduled task SZL-Router)
       - auth: SZL_ROUTER_TOKEN unset -> POST /v1/chat/completions = 503 (closed)
  -> provider box_gpu = http://127.0.0.1:11434/v1  laptop Ollama (llama3.1:8b)
```

The front end: the guard forwards `/` (the old llama.cpp web UI), but
`szl_router` has no `/` route, so the public root answers 404 today. The only
chat UI in this repo is `router_control/static` (a different app,
`router_control.app`), which is not what the laptop runs.

## New: config-selected Salad upstream

| Env (name only) | Meaning |
|---|---|
| `SZL_ROUTER_BACKEND` | unset / `laptop` (default) = today's laptop-Ollama routes, unchanged. `salad` = Salad first, with only the laptop Ollama (`box_gpu`) route as the call-time fallback. Any other value = fail closed. |
| `SZL_SALAD_SERVING_BASE_URL` | OpenAI-compatible Salad Container Gateway base. Accepts `https://host[:port]` or `https://host[:port]/v1`; a bare host is normalized to `/v1`, and trailing slashes are stripped. |
| `SZL_SALAD_SERVING_API_KEY` | Sent upstream as `Salad-Api-Key` (Salad Container Gateway auth). Empty or whitespace-only values count as unset. |
| `SZL_SALAD_SERVING_MODEL` | The model id the Salad endpoint serves (sent as `model`) for ordinary logical-model requests. |
| `SZL_SALAD_SERVING_AUTH_SCHEME` | Unset or `salad-api-key` (default) sends the key as `Salad-Api-Key`, unchanged. `bearer` sends `Authorization: Bearer <key>` instead, for a llama.cpp server whose Salad gateway auth is off. Any other value fails closed before any upstream call. |
| `SZL_ROUTER_TOKEN` | Unchanged: chat stays closed (503) until Stephen sets it. |

### Base-URL contract

Chat and the health probe use exactly the same normalized base URL:

- `https://salad-serving.example.salad.cloud` and the same value with trailing
  slashes become `https://salad-serving.example.salad.cloud/v1`.
- `https://salad-serving.example.salad.cloud/v1` and `/v1/` become the same
  `/v1` base, without a trailing slash.
- Only an empty path or `/v1` is accepted. Other paths, queries, and fragments
  are configuration errors.
- HTTPS and a valid hostname are required. Invalid or out-of-range ports,
  malformed IPv6/bracket syntax, and other malformed URLs are configuration
  errors, not call-time upstream failures.
- Userinfo is forbidden: `https://user@host`, `https://user:password@host`, and
  similar forms are rejected so credentials cannot leak into URLs, logs, or
  provenance.

Consequently, chat uses `POST {normalized_base}/chat/completions`, and the
read-only probe uses `GET {normalized_base}/models`.

### Selection, failure, and fallback behaviour

- Default: unchanged. Even if the Salad env vars are present, Salad is not used
  unless `SZL_ROUTER_BACKEND=salad`.
- `SZL_ROUTER_BACKEND=salad` with a valid URL, nonblank key, and model set: chat
  tries Salad first. If that upstream attempt fails at call time, the router
  tries only the logical model's `box_gpu` laptop-Ollama route, when that route
  exists. Other grid or paid providers in the logical model are **not**
  implicit Salad fallbacks.
- A direct `salad:<model>` request is refused unless Salad is selected. When
  Salad is selected and its normal URL/key/model configuration is valid, the
  override keeps `<model>` as the upstream model and creates **one Salad route
  only**. It has **no laptop, grid, paid, or other fallback**; a Salad failure
  fails the request.
- `SZL_ROUTER_BACKEND=salad` with any of URL/key/model missing, an empty or
  whitespace-only key, a non-HTTPS URL, embedded userinfo, an unsupported path,
  or a malformed hostname/port/URL: **fail closed before any upstream is
  contacted**. The HTTP result is 502 `router_all_routes_failed`, and the
  message identifies the configuration problem. The laptop fallback is not
  used for configuration errors, so misconfiguration remains visible.
- Salad is labelled `sovereign: false`, tier `salad-serving`; cost is reported
  as unknown (Salad bills per container-hour, not per token).
- Embeddings are never routed to Salad. If Salad is selected but misconfigured,
  embeddings also fail closed.

Health: `GET /healthz/backends` returns the selection and whether each Salad
env is set (names and booleans only). Empty/whitespace keys and malformed URLs
make the Salad configuration not configured. `GET /healthz/backends?probe=1`
also runs `GET {normalized_base}/models` against Salad and needs the router
token. The probe makes no network call when configuration is missing or
invalid. The edge guard does not allowlist `/healthz/backends`, so it is
reachable on the laptop only.
