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
| `SZL_ROUTER_BACKEND` | unset / `laptop` (default) = today's laptop-Ollama routes, unchanged. `salad` = Salad first, laptop Ollama after it as fallback. Any other value = fail closed. |
| `SZL_SALAD_SERVING_BASE_URL` | OpenAI-compatible root of the Salad Container Gateway, `https://<domain>.salad.cloud` or `.../v1`. Must be https. |
| `SZL_SALAD_SERVING_API_KEY` | Sent upstream as `Salad-Api-Key` (Salad Container Gateway auth). |
| `SZL_SALAD_SERVING_MODEL` | The model id the Salad endpoint serves (sent as `model`). |
| `SZL_ROUTER_TOKEN` | Unchanged: chat stays closed (503) until Stephen sets it. |

Behaviour:
- Default: unchanged. Even if the Salad env vars are present, Salad is not used
  unless `SZL_ROUTER_BACKEND=salad`. A direct `salad:<model>` request is refused
  unless Salad is selected.
- `SZL_ROUTER_BACKEND=salad` with URL, key and model set: chat tries Salad
  (`POST {base}/chat/completions`), then falls back to the existing laptop
  routes if Salad fails.
- `SZL_ROUTER_BACKEND=salad` with any of URL/key/model missing, or a non-https
  URL: **fail closed** (502 `router_all_routes_failed`, message says what is
  missing). The laptop fallback is not used, so a misconfiguration is visible.
- Salad is labelled `sovereign: false`, tier `salad-serving`; cost is reported
  as unknown (Salad bills per container-hour, not per token).
- Embeddings are never routed to Salad. If Salad is selected but misconfigured,
  embeddings also fail closed.

Health: `GET /healthz/backends` returns the selection and whether each Salad
env is set (names and booleans only). `GET /healthz/backends?probe=1` also runs
`GET {base}/models` against Salad and needs the router token. The edge guard
does not allowlist `/healthz/backends`, so it is reachable on the laptop only.
