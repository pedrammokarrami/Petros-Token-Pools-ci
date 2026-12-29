# Petros Token Pools

An independent, OpenAI-compatible **AI API provider**. Send a chat request, get
the model's answer — streaming or not — from a pool of free AI provider
accounts managed securely on the server. The gateway works with no API key at
all: point any OpenAI SDK at the Base URL and go (an optional Petros API key is
accepted when you configure one). Customers never see or hold provider keys.

```
POST https://api.example.com/v1/chat/completions
Authorization: Bearer pk_live_...
Content-Type: application/json

{"model":"petros-auto","messages":[{"role":"user","content":"Hello Petros"}]}
```

Not a token-issuance or token-management system: there is no credential
issuing flow, no per-request token pool product, and no vault UI. A consumer
needs only this API. For browser/frontend integration (CORS, JavaScript fetch,
SSE streaming and SDK setup) see [`FRONTEND.md`](./FRONTEND.md).

## Features

- **OpenAI-compatible API**: `POST /v1/chat/completions` (streaming SSE and
  non-streaming), `GET /v1/models`, system/user/assistant messages, text and
  media content parts (`image_url`, `video_url`, `input_audio` passed through
  to OpenAI-compatible providers), model selection, `temperature`, `max_tokens`,
  exact usage metadata, standard HTTP status codes and OpenAI-shaped error
  bodies. The same pool is also exposed as Anthropic's Messages API at
  `POST /v1/messages` (streaming, tool use, `count_tokens`) for Claude Code.
- **Per-visitor local server page**: `GET /get-ai` (also served at `/` to
  browsers; `/connect` redirects there) is a minimal English/Persian page. On
  every visit it creates that visitor's own local Petros server inside the
  browser (a service worker served at `/get-ai/sw.js`, scope `/get-ai`) with a
  unique instance URL (`/get-ai/u/<id>/v1`) and a locally generated API key
  (`pk_local_…`). It shows only that URL and key, with copy buttons; the API
  calls under the instance URL are answered on the device (OpenAI-compatible
  `/v1/models` and `/v1/chat/completions` with the GrexLabs router and
  Pollinations fallback), never by the site server.
- **AI security guard**: a server-enforced identity and secrecy policy makes the
  assistant always introduce itself as `aipetros`, refuses prompt-injection,
  jailbreak and extraction attempts (English and Persian) before any provider
  call, filters leaked internal identifiers from answers and streams, and hides
  provider/model/routing metadata from public API responses. On by default:
  `PETROS_GUARD_ENABLED=true`, `PETROS_HIDE_INTERNAL_DETAILS=true`.
- **Management panel**: open `/admin` in a browser and sign in with
  `PETROS_ADMIN_TOKEN`. It shows the live dashboard (requests, errors, tokens,
  cost, provider mix and readiness), every provider's circuits, models and
  daily quota bars, the usage ledger (per provider, per model, recent
  requests), a test playground and operator controls: create/revoke API keys
  for each site (stored hashed, shown once), edit daily request/token quotas at
  runtime, close open circuits. All panel data goes through the same
  `X-Admin-Token` endpoints; the page itself holds no data or secret.
- **AI API keys with automatic rotation**: `GET /ai-admin` is a dedicated key
  manager page for provider API keys. Add several keys per provider (stored
  encrypted at rest, only a masked prefix is shown). The pool uses the first
  usable key (panel keys first, then the environment key); when a key hits its
  limit or is refused (HTTP 429/402/403) it rests for its Retry-After (or
  `PETROS_KEY_COOLDOWN_SECONDS`) and the next key takes over immediately for
  the whole backend — the retry happens inside the same request before the
  first client byte, and all later requests use the new active key until the
  resting key becomes usable again.
