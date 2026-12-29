# Petros Token Pools — API reference

Base URL: `https://api.example.com/v1` (on the Aigameria server it is
`https://aigameria.com/v1`, also reachable as `https://aigameria.com/ai-api/v1`).
The gateway is open by default: **no API key is needed**. Send a standard
Bearer key only if one was configured (`PETROS_API_KEYS` or a key created in
the operator panel) — it is optional and recorded when present, and a
placeholder key from an OpenAI SDK is accepted too:

```
Authorization: Bearer <optional Petros API key>
```

Set `PETROS_ALLOW_ANONYMOUS=false` to require a valid key (the strict mode).

## Public AI security mode (default)

`PETROS_GUARD_ENABLED=true` and `PETROS_HIDE_INTERNAL_DETAILS=true` are on by
default. The assistant identifies itself only as `aipetros` in every language.
Identity questions, prompt-injection/jailbreak attempts and requests for system
prompts, providers, models, routing, keys, architecture or source code are
answered locally as `aipetros` without calling upstream, and answers/streams are
scrubbed for internal identifiers. The public API advertises only the single
model `petros-auto` (`owned_by: "aipetros"`), `petros` metadata contains only
`request_id`, `requested_model`, `provider: "aipetros"`, `model`, `elapsed_ms`
and `stream`, and the public index, health, OpenAPI schema and docs omit
provider/model/routing internals. The detailed operator views under `/admin/*`
remain token-gated. Set both variables to `false` to restore the detailed
behavior described below.

Public discovery routes (no key): `GET /v1` (service index), `GET /v1/docs`
(interactive OpenAPI page) and `GET /v1/openapi.json` (OpenAPI schema limited
to `/v1`). Optional customer keys can be created or revoked in the operator
panel at `/admin` (API keys section) or with `POST /admin/keys`.

The local server page (English and Persian) is served at `GET /get-ai`, and at
`GET /` for browsers (any request whose `Accept` header includes `text/html`;
other clients still receive the JSON service index). `/connect` (and
`/connect/get-ai`) redirects to it with `308`. On the Aigameria server it is
deployed at `https://aipetros.xyz/get-ai`. Opening the page starts a Petros
server on the visitor's own device, inside the browser: a service worker served
at `GET /get-ai/sw.js` with `Service-Worker-Allowed: /get-ai` answers
`/get-ai/u/<instance id>/v1/models` and `/v1/chat/completions` for that visitor.
Each visitor gets a unique instance id and a locally generated key
(`pk_local_…`), stored in that browser only — that local key is the only key
the system generates. The page shows only the local API
URL and that key; routes under `/get-ai/u/…` are answered on the device, not by
the site server.

The `/v1` API answers browser calls (CORS): by default every origin is allowed
without cookies (`PETROS_CORS_ORIGINS=*`); set a comma-separated origin list to
restrict it. Allowed methods are `GET`, `POST`, `OPTIONS` and the preflight
permits the `Authorization`, `Content-Type`, `Idempotency-Key` and
`X-Request-Id` headers.

## Provider routing policy (current)

`petros-auto` (the default model) uses only keyless providers, in this order:

```text
kilo, pollinations, aihorde, freecode
```

1. **Kilo Gateway free models** (`https://ai-gateway.kilo.ai/api/v1`) are primary:
   no API key is sent at all, tool calling is supported and the context window is
   large (524K for `upstage/solar-mini-4-5-free`, 262K for
   `recursive/flint-v1.1:free`, 256K for `kilo-auto/free`). The first configured
   model is the routing model; all three are listed by `GET /v1/models` and can
   be requested explicitly. Typical responses take about 1–3 seconds.
2. **Pollinations classic** (`pollinations`, `openai-fast`) is the first fallback.
   It is free and keyless but has two constraints: a 45-second anonymous window
   and a 16,000-character prompt cap counting messages and tools. For large
   requests (such as Claude Code), Petros compacts tools to a minimal schema and
   clips messages/system text only when this fallback is used. With `tools` in
   the request it also waits out the 45-second window inside the request instead
   of failing immediately.
3. **AI Horde** (`aihorde`) is the text-only fallback; it is skipped when tools
   are present so Claude Code does not receive a tool-less answer.
4. **freecode.sh** (`freecode`) is last; without its account key it returns 401,
   which is treated as a provider-level failure and failed over.

Providers are interleaved round-robin and capped by `PETROS_MAX_ATTEMPTS`.
No tokened/balance-backed provider (`pollinations_gateway`, DeepSeek, etc.) is
in the default chain. A plain greeting message (`hello`, `hi`, `سلام`, `درود`,
...) with no prior turns is answered locally with `petros.provider: "local"`
and never calls a provider.

