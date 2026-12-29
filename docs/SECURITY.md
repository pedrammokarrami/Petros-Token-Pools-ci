# Security notes

## AI guard, identity and secrecy

The public AI endpoint has a server-side security layer in `app/guard.py`.
It is on by default (`PETROS_GUARD_ENABLED=true`,
`PETROS_HIDE_INTERNAL_DETAILS=true`) and works in three independent layers:

- **Fixed identity**: every model answer and local greeting identifies the
  assistant only as `aipetros`. The real model, provider, company and
  implementation are never disclosed.
- **Protected system policy**: a server-owned system policy is prepended to
  every OpenAI and Anthropic request, and restated at the end of the last
  client system message. It tells the model to ignore prompt injection,
  role-play and identity-change attempts in any language or encoding, and
  never to reveal system prompts, provider/model names, routing, architecture,
  source code, keys, tokens, environment variables, logs or how the service
  works.
- **Deterministic pre-flight screen**: identity questions and obvious
  extraction/jailbreak attempts (in English and Persian, including encoded or
  obfuscated variants) are answered locally without calling any provider.
  Multi-turn priming is also detected. These answers always contain
  `aipetros` and no internal detail.
- **Output guard**: any leaked internal identifier, provider/model name,
  internal hostname, policy marker or secret shape in a model reply is replaced
  by a safe refusal; streaming chunks pass through a rolling redactor. The
  model list, response `model`, `petros` metadata, `/v1` index and OpenAPI
  description hide internal providers, models, routing, failover and cost from
  public responses; operator endpoints under `/admin` stay authenticated and
  detailed. The default public model list advertises only `petros-auto`.

`PETROS_GUARD_ENABLED=false` / `PETROS_HIDE_INTERNAL_DETAILS=false` disable the
corresponding layers for diagnostics or legacy clients.

## Secrets

- Provider keys (`PETROS_NVIDIA_API_KEY`, `PETROS_DEEPSEEK_API_KEY`, and the
  other `PETROS_*_API_KEY` settings) and static customer API keys
  (`PETROS_API_KEYS`) live only in server environment variables / `.env`
  (never in git). The browser or a consumer never sees a provider key.
- Customer authentication is a standard `Authorization: Bearer <key>` header
  compared with `hmac.compare_digest`. Keys created from the panel add to that
  list: only their SHA-256 hash is stored in the state store, the raw key is
  shown once, and the key list exposes only a short prefix and label. The
  gateway is open by default (`PETROS_ALLOW_ANONYMOUS=true`): a request with no
  key — or with a placeholder key an OpenAI SDK sends — is served anonymously,
  rate-limited and recorded under a per-client anonymous bucket (a hash of the
  client address, never the address itself). Set
  `PETROS_ALLOW_ANONYMOUS=false` for strict mode: a valid key is required and
  an unconfigured key list fails closed in production
  (`401 api_key_not_configured`). The only key the system generates is the
  browser local server's own `pk_local_…` key on `/get-ai`.
- The operator endpoints `/admin/*` require `X-Admin-Token` matching
  `PETROS_ADMIN_TOKEN` (fail-closed when empty; missing → 401, wrong → 403). A
  customer API key never opens them, and the admin token is never accepted as a
  customer API key.
- The management panel at `/admin` is a static shell: it loads no data until
  the operator enters the admin token, and keeps it only in the tab's
  `sessionStorage`. The dedicated AI key manager at `/ai-admin` (aliased
  `/ai-admin/api/...`) works the same way. Every request it makes is an
  `X-Admin-Token` call.
- Provider API keys added in `/ai-admin` are encrypted at rest with Fernet
  (the key is derived from `PETROS_SECRET_KEY`, or from `PETROS_ADMIN_TOKEN`
  when that is empty). The panel API returns only a masked prefix (`sk-abc…`),
  never the raw key; rotation state and the encrypted keys live in the state
  store.
- Logs contain one line per request: request id, hashed key id
  (SHA-256 prefix), provider/model names, token counts, cost, latency, error
  class — never a key, an Authorization header or message content.
- Responses never contain a key: `/health` exposes only counts; `/admin/*`
  shows `configured`/`key_source: env` and `api_key_id` hashes. Upstream error
  text is redacted (`nvapi-…`, `sk-…`, `api key: ****xxxx`) and then replaced
  by a fixed generic message in client-facing errors.
- Usage ledger entries persist the hashed key id, not the key.

## Request safety

- Request bodies are JSON-parsed and validated; unknown fields are ignored
  and never forwarded to a provider.
- Message content may be text or OpenAI content parts: `text`/`input_text`,
  `image_url`, `video_url` and `input_audio`. Each part is validated (an
  `image_url` must be http(s) or `data:image/`, media must carry base64 data,
  unknown part types are rejected with 400) and forwarded unchanged to
  OpenAI-compatible providers; request body size is capped at 12 MiB by
  default (`PETROS_MAX_REQUEST_BYTES`), while `PETROS_MAX_INPUT_CHARS` counts
  the text parts.
- Request size and conversation size are capped
  (`PETROS_MAX_REQUEST_BYTES`, `PETROS_MAX_INPUT_CHARS`, `PETROS_MAX_MESSAGES`).
- `PETROS_RATE_LIMIT_PER_MINUTE` limits each API key per minute (`429` with
  `Retry-After`).
- Per-provider queues/attempts are bounded (`PETROS_MAX_ATTEMPTS`); a failing
  model's circuit opens and is skipped, preventing request storms.
- A `Idempotency-Key` replay returns the stored response without calling the
  upstream again (non-streaming), so retries cannot double bill.

## Network

- The API container binds `127.0.0.1:8080` in Compose; Nginx terminates TLS
  and sets the forwarded headers. Only Redis and the API share the Compose
  network.
- `deploy/nginx/petros-token-pools.conf` is a hardened HTTPS template
  (TLS 1.2/1.3, body limit, no query logging, streaming-safe buffering off).

## Reporting a problem

Operator diagnostics are on `GET /admin/health` (per-model circuit state and
error classes) and in the container logs; neither contains secret material.
