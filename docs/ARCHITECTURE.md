# Architecture

```
client (OpenAI SDK / fetch / curl)
      │  Authorization: Bearer <Petros API key>
      ▼
FastAPI app (app/main.py)
  ├─ request size limit middleware
  ├─ optional Bearer API-key auth (open by default; hmac.compare_digest)
  ├─ per-key rate limit (StateStore.incr)
  ├─ body validation → normalized messages / model / temperature / max_tokens
  ├─ optional Idempotency-Key replay (non-streaming)
  ├─ ProviderPool (app/pool.py)
  │    ├─ plan: auto chain (router chain with model failover → provider order → daily quota → routes → eligible circuits) or named model first with the auto chain as failover
  │    ├─ OpenAICompatibleProvider.complete / .stream (app/providers.py, incl. keyless free sites)
  │    ├─ failover before the first client byte; SSE chunk relay
  │    ├─ DailyQuota: per-provider UTC-day request/token counters in the state store
  │    ├─ HealthTracker: per-model status, failures, circuit_open_until
  │    └─ UsageLedger: exact tokens, cost, per provider/model, recent requests
  ├─ SSE or JSON response (OpenAI shapes + petros metadata)
  └─ one sanitized log line per request (never a key or message text)
      │
      ▼
StateStore (app/store.py): Redis when PETROS_REDIS_URL is set (usage,
health/circuits, rate windows, idempotency, daily quota counters and runtime
limit overrides, managed API key hashes; no expiry on ledger/health keys),
otherwise in-process memory
```

## Components

| Component | File | Responsibility |
|---|---|---|
| API layer | `app/main.py` | OpenAI-compatible routes, auth (environment + managed keys), admin gate, validation (text and media content parts), idempotency, SSE response wrapping, error handlers, operator endpoints and `/admin` panel shell |
| Provider pool | `app/pool.py` | Candidate planning, daily quotas (with runtime overrides), failover, streaming hub, circuit breaker (with reset), usage/cost ledger, operator views |
| Providers | `app/providers.py` | OpenAI-compatible HTTP client (non-stream + SSE parser), keyed and keyless provider subclasses (DeepSeek, NVIDIA, Gemini, OpenRouter, Pollinations classic/gateway, DuckDuckGo, AIFreeForever, AI Horde, free gateway), verified NVIDIA registry, exact usage parsing, failure classification, secret redaction |
| Managed keys | `app/keys.py` | Operator-created API keys (SHA-256 hashes in the state store), labels, revocation, last-used timestamps |
| Panel UI | `app/admin.html` | Single-file management panel (overview, providers/quotas, keys, usage, playground); no build step, no external assets |
| State | `app/store.py` | Redis JSON/counter storage with TTL support and memory fallback |
| Config | `app/config.py` | `PETROS_*` settings |
| Utility | `app/utils.py` | `redact_secrets`, `redact_url`, timestamps |

## Request lifecycle (non-streaming)

1. Auth (Bearer API key) and body size/JSON validation.
2. Per-key per-minute rate limit.
3. `Idempotency-Key` (optional): replay a stored `200` answer or return `409`
   on a different fingerprint.
4. `plan(model)`: `petros-auto` builds the failover chain (skipping providers
   whose daily quota is used up); a concrete model is a single candidate.
5. For each candidate: call the provider (server-side key or keyless site),
   record the provider's daily quota use, classify any failure, update health,
   try the next candidate if it failed (unless the error is a request-side
   error). A success stops the chain.
6. Record exact usage, computed cost, provider/model counters and the audit
   row in the ledger; log one sanitized line.
7. Build the OpenAI response with `usage` and the extra `petros` metadata.

## Streaming

The route starts `pool.stream_chat()`, awaits the first chunk (so a total
failure still returns a proper HTTP status and OpenAI error body), then wraps
the rest in a `StreamingResponse` of `data: {...}\n\n` events ending in
`data: [DONE]`. Failover happens inside the generator only until the first
delta is produced; after that, an upstream error becomes an SSE error event.
Each successful stream records usage (exact when the provider reports it,
`usage_reported: false` otherwise — never estimated).

## Why Redis is optional

Redis is needed for restart persistence only. Without `PETROS_REDIS_URL` the
service keeps everything in memory and `/health` reports
`"redis": "unavailable"`. Compose enables Redis by default, and CI proves that
usage, health/circuits, rate-limit and idempotency state survive both an app
restart and a container recreation when Redis is present.

## What is intentionally not here

No token-issuance product, no per-request credential vending, no user-facing
token pool management, no vault UI. Customers only get an OpenAI-compatible
API with their own Bearer key.