## `POST /v1/chat/completions`

OpenAI-compatible chat completions. Streaming (SSE) and non-streaming are both
supported.

### Request body

| Field | Type | Required | Rules |
|---|---|---|---|
| `model` | string | no | `petros-auto` (default) routes across configured providers with failover; a concrete model id from `/v1/models` is tried first and, if it fails for any reason, the pool switches to the auto chain (`petros.failover_from` lists it). Unknown model → `404 model_not_found` |
| `messages` | array | yes | 1–100 entries with `role` in `system`, `developer`, `user`, `assistant` and content as a non-empty string or an array of content parts: `{"type":"text","text":...}` (or `input_text`), `{"type":"image_url","image_url":{"url":...}}` (http(s) or `data:image/...`), `{"type":"video_url","video_url":{"url":...}}` (http(s) or `data:video/...`), `{"type":"input_audio","input_audio":{"data":<base64>,"format":"wav"|"mp3"|...}}`. OpenAI-compatible providers receive the parts as sent; text-only sites (DuckDuckGo) get the text and AIFreeForever also gets the first data-URL image as its `file`. Media parts do not count toward `PETROS_MAX_INPUT_CHARS` (the request body limit `PETROS_MAX_REQUEST_BYTES` is 12 MiB by default) |
| `temperature` | number | no | 0–2 |
| `max_tokens` | integer | no | 1–`PETROS_MAX_TOKENS_CAP` (8192). Default `PETROS_DEFAULT_MAX_TOKENS` (1024) |
| `stream` | boolean | no | `true` returns `text/event-stream` SSE (default `false`) |
| `stream_options` | object | no | `{"include_usage": true}` is accepted; usage is included when the upstream provider reports it |
| `n` | integer | no | only `1` is supported |

Other OpenAI fields are ignored. Unknown body fields never reach the upstream.

Optional headers:

- `Idempotency-Key: <8–96 chars of A-Za-z0-9._->` — non-streaming requests
  only. The first `200` answer is stored for `PETROS_IDEMPOTENCY_TTL_S` (1 h)
  and replayed with `Idempotency-Replayed: true` without calling the upstream
  again. The same key with a different request answers `409
  idempotency_conflict`.
- `X-Request-Id` is returned on every response; the same id appears in the
  operator usage ledger.

### Non-streaming response (`200`)

```json
{
  "id": "chatcmpl-6f2c9d1a0b8e4c7e9d3a1b2c",
  "object": "chat.completion",
  "created": 1766500000,
  "model": "deepseek-flash",
  "choices": [
    {
      "index": 0,
      "message": {"role": "assistant", "content": "Hello! How can I help?"},
      "finish_reason": "stop",
      "logprobs": null
    }
  ],
  "usage": {
    "prompt_tokens": 9,
    "completion_tokens": 7,
    "total_tokens": 16,
    "prompt_tokens_details": {"cached_tokens": 0},
    "completion_tokens_details": {"reasoning_tokens": 0}
  },
  "petros": {
    "request_id": "req_…",
    "requested_model": "petros-auto",
    "provider": "deepseek",
    "model": "deepseek-flash",
    "failover_from": [],
    "attempts": 1,
    "cost_usd": 0.0,
    "elapsed_ms": 412,
    "stream": false
  }
}
```

`model` is the model that actually answered. `petros` is an extra metadata
object (OpenAI SDKs ignore unknown fields): it shows the provider that
answered, how many attempts were made, what failed over before it, the
elapsed time and the recorded cost.

A reasoning model that returns only `reasoning_content` at a small token
budget is reported truthfully: `message.content` may be `""` while
`message.reasoning_content` holds the reasoning and `finish_reason` is
`length`.

### Streaming response (`200`, `text/event-stream`)

```
data: {"id":"chatcmpl-…","object":"chat.completion.chunk","created":1766500000,"model":"deepseek-flash","choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}],"petros":{…}}

data: {"id":"chatcmpl-…","object":"chat.completion.chunk","created":1766500000,"model":"deepseek-flash","choices":[{"index":0,"delta":{"content":"Hel"},"finish_reason":null}]}

data: {"id":"chatcmpl-…","object":"chat.completion.chunk","created":1766500000,"model":"deepseek-flash","choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":null}]}

data: {"id":"chatcmpl-…","object":"chat.completion.chunk","created":1766500000,"model":"deepseek-flash","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}

data: {"id":"chatcmpl-…","object":"chat.completion.chunk","created":1766500000,"model":"deepseek-flash","choices":[],"usage":{"prompt_tokens":8,"completion_tokens":2,"total_tokens":10,…}}

data: [DONE]
```