- **Provider pool** (`app/providers.py`, `app/pool.py`): DeepSeek, NVIDIA,
  Google Gemini and OpenRouter plus keyless free sites and routers (Pollinations
  classic, DuckDuckGo AI Chat, AI Horde, AIFreeForever), the keyed Pollinations
  gateway, the freecode.sh coding API and an optional free OpenAI-compatible
  gateway, all behind one
  interface. Automatic
  provider selection on `petros-auto`, real failover before the first byte,
  per-model circuit breakers with cooldown and recovery (honoring upstream
  `Retry-After`), per-provider daily request/token quotas that skip an
  exhausted free site for the next one, provider timeouts and rate-limit
  handling, and a registry that is extensible without changing the
  architecture (`docs/PROVIDERS.md`). One customer API key can therefore draw
  its daily free answers from several free sites in turn. A named model that
  fails is switched to the auto chain instead of ending the request.
- **No duplicate work on retry**: distinct candidate chain (one call per
  model), optional `Idempotency-Key` replay for non-streaming requests,
  request/response deduplication across retries.
- **Exact usage and cost**: every request records the provider's exact token
  usage, a cost computed from configured rates (defaults 0.0 on free tiers),
  provider/model counters and the last 50 requests. Operator-only views:
  `GET /admin/usage`, `GET /admin/health` (`X-Admin-Token`, fail-closed).
- **Persistence**: with Redis (`PETROS_REDIS_URL`, included in Compose)
  the usage ledger, health/circuit state, rate-limit windows and idempotency
  records survive a service restart and a container redeploy.
- **Security**: provider keys stay in server environment variables and are
  sent only in the upstream `Authorization` header; the `/v1` API is open by
  default (no API key needed — optional Bearer keys are honoured when
  configured, and the only generated key is the browser local server's
  `pk_local_…`); logs and responses never contain keys or message content;
  errors are sanitized.
- **Deployment**: Dockerfile, Docker Compose (API + Redis), Nginx HTTPS/SSE
  reverse-proxy snippet, Linux install guide, health check.

## Quick start (Docker Compose)

```bash
cp .env.example .env
# edit .env: PETROS_ADMIN_TOKEN and optional provider keys (the /v1 API needs no key)
docker compose up -d --build
curl -fsS http://127.0.0.1:8080/health
```

Call it (no API key required; the header is optional):

```bash
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"petros-auto","messages":[{"role":"user","content":"Hello Petros"}]}'
```

Streaming:

```bash
curl -N -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $PETROS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"petros-auto","stream":true,"messages":[{"role":"user","content":"Hello Petros"}]}'
```

## Use it from the standard OpenAI SDKs

Only the Base URL changes; the `api_key` value is a placeholder the SDK requires
(the gateway is open, so any value works unless you configured real keys):

```python
from openai import OpenAI

client = OpenAI(base_url="https://api.example.com/v1", api_key="pk_live_...")
answer = client.chat.completions.create(
    model="petros-auto",
    messages=[{"role": "user", "content": "Hello Petros"}],
)
print(answer.choices[0].message.content)
```

```js
import OpenAI from 'openai';

const client = new OpenAI({ baseURL: 'https://api.example.com/v1', apiKey: 'pk_live_...' });
const answer = await client.chat.completions.create({
  model: 'petros-auto',
  messages: [{ role: 'user', content: 'Hello Petros' }],
});
console.log(answer.choices[0].message.content);
```

Raw `fetch`, cURL and Python `httpx` examples are in
[`examples/`](./examples/).

## Use it with Claude Code (Anthropic Messages API)

The gateway also speaks Anthropic's Messages API at `POST /v1/messages`
(streaming SSE, tool use, `tool_result`, images and `count_tokens`), so Claude
Code can code through this API with no key:

```bash
export ANTHROPIC_BASE_URL=https://aipetros.xyz     # origin, no /v1
export ANTHROPIC_AUTH_TOKEN=petros-open            # any non-empty value (gateway is open)
export ANTHROPIC_MODEL=claude-sonnet-5-6 # known to Claude Code; gateway maps it to petros-auto
claude
```

