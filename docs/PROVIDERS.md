# Provider pool and adding a new provider

## How providers are selected

- `petros-auto` (default model) builds a candidate chain from
  `PETROS_PROVIDER_ORDER` (default `kilo,pollinations,aihorde,freecode`): each
  configured provider contributes its routing models in its own preference
  order, interleaved round-robin across providers so every provider's first
  model is tried before any provider's second model. Kilo Gateway free models
  are primary (keyless, tool calling, large context, no 45s/16k limit);
  Pollinations classic, AI Horde and freecode.sh are fallbacks. This default
  deliberately avoids tokened/account-backed providers; add those explicitly to
  `PETROS_PROVIDER_ORDER` only when their use is intended. FreeCode may return
  401 without its account credential, in which case the pool continues to the
  next keyless provider and skips the remaining FreeCode models for that
  request. Models whose circuit is open are skipped, and so is any provider
  whose daily quota is used up. The chain is capped at `PETROS_MAX_ATTEMPTS`.
  When the request carries tools, providers that cannot call tools (AI Horde,
  DuckDuckGo, AIFreeForever) are skipped; if no tool-capable provider is
  available the request fails with `503 model_unavailable` and a `Retry-After`
  instead of returning a tool-less answer. For a tool-bearing request,
  Pollinations classic waits out its anonymous 45-second window in place once
  (up to 50 seconds, inside the request timeout) instead of returning the
  `402 FREE_LIMIT` to Claude Code; non-tool requests fall over immediately.
  Pollinations calls are serialized with a lock so concurrent Claude Code
  requests cannot race for the same window, and a tool request still probes a
  tool-capable provider whose circuit is resting instead of answering 503.
- A concrete model id from `GET /v1/models` is attempted first with its own
  provider, even if its circuit is open. If that attempt fails for any reason
  (balance, auth, rate limit, timeout, server error, empty answer) the request
  is **not** lost: the pool switches to the other candidates of the auto chain
  (the same provider order `petros-auto` uses) and the response records the
  original id in `petros.requested_model` and the switched models in
  `petros.failover_from`. Request-side errors (`invalid_request`,
  `content_blocked`) still stop immediately. Unknown model ids are `404
  model_not_found`; a provider whose daily quota is used up answers `429
  daily_quota_exceeded` with a `Retry-After` until the UTC daily reset before
  any upstream call is made.
- Failover is real: a connection error, timeout, HTTP error or classified
  failure moves to the next candidate before any byte is sent to the client.
  Request-side errors (`invalid_request`, `content_blocked`) stop immediately.
- An upstream `Retry-After` header on a `429` sets the rate-limit cooldown
  (capped by `PETROS_UNAVAILABLE_COOLDOWN_SECONDS`) and is returned to the
  client when every candidate is rate-limited. Pollinations' anonymous
  `402 FREE_LIMIT` answer is classified as `rate_limited` (not `balance`) so
  its `Retry-After` seconds are honored instead of opening a one-hour circuit.
- Health is tracked per model (`HealthTracker` in `app/pool.py`):
  - transient failures (`timeout`, `network`, `server_error`,
    `rate_limited`, `generation_failed`, `empty_response`) open the circuit
    for `PETROS_COOLDOWN_SECONDS` × 2^(failures−1), capped at
    `PETROS_UNAVAILABLE_COOLDOWN_SECONDS` (rate limits use
    `PETROS_RATE_LIMIT_COOLDOWN_SECONDS`, or the upstream `Retry-After`);
  - persistent failures (`account_404`, `model_404`, `endpoint_404`,
    `degraded_400`, `safety_503`) and provider-level failures
    (`auth`, `balance`, `forbidden`) open for
    `PETROS_UNAVAILABLE_COOLDOWN_SECONDS`; provider-level failures also open
    the whole provider circuit;
  - after the cooldown the model is eligible again (half-open probe); a
    success resets failures and closes the circuit.

## First-model router and router-model failover