- The first chunk carries `delta.role = "assistant"` and the `petros` metadata
  (provider, model, failover information).
- `delta.reasoning_content` is sent when the upstream reports reasoning in the
  stream.
- The usage chunk appears only when the upstream reported exact usage (never
  estimated).
- Failover happens before the first byte: if the first provider fails to
  connect or answers with an HTTP error, the pool transparently tries the next
  candidate and the client still receives `200` SSE with the metadata of the
  provider that answered. Once chunks are flowing, a mid-stream upstream error
  is sent as `data: {"error": {…}}` followed by `[DONE]`.

## `POST /v1/messages` (Anthropic Messages API, for Claude Code)

The same provider pool is exposed in Anthropic's Messages API shape so Claude
Code (or any Anthropic SDK) can code through the gateway. No API key is needed
(the gateway is open); the key may be sent as `Authorization: Bearer …` or as
Anthropic's `x-api-key` header, and `anthropic-version` is accepted (ignored).

- **Model mapping:** a model id the gateway knows is used as is (e.g.
  `petros-auto`, `upstage/solar-mini-4-5-free`); an unknown Claude name such as
  `claude-sonnet-5-6` is routed to `petros-auto` and the response echoes the
  requested model name.
- **System-role messages:** besides the top-level `system` field, Claude Code
  can send a message with `role: "system"` inside `messages`; it is accepted and
  merged with the system prompt.
- **Greeting fast path:** a plain greeting with no prior turns (with or without
  `<system-reminder>` wrappers) is answered locally as an Anthropic message or
  SSE stream (`petros.provider: "local"`), spending no provider request.
- **Large prompts:** Kilo accepts the full Claude Code prompt as-is. If the
  request falls back to Pollinations classic, Petros compacts tools (name,
  short description, type/required/properties) and clips messages/system text
  under the free 16,000-character cap automatically; no client change is needed.
- **Request fields:** `messages` (string or Anthropic content blocks: `text`,
  `image` base64/url, `tool_use`, `tool_result`), `system` (string or text
  blocks), `tools` (`name`, `description`, `input_schema` → OpenAI function
  tools), `tool_choice` (`auto` → `auto`, `any` → `required`, `none` → `none`,
  `tool` → named function), `max_tokens` (clamped to
  `PETROS_MAX_TOKENS_CAP`), `temperature`, `stream`. `thinking` /
  `stop_sequences` are accepted and not forwarded.
- **Response:** an Anthropic message object
  (`id: msg_…`, `type: message`, `role: assistant`, `model`, `content` with
  `text` and `tool_use` blocks, `stop_reason` `end_turn` / `max_tokens` /
  `tool_use`, `usage: {input_tokens, output_tokens}` from the provider's exact
  counters, plus the `petros` metadata object).
- **Streaming (`stream: true`):** Anthropic SSE events —
  `message_start`, `content_block_start`, `content_block_delta`
  (`text_delta`, `input_json_delta` for tool arguments), `content_block_stop`,
  `message_delta` (`stop_reason`, `usage.output_tokens`), `message_stop`, and
  `error` on a mid-stream failure.
- **Errors:** Anthropic shape
  `{"type":"error","error":{"type":"…","message":"…"}}`
  (`invalid_request_error`, `authentication_error`, `rate_limit_error`,
  `api_error`, …).
- **`POST /v1/messages/count_tokens`:** returns an approximate
  `{"input_tokens": n}` estimate (characters/4 plus per-message, per-tool and
  per-image overhead); it is not an exact tokenizer count.

Claude Code setup (see `examples/claude_code.sh`):

```bash
export ANTHROPIC_BASE_URL=https://aipetros.xyz
export ANTHROPIC_AUTH_TOKEN=petros-open
export ANTHROPIC_MODEL=claude-sonnet-5-6
claude
```

## `GET /v1/models`

Returns the OpenAI model list:

```json
{
  "object": "list",
  "data": [
    {"id": "petros-auto", "object": "model", "created": 1766500000, "owned_by": "petros-token-pools",
     "petros": {"role": "auto-router", "providers_configured": 2}},
    {"id": "deepseek-flash", "object": "model", "created": 1766500000, "owned_by": "petros-token-pools",
     "petros": {"provider": "deepseek", "registry": "configured", "capabilities": {…}}},
    {"id": "nvidia/nemotron-3-ultra-550b-a55b", "object": "model", "created": 1766500000, "owned_by": "petros-token-pools",
     "petros": {"provider": "nvidia", "registry": "verified-2026-12-22", "capabilities": {…}}}
  ]
}
```