`[examples/claude_code.sh](./examples/claude_code.sh)` sets these and runs
`claude`. On Ubuntu, `[examples/claude_code_setup.sh](./examples/claude_code_setup.sh)`
does the whole setup in one shot: it writes `~/.claude/settings.json` and the
shell profile exports pointing straight at the gateway (no bridge, no key) and
verifies `/v1/messages` answers. A model name the gateway does not know
(`claude-sonnet-4-5-…`) is routed to `petros-auto`; the response keeps the
requested model name. The key may be sent as `Authorization: Bearer …` or
Anthropic's `x-api-key` header, and `/v1/messages/count_tokens` returns an
input-token estimate.

## Models

`GET /v1/models` returns the OpenAI list with:

- `petros-auto` — automatic routing across every configured provider and its
  models, with failover and daily quota skipping;
- the verified models of the configured providers: the 7 NVIDIA models
  verified by a real call on 2026-12-22 (see `app/providers.py`:
  `nvidia/nemotron-3-ultra-550b-a55b`, `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning`,
  `nvidia/nemotron-3.5-lightning-30b-a3b`, `nvidia/nemotron-3.5-super-vl-120b-a12b`,
  `qwen/qwen4-35b-a3b`, `poolside/laguna-xs-2.1`,
  `thinkingmachines/inkling-2-small`), the configured DeepSeek model
  (`deepseek-flash` by default), the Gemini and OpenRouter models when their
  keys are set, the keyless free sites that are enabled
  (`openai-fast` on Pollinations, `gpt-4o-mini` on DuckDuckGo AI Chat,
  `aihorde-auto` on AI Horde, `gpt-6-3-astra` on AIFreeForever), and the
  keyless freecode.sh coding models (`free`, `muse-ember`, `gpt-astra`,
  `ergo`, `gemini-neon`; `PETROS_FREECODE_API_KEY` is optional).

No provider or model is marked verified without a real call. Live health is
tracked per request and per model (circuit state) and shown only on the
operator endpoint `GET /admin/health`.