`petros-auto` first asks a keyless GrexLabs free model
(`https://www.grexlabs.in/api/v1`, default model `deepseek/deepseek-v4:free`)
to select the best currently eligible Petros model for the request:

- The router call is the first API call of every `petros-auto` run. It receives
  the allowed models (ids, providers, capabilities and registry notes) plus the
  task signal (latest user text, coding flag, image/video/audio flags, tools and
  tool names) and a strict prompt forcing it to classify the task and choose the
  strongest suitable model — never merely the first listed one — returning only
  `{"model":"<exact id>","reason":"..."}`.
- The selected model is moved to the front of the Petros candidate chain; the
  normal provider order remains as failover if it fails.
- **The router is a chain of models, not one model.** If a router model fails
  for any reason — network error, timeout, HTTP error, rate limit, auth,
  balance, an empty answer or an invalid choice — the next router model is
  asked before anything else. The chain is, in order:
  1. `PETROS_ROUTER_BASE` / `PETROS_ROUTER_MODEL` (GrexLabs primary);
  2. `PETROS_ROUTER_FALLBACK_MODELS` — alternate model ids on the same base;
  3. freecode.sh (`PETROS_FREECODE_BASE`, model `PETROS_FREECODE_MODELS`[0])
     — keyless, so it is always in the chain; for coding tasks this source is
     moved to the front. A source that refuses hard (auth, balance, HTTP error)
     rests for `PETROS_UNAVAILABLE_COOLDOWN_SECONDS` and is skipped meanwhile;
  4. `PETROS_ROUTER_CHAIN` entries, `;`-separated `name=base|model` or
     `name=base|model|KEY_ENV_VAR`;
  5. router sources from the configured providers: the Pollinations gateway
     when `PETROS_POLLINATIONS_TOKEN` is set, Pollinations classic when
     `PETROS_POLLINATIONS_ENABLED=true`, and the free gateway when
     `PETROS_FREE_GATEWAY_BASE` is set.
- Coding tasks are detected from tools or code wording (`TASK_SIGNAL.is_coding`).
  The router prompt tells the routing model to choose a `provider: freecode`
  model for coding when one is listed, and freecode.sh is also the first router
  model tried for those tasks.
- Only when every router model fails does the request fall back to the existing
  provider order. The whole router chain shares two `PETROS_ROUTER_TIMEOUT`
  budgets, so a slow router model never starves the request. The response
  `petros.router` object records the router
  provider/model that answered (or the primary when all failed), selected model,
  reason, elapsed time, fallback flag, error class, `attempts` and the `tried`
  list of every router model that failed with its error class.
- Explicit (non-`petros-auto`) model requests bypass the router and use their
  exact model first; if that model fails, the pool switches to the auto chain.
- Configuration: `PETROS_ROUTER_ENABLED`, `PETROS_ROUTER_BASE`,
  `PETROS_ROUTER_MODEL`, optional `PETROS_ROUTER_API_KEY` (free `:free` models
  are keyless), `PETROS_ROUTER_TIMEOUT`, `PETROS_ROUTER_MAX_TOKENS`,
  `PETROS_ROUTER_FALLBACK_MODELS` and `PETROS_ROUTER_CHAIN`. The browser-side
  local server (`/get-ai/sw.js`) does the same failover between its GrexLabs
  router and Pollinations.

## Provider key ring and automatic rotation

Key-capable providers (`deepseek`, `nvidia`, `gemini`, `openrouter`,
`pollinations`, `pollinations_gateway`, `freegateway`, `freecode`) can hold
several API
keys. Add them from `GET /ai-admin` (or `POST /admin/provider-keys`); they are
encrypted at rest in the state store and listed by masked prefix only. The
environment key (`PETROS_*_API_KEY`) remains the fallback after the panel keys.

- Keys are tried in order; the first usable key answers.
- On `429`, `402` or `403` the key is marked exhausted for its
  `Retry-After` (or `PETROS_KEY_COOLDOWN_SECONDS`) and the pool retries the same
  model with the next key in the same request. Later requests use the new
  active key across every Petros instance (shared state store), so one limited
  key never stalls the backend. (A `401` auth failure is still a provider-level
  error and opens the provider circuit as before.)