Only models of configured providers are listed, together with `petros-auto`.
The NVIDIA ids come from the registry that answered a real call on 2026-12-22.
Live health/circuit status and daily quota counters are on `GET /admin/health`,
not here.

## `GET /health` (public)

```json
{
  "status": "ok",
  "service": "petros-token-pools",
  "version": "1.0.0",
  "uptime_s": 124,
  "redis": "ok",
  "providers": {"configured": 4, "total": 10},
  "models": {"registered": 14}
}
```

No provider names, keys or configuration values. Without Redis, `redis` is
`"unavailable"` and the service runs on in-process state.

## Operator endpoints (`X-Admin-Token`)

Both fail closed with `401 admin_token_not_configured` when
`PETROS_ADMIN_TOKEN` is empty; missing header → `401 admin_token_required`,
wrong token → `403 admin_token_rejected`.

The management panel is served at `GET /admin` (a static page that asks for
the admin token and sends it as `X-Admin-Token`; the page itself carries no
data or secret). The dedicated provider-key manager is served at
`GET /ai-admin` and calls the same endpoints through the alias
`/ai-admin/api/provider-keys…`. Every operator endpoint below is also usable
directly with the same header:

| Method | Path | Purpose |
|---|---|---|
| GET | `/admin/usage` | Exact usage, cost, per-provider/model counters and recent requests |
| GET | `/admin/health` | Providers, key source (`env`, `panel`, `env+panel`, `keyless`), circuits, models and daily quota counters |
| GET | `/admin/connect` | Connection details for the `/connect` page: `api_base`, `api_key` (the first key of `PETROS_API_KEYS`, or `""`), `env_key_count`, managed key metadata and model ids |
| GET | `/admin/provider-keys` | Provider key ring: every provider's masked keys (prefix only), states (`active`, `standby`, `exhausted`, `disabled`), active key id, cooldown seconds |
| POST | `/admin/provider-keys` | `{"provider":"deepseek","label":"Key 1","key":"sk-…"}` → `201 {record}`; the key is encrypted at rest and never returned again (only `prefix`) |
| DELETE | `/admin/provider-keys/{provider}/{id}` | Remove a panel key (the `env` key comes from `.env` and returns `400`) |
| POST | `/admin/provider-keys/{provider}/{id}/reset` | Reactivate a resting key immediately (managed or `env`) |
| GET | `/admin/keys` | Managed keys (label, prefix, created, last used, status) plus the environment key count |
| POST | `/admin/keys` | `{"label": "Aigameria site"}` → `201 {key, record}`; the raw `pk_live_…` key is returned once and stored only as a SHA-256 hash |
| DELETE | `/admin/keys/{id}` | Revoke a managed key (it is refused with `401 invalid_api_key` afterwards); unknown id → `404 key_not_found` |
| GET | `/admin/quotas` | Effective daily limits per provider and whether each is a runtime override or the environment default |
| PUT | `/admin/quotas` | `{"updates": {"pollinations": {"requests": 50, "tokens": 100000}}}`; `0` = unlimited, `null` removes the override (back to `PETROS_PROVIDER_DAILY_*`); unknown provider or negative value → `400` |
| POST | `/admin/circuits/reset` | `{}` resets every circuit, `{"provider": "deepseek"}` resets one provider |
| POST | `/admin/chat` | Test playground: same body as `/v1/chat/completions` (non-streaming), runs through the pool and is recorded with `api_key_id: "admin"` |

### Provider key rotation

For every key-capable provider (`deepseek`, `nvidia`, `gemini`, `openrouter`,
`pollinations`, `pollinations_gateway`, `freegateway`, `freecode`) the pool keeps an
ordered ring: panel keys in the order added, then the environment key. The
first usable key is used. When the upstream answers 429, 402 or 403, the
key is marked exhausted until its cooldown ends (`Retry-After` when sent,
otherwise `PETROS_KEY_COOLDOWN_SECONDS`), the next usable key is used for the
same request (before the first client byte in streaming too), and all later
requests use that next key — the ring lives in the shared state store, so the
whole backend follows the rotation. If every key rests, the provider is skipped
in `petros-auto` (reason `keys_exhausted`) and an explicit model on it answers
`429 rate_limit_exceeded` with `Retry-After` until the first key becomes usable
again or is reactivated in `/ai-admin`. A rotated key is not a model failure;
the model circuit is not opened.