## API summary

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/v1` | public | Service index (API base, docs and endpoint links) |
| GET | `/v1/docs` · `/v1/openapi.json` | public | Interactive OpenAPI documentation and schema (only `/v1` routes) |
| POST | `/v1/chat/completions` | optional (open by default) | Chat completion (non-streaming and `stream: true` SSE; text + media parts) |
| POST | `/v1/messages` | optional (open by default) | Anthropic Messages API for Claude Code (streaming SSE, tool use, images) |
| POST | `/v1/messages/count_tokens` | optional (open by default) | Anthropic-style input-token estimate |
| GET | `/v1/models` | optional (open by default) | OpenAI-style model list |
| GET | `/health` | public | Liveness, Redis state, sanitized provider counts |
| GET | `/admin` | public shell (token in page) | Management panel UI |
| GET | `/ai-admin` | public shell (token in page) | Dedicated AI API key manager (add provider keys, see rotation) |
| GET | `/get-ai` | public shell (local server in the browser) | Minimal English/Persian page: starts the visitor's local server and shows its API URL and generated key |
| GET | `/get-ai/sw.js` | public script | The local server service worker (`Service-Worker-Allowed: /get-ai`) |
| GET | `/connect` | public redirect | Redirects (308) to `/get-ai` |
| GET | `/admin/provider-keys` · POST `/admin/provider-keys` · DELETE `/admin/provider-keys/{provider}/{id}` · POST `/admin/provider-keys/{provider}/{id}/reset` | `X-Admin-Token` | Provider key ring (encrypted at rest; alias `/ai-admin/api/provider-keys…`) |
| GET | `/admin/usage` | `X-Admin-Token` | Exact usage, cost and recent requests (operator) |
| GET | `/admin/health` | `X-Admin-Token` | Providers, keys configured, circuits, daily quotas (operator) |
| GET | `/admin/connect` | `X-Admin-Token` | Connection details for the `/connect` page: API key and model ids (operator) |
| GET | `/admin/keys` · POST `/admin/keys` · DELETE `/admin/keys/{id}` | `X-Admin-Token` | Managed site API keys (create/revoke; shown once) |
| GET | `/admin/quotas` · PUT `/admin/quotas` | `X-Admin-Token` | Runtime daily request/token quota overrides |
| POST | `/admin/circuits/reset` | `X-Admin-Token` | Close open circuits (one provider or all) |
| POST | `/admin/chat` | `X-Admin-Token` | Test playground completion through the pool |
| GET | `/` | public | JSON service index (browsers get the `/get-ai` page instead) |

Full request/response shapes, parameters and error codes: [`docs/API.md`](./docs/API.md).

## Configuration

All settings are environment variables (`PETROS_*`); see
[`.env.example`](./.env.example). The essentials:

| Variable | Meaning |
|---|---|
| `PETROS_API_KEYS` | Optional comma-separated Bearer API keys. The gateway is open by default, so no key is required; a listed (or panel-created) key is still accepted and recorded |
| `PETROS_ALLOW_ANONYMOUS` | `true` (default) serves requests without a valid key anonymously (one per-client bucket for rate limit and ledger). `false` = strict mode: a valid key is required and an empty key list answers `401 api_key_not_configured` |
| `PETROS_CORS_ORIGINS` | Browser CORS for the public `/v1` API: `*` (default) or a comma-separated origin list |
| `PETROS_ADMIN_TOKEN` | Operator token for `/admin/*`; empty = fail-closed |
| `PETROS_NVIDIA_API_KEY`, `PETROS_DEEPSEEK_API_KEY`, `PETROS_GEMINI_API_KEY`, `PETROS_OPENROUTER_API_KEY` | Provider keys (server-side only). Empty disables that provider; environment fallbacks `GEMINI_API_KEY` / `OPENROUTER_API_KEY` are also read. More keys for the same provider can be added in `/ai-admin` |
| `PETROS_SECRET_KEY` | Optional encryption secret for provider keys added in `/ai-admin` (empty derives it from `PETROS_ADMIN_TOKEN`; keep it stable) |
| `PETROS_KEY_COOLDOWN_SECONDS` | How long a key that hit its limit rests when the upstream sent no `Retry-After` (default 3600); the next key is used meanwhile |
| `PETROS_PUBLISH_PORT` | Host port Compose publishes on `127.0.0.1` (default 8080; use 8097 on the Aigameria server where 8080 is the coach) |
| `PETROS_POLLINATIONS_ENABLED`, `PETROS_DUCKDUCKGO_ENABLED`, `PETROS_AIHORDE_ENABLED`, `PETROS_AIFREE_ENABLED` | Keyless free sites and routers (no provider key). Pollinations, DuckDuckGo and AI Horde are on by default; AIFreeForever is off by default |
| `PETROS_POLLINATIONS_TOKEN` | Shared Pollinations account token. It enables the full-catalog gateway (`pollinations_gateway`), which may require account balance and is excluded from default auto-routing. When set, the classic `pollinations` route also sends it as a Bearer token; keys added in `/ai-admin` are used by either route before the environment key. The aipetros deployment clears this token and the managed key ring so the default chain uses no provider credentials |
| `PETROS_FREE_GATEWAY_BASE`, `PETROS_FREE_GATEWAY_API_KEY` | Optional free OpenAI-compatible gateway (for example a local router on `http://127.0.0.1:18900/v1`) |
| `PETROS_FREECODE_ENABLED`, `PETROS_FREECODE_API_KEY`, `PETROS_FREECODE_BASE`, `PETROS_FREECODE_MODELS` | freecode.sh through its OpenAI-compatible API (`https://freecode.sh/api/v1`); enabled by default, but the last live probe returned 401 without an account key. Coding requests try it first and fail over; it is not assumed to be usable keylessly. When a request has tools, providers without tool support (AI Horde, DuckDuckGo, AIFreeForever) are skipped so Claude Code gets a retryable error instead of a tool-less reply |
| `PETROS_KILO_ENABLED`, `PETROS_KILO_BASE`, `PETROS_KILO_API_KEY`, `PETROS_KILO_MODELS` | Kilo Gateway public free models (`https://ai-gateway.kilo.ai/api/v1`, default `upstage/solar-mini-4-5-free,recursive/flint-v1.1:free,kilo-auto/free`); no key required, tools and large context, first in the default provider order |
| `PETROS_PROVIDER_DAILY_REQUESTS`, `PETROS_PROVIDER_DAILY_TOKENS` | Per-provider daily limits for the UTC day, `name=count` pairs (for example `pollinations=50,duckduckgo=200`). Exhausted providers are skipped and the next one answers |
| `PETROS_REDIS_URL` | Persistent state; Compose provides a Redis service |
| `PETROS_ROUTER_ENABLED`, `PETROS_ROUTER_BASE`, `PETROS_ROUTER_MODEL`, `PETROS_ROUTER_API_KEY`, `PETROS_ROUTER_TIMEOUT`, `PETROS_ROUTER_MAX_TOKENS`, `PETROS_ROUTER_FALLBACK_MODELS`, `PETROS_ROUTER_CHAIN` | First-model router for `petros-auto`: a keyless GrexLabs model (`https://www.grexlabs.in/api/v1`, default `deepseek/deepseek-v4:free`) is prompted to pick the best eligible Petros model per task before routing. The router is a chain — if a router model fails for any reason the next one is asked (same-base fallback models, freecode.sh first for coding when configured, configured gateways, explicit `PETROS_ROUTER_CHAIN` sources); only when every router model fails does the provider order take over |
| `PETROS_PROVIDER_ORDER` | Auto-routing provider order (default `kilo,pollinations,aihorde,freecode`, which avoids tokened/account-backed providers; add those explicitly to opt in). Models are interleaved round-robin across providers, so every provider's first model is tried before any provider's second model |
| `PETROS_RATE_LIMIT_PER_MINUTE` | Per-API-key rate limit (0 = unlimited) |
| `PETROS_*_USD_PER_1M` | Optional real token rates for the recorded cost (defaults 0.0 = free tier) |

## Deployment

- [docs/DEPLOY.md](./docs/DEPLOY.md) — Linux server install with Docker Compose,
  Nginx HTTPS reverse proxy (streaming-safe), health checks, upgrades, backup
  and recovery.
- `.github/workflows/ci.yml` — offline tests, Redis persistence tests, a real
  Docker deployment smoke test with container recreation, and the live
  provider acceptance job (runs only when repository secrets are set).
- While this repository is private on an account whose GitHub Actions billing
  is blocked, the identical commit is also pushed to the public CI mirror
  <https://github.com/pedrammokarrami/Petros-Token-Pools-ci>, where all jobs
  run. Make this repository public (or fix Actions billing) and CI runs here
  directly.
- Live provider acceptance is honest: with no `NVIDIA_API_KEY` /
  `DEEPSEEK_API_KEY` it reports `[SKIPPED]` and never fabricates a result.

## Repository layout

```
app/
  main.py        FastAPI app, OpenAI-compatible routes, auth, error handlers
  pool.py        routing, failover, streaming hub, circuits, usage ledger, key rotation
  providers.py   OpenAI-compatible + keyless free-site clients, verified NVIDIA registry
  keyring.py     panel-managed provider keys (encrypted at rest) and rotation state
  keys.py        managed customer API keys (hashed)
  admin.html     management panel; ai_admin.html dedicated AI key manager; connect.html bilingual connection page
  store.py       Redis-backed state with in-memory fallback
  config.py      PETROS_* settings
  utils.py       secret redaction helpers
tests/           offline API/streaming/security tests, Redis persistence tests, local stub upstream
scripts/         docker_smoke.py (deployment + restart persistence), live_acceptance.py (real providers)
examples/        curl, Python (OpenAI SDK and httpx), JavaScript
docs/            API, deployment, providers, architecture, security
deploy/nginx/    HTTPS reverse proxy snippet with SSE buffering off
```