- Rotating a key does not open the model circuit. If every key is resting, the
  provider is skipped (`keys_exhausted`) and becomes available again when the
  first key's cooldown ends (or immediately with **Reactivate** in `/ai-admin`).
- `GET /admin/provider-keys` shows each key's state, active id, last used time
  and error class; `/admin/health` shows `key_source` as `env`, `panel`,
  `env+panel` or `keyless`.
- The shared `PETROS_POLLINATIONS_TOKEN` is sent by both the classic
  `pollinations` route and `pollinations_gateway`; managed `pollinations` keys
  also take precedence over the environment token. The aipetros.xyz deployment
  is credential-free by policy: its installer empties the provider environment
  keys, deletes the managed key-ring entry in its dedicated Redis, and verifies
  through `/admin/provider-keys` that no provider has an env or panel key.

## Daily per-provider quotas

Free sites give a limited daily allowance each. `DailyQuota` (`app/pool.py`)
keeps per-provider counters for the current UTC day in the state store (Redis
when configured, otherwise memory):

- `PETROS_PROVIDER_DAILY_REQUESTS` — `name=count` pairs, e.g.
  `pollinations=50,duckduckgo=200,gemini=100`.
- `PETROS_PROVIDER_DAILY_TOKENS` — `name=count` pairs counted from the exact
  `total_tokens` each call reports, e.g. `pollinations=100000`.

Every provider call increments that provider's request counter (and its token
counter when tokens were reported); counters expire after two days and the key
includes the UTC date, so the allowance starts fresh at 00:00 UTC. A provider
whose counter reached a limit is skipped with reason `daily_quota` and the next
configured site in `PETROS_PROVIDER_ORDER` answers — one customer API key can
therefore draw its daily free answers from several sites in turn. Counters are
visible per provider under `daily_quota` in `GET /admin/health`.

## Providers

| Provider | Key | Model | Protocol |
|---|---|---|---|
| `deepseek` | `PETROS_DEEPSEEK_API_KEY` | `PETROS_DEEPSEEK_MODEL` (default `deepseek-flash`) | OpenAI-compatible |
| `nvidia` | `PETROS_NVIDIA_API_KEY` | 7 verified models | OpenAI-compatible |
| `gemini` | `PETROS_GEMINI_API_KEY` / `GEMINI_API_KEY` | `PETROS_GEMINI_MODELS` (`gemini-3.5-flash-lite`) | OpenAI-compatible (`/v1beta/openai`) |
| `openrouter` | `PETROS_OPENROUTER_API_KEY` / `OPENROUTER_API_KEY` | `PETROS_OPENROUTER_MODEL` (default `openrouter/free`) | OpenAI-compatible |
| `pollinations` | none (`PETROS_POLLINATIONS_TOKEN` optional) | `PETROS_POLLINATIONS_MODEL` (default `openai-fast`) | OpenAI-compatible classic `/openai`; sends `private` and `referrer` |
| `pollinations_gateway` | `PETROS_POLLINATIONS_TOKEN` | `PETROS_POLLINATIONS_GATEWAY_MODEL` (default `openai/gpt-6.3-astra`) | OpenAI-compatible `/chat/completions` |
| `duckduckgo` | none | `PETROS_DUCKDUCKGO_MODEL` (default `gpt-4o-mini`) | `x-vqd-4` handshake, then `/duckchat/v1/chat` SSE |
| `aifreeforever` | none (off by default: `PETROS_AIFREE_ENABLED=true`) | `PETROS_AIFREE_MODEL` (default `gpt-6-3-astra`) | `POST /api/generate-ai-answer-openrouter` (question + model, SSE tokens) |
| `aihorde` | none (anonymous key `0000000000`, no signup) | `PETROS_AIHORDE_MODEL` (default `aihorde-auto`) | `POST /generate/text/async` then poll `GET /generate/text/status/{id}` |
| `freegateway` | optional (`PETROS_FREE_GATEWAY_API_KEY`) | `PETROS_FREE_GATEWAY_MODELS` | OpenAI-compatible; needs `PETROS_FREE_GATEWAY_BASE` |
| `freecode` | none (optional `PETROS_FREECODE_API_KEY` / panel key) | `PETROS_FREECODE_MODELS` (default `free,muse-ember,gpt-astra,ergo,gemini-neon`) | OpenAI-compatible at `https://freecode.sh/api/v1`; keyless like the other free sites, coding tasks prefer it; a refusal rests it and the request fails over |
| `kilo` | none (`KILO_API_KEY` optional) | `PETROS_KILO_MODELS` (default `upstage/solar-mini-4-5-free,recursive/flint-v1.1:free,kilo-auto/free`) | OpenAI-compatible at `https://ai-gateway.kilo.ai/api/v1`; public free models, tool calling, large context, no key needed; first in default auto-routing |

