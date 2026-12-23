# Provider pool and adding a new provider

## How providers are selected

- `petros-auto` (default model) builds a candidate chain from
  `PETROS_PROVIDER_ORDER` (default `deepseek,nvidia`): each configured
  provider contributes its routing models in its own preference order
  (NVIDIA: verified models with visible text first, then by measured latency).
  Models whose circuit is open are skipped. The chain is capped at
  `PETROS_MAX_ATTEMPTS`.
- A concrete model id from `GET /v1/models` is attempted once with its own
  provider, even if its circuit is open; no other model is silently
  substituted.
- Failover is real: a connection error, timeout, HTTP error or classified
  failure moves to the next candidate before any byte is sent to the client.
  Request-side errors (`invalid_request`, `content_blocked`) stop immediately.
- Health is tracked per model (`HealthTracker` in `app/pool.py`):
  - transient failures (`timeout`, `network`, `server_error`,
    `rate_limited`, `generation_failed`, `empty_response`) open the circuit
    for `PETROS_COOLDOWN_SECONDS` × 2^(failures−1), capped at
    `PETROS_UNAVAILABLE_COOLDOWN_SECONDS` (rate limits use
    `PETROS_RATE_LIMIT_COOLDOWN_SECONDS`);
  - persistent failures (`account_404`, `model_404`, `endpoint_404`,
    `degraded_400`, `safety_503`) and provider-level failures
    (`auth`, `balance`, `forbidden`) open for
    `PETROS_UNAVAILABLE_COOLDOWN_SECONDS`; provider-level failures also open
    the whole provider circuit;
  - after the cooldown the model is eligible again (half-open probe); a
    success resets failures and closes the circuit.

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

Live health of every model is operator-only (`GET /admin/health`); a
configured key without a successful call stays `unverified`.