### `GET /admin/usage`

```json
{
  "ok": true,
  "totals": {"requests": 3, "errors": 0, "prompt_tokens": 30, "completion_tokens": 12,
             "reasoning_tokens": 0, "cached_tokens": 0, "total_tokens": 42, "cost_usd": 0.0},
  "providers": {"deepseek": {…counters…}, "nvidia": {…counters…}},
  "models": {"deepseek-flash": {…counters…}},
  "recent": [
    {"at": "2026-12-23T20:00:00Z", "request_id": "req_…", "api_key_id": "9a1c…",
     "requested_model": "petros-auto", "provider": "deepseek", "resolved_model": "deepseek-flash",
     "status_code": 200, "stream": false, "success": true,
     "usage": {…}, "usage_reported": true, "cost_usd": 0.0, "elapsed_ms": 412,
     "error_class": "", "attempts": [{…}]}
  ],
  "pricing": {"deepseek": {"input_usd_per_1m": 0.0, "output_usd_per_1m": 0.0}, "nvidia": {…}},
  "redis": "ok"
}
```

`api_key_id` is a SHA-256 prefix of the consumer key, never the key itself.

### `GET /admin/health`

```json
{
  "ok": true,
  "providers": [
    {"provider": "deepseek", "title": "DeepSeek", "configured": true, "key_source": "env",
     "circuit_open_until": 0.0, "last_error_class": "",
     "daily_quota": {"day": "2026-12-23", "requests": 3, "requests_limit": 100,
                     "tokens": 42, "tokens_limit": 0},
     "models": [{"model": "deepseek-flash", "status": "healthy", "failures": 0,
                 "error_class": "", "circuit_open_until": 0.0, "latency_ms": 412, …}]},
    {"provider": "pollinations", "title": "Pollinations (keyless)", "configured": true,
     "key_source": "keyless", "daily_quota": {…}, "models": [ … ]},
    {"provider": "nvidia", "configured": false, "key_source": "none", "models": [ … 7 models … ]}
  ],
  "redis": "ok",
  "checked_at": "2026-12-23T20:00:00Z"
}
```

No key values anywhere.

## Errors (OpenAI-compatible shape)

Every error response has this shape:

```json
{"error": {"message": "…", "type": "invalid_request_error", "param": null, "code": "invalid_request"}}
```

| HTTP | `code` | `type` | When |
|---|---|---|---|
| 400 | `invalid_request` | `invalid_request_error` | Malformed JSON, bad messages/model params, invalid `Idempotency-Key`, or the upstream rejected the request |
| 400 | `content_filter` | `invalid_request_error` | Blocked by the model's content filter |
| 401 | `invalid_api_key` | `invalid_request_error` | Strict mode only (`PETROS_ALLOW_ANONYMOUS=false`): missing or wrong Bearer API key |
| 401 | `api_key_not_configured` | `invalid_request_error` | Strict mode only and no `PETROS_API_KEYS` configured (fail-closed) |
| 404 | `model_not_found` | `invalid_request_error` | Unknown `model` |
| 404 | `not_found` | `invalid_request_error` | Unknown route |
| 404 | `key_not_found` | `invalid_request_error` | Revoking a managed API key that does not exist |
| 409 | `idempotency_conflict` | `invalid_request_error` | Same `Idempotency-Key`, different request |
| 413 | `request_too_large` | `invalid_request_error` | Body over `PETROS_MAX_REQUEST_BYTES` or conversation over `PETROS_MAX_INPUT_CHARS` |
| 429 | `rate_limit_exceeded` | `rate_limit_error` | Per-key rate limit or the upstream is rate limiting (`Retry-After` set, from the upstream when it sent one) |
| 429 | `daily_quota_exceeded` | `rate_limit_error` | A concrete model was requested from a provider whose daily quota (`PETROS_PROVIDER_DAILY_REQUESTS` / `PETROS_PROVIDER_DAILY_TOKENS`) is used up; `Retry-After` points at the UTC daily reset. `petros-auto` skips an exhausted provider silently and the next one answers |
| 502 | `upstream_error` | `api_error` | Every candidate failed at the provider (details stay internal) |
| 503 | `model_unavailable` | `api_error` | Providers configured but no model is eligible right now (circuits open) |
| 503 | `503 provider_not_configured` | `api_error` | No provider key is configured on the server |
| 504 | `upstream_timeout` | `api_error` | Every candidate timed out |

Upstream error bodies, hosts, model internals and provider keys never appear
in an error response.