Keyless sites (`pollinations`, `duckduckgo`, `aifreeforever`, `aihorde`) are
enabled by their `PETROS_*_ENABLED` flags and need no provider key at all. The
sites that answer in one piece (`duckduckgo`, `aifreeforever`, `aihorde`) are
wrapped for `stream: true` as one content delta followed by the finish chunk;
they report no token usage, so their `usage` is zero with
`usage_reported: false` (never estimated).

## Adding a provider without changing the architecture

1. Add a subclass of `OpenAICompatibleProvider` in `app/providers.py`:
   - `name`, `title`, `endpoint` (for example `/v1/chat/completions`),
   - `key` property reading your `PETROS_<NAME>_API_KEY` setting plus an
     environment fallback if you want,
   - `base` (configuration URL), `default_timeout`,
   - `models()` returning `ModelSpec` entries,
   - `routes()` returning model ids in your preferred order.
   If the provider speaks the OpenAI chat-completions protocol you inherit
   `complete()` and `stream()` unchanged.
2. Add the provider name to `PROVIDER_NAMES` and to the defaults of
   `load`/`plan` where provider names are enumerated, register it in
   `build_providers()`, and add its cost settings
   (`PETROS_<NAME>_INPUT_USD_PER_1M`, `PETROS_<NAME>_OUTPUT_USD_PER_1M`) and
   key/base settings to `app/config.py` and `.env.example`.
3. Add its models to the registry only after a real call answers:
   put each verified model in `models()` with a `registry_note` describing
   the verification date and test. Never mark a model verified from a mock.
4. Add offline tests to `tests/test_api.py` with the local stub upstream
   (the stub picks the provider from the path prefix; add your prefix to
   `tests/stub_upstream.py`), and add a live check to
   `scripts/live_acceptance.py` (skipped when its key is missing).

## Verified models today

- **NVIDIA** (`nvidia`, `https://integrate.api.nvidia.com`): the 7 models
  verified by one real non-streaming call each on 2026-12-22
  (`nvidia/nemotron-3-ultra-550b-a55b`,
  `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning`,
  `nvidia/nemotron-3.5-lightning-30b-a3b`,
  `nvidia/nemotron-3.5-super-vl-120b-a12b`, `qwen/qwen4-35b-a3b`,
  `poolside/laguna-xs-2.1`, `thinkingmachines/inkling-2-small`). Only the
  NVIDIA registry is exposed to consumers.
- **DeepSeek** (`deepseek`, `https://api.deepseek.com`): the configured model
  (`PETROS_DEEPSEEK_MODEL`, default `deepseek-flash`), `registry_note:
  configured`; the live acceptance job runs real DeepSeek calls when
  `DEEPSEEK_API_KEY` is set.
- **Google Gemini** (`gemini`, `https://generativelanguage.googleapis.com/v1beta/openai`):
  the configured model list (`gemini-3.5-flash-lite` by default — older
  `gemini-2.5-flash` is retired upstream) over Gemini's OpenAI-compatible
  endpoint, `registry_note: configured`.
- **OpenRouter** (`openrouter`, `https://openrouter.ai/api/v1`): the configured
  model (default `openrouter/free`), `registry_note: configured`.
- **Pollinations classic** (`pollinations`, `https://text.pollinations.ai`):
  keyless, model `openai-fast` (the anonymous tier's model per the Aigameria
  audit of 2026-12-14); `registry_note: keyless`.
- **Pollinations gateway** (`pollinations_gateway`, `https://gen.pollinations.ai/v1`):
  needs `PETROS_POLLINATIONS_TOKEN`, default model `openai/gpt-6.3-astra`.
- **DuckDuckGo AI Chat** (`duckduckgo`, `https://duckduckgo.com`): keyless,
  `x-vqd-4` handshake, default model `gpt-4o-mini`; `registry_note: keyless`.
- **AIFreeForever** (`aifreeforever`, `https://aifreeforever.com`): keyless,
  off by default, default model `gpt-6-3-astra`; `registry_note: keyless`.
- **AI Horde** (`aihorde`, `https://aihorde.net/api/v2`): keyless anonymous
  router (documented anonymous key `0000000000`), async submit `POST
  /generate/text/async` + poll `GET /generate/text/status/{id}`, default model
  `aihorde-auto`; `registry_note: keyless`. Verified with a real call from the
  server returning an answer.
- **Free gateway** (`freegateway`): any OpenAI-compatible free endpoint you
  configure with `PETROS_FREE_GATEWAY_BASE` (for example a local router on
  `http://127.0.0.1:18900/v1`); its model list comes from
  `PETROS_FREE_GATEWAY_MODELS`.
- **freecode.sh** (`freecode`, `https://freecode.sh/api/v1`): the free AI
  coding agent's OpenAI-compatible API. `GET /api/v1/models` and
  `POST /api/v1/chat/completions` were observed answering `401
  {"error":"unauthorized"}` without the account key (checked from the site on
  2026-12-26); the default model ids (`free`, `muse-ember`, `gpt-astra`,
  `ergo`, `gemini-neon`) are the ids freecode's own web client names. No live
  authenticated call is claimed here: the provider is enabled without a key
  (`PETROS_FREECODE_API_KEY` is optional and sent as a Bearer token when set).
  When freecode.sh refuses a keyless call the pool's circuit breaker and the
  router's rest skip it for a while and the request fails over to the other
  configured keyless providers; a keyless FreeCode answer is not assumed.
  Coding tasks prefer it as router model and route target.

## No-login services from fmhy.net/ai

The no-login AI list at <https://fmhy.net/ai> was checked from the server for
HTTP services that answer real completions with no login and no API key.
Only services verified with a real call were added; the rest are left out:

- **AI Horde** (`aihorde`): enabled by default. Its public anonymous key
  `0000000000` is sent in the `apikey` header; text generation is async
  (`POST /generate/text/async`, then `GET /generate/text/status/{id}` until
  `done`) and was verified with a real call returning an answer. The default
  model `aihorde-auto` lets AI Horde choose a worker model; set
  `PETROS_AIHORDE_MODEL` to request a specific one.
- **Already present no-login routes**: Pollinations classic (`pollinations`),
  DuckDuckGo AI Chat (`duckduckgo`), AIFreeForever (`aifreeforever`, off by
  default) and the configurable `freegateway` are kept and prioritized.
- **Not added**: Solar (`solar-chat.upstage.ai`) has its REST chat route
  disabled and needs WebSocket; Perchance is behind a Cloudflare challenge from
  the server; Sakana's anonymous login returns 401 behind Turnstile; PublicAI
  and the other browser UIs are login-gated or JS-only.

The new free-site providers were ported from the keyless bridge router of
`Aigameria-Runtime-Expansion-Work` (`apps/api/app/router.py` and
`docs/MODEL_SOURCES.md`) and the free-gateway/Gemini list of
`Aipetros-Game-Coaching-Room/backend-aigameria/app/llm_router.py`. Their
protocols are covered by offline tests against the local stub; no live call is
claimed for them here.

Live health of every model is operator-only (`GET /admin/health`); a
configured key without a successful call stays `unverified`.
