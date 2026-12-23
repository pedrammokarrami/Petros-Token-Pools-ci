# Security notes

## Secrets

- Provider keys (`PETROS_NVIDIA_API_KEY`, `PETROS_DEEPSEEK_API_KEY`) and
  customer API keys (`PETROS_API_KEYS`) live only in server environment
  variables / `.env` (never in git). The browser or a consumer never sees a
  provider key.
- Customer authentication is a standard `Authorization: Bearer <key>` header
  compared with `hmac.compare_digest`. With `PETROS_API_KEYS` empty the public
  API fails closed in production (`401 api_key_not_configured`); the only
  exception is `PETROS_ENVIRONMENT=development` **and**
  `PETROS_ALLOW_ANONYMOUS=true`.
- The operator endpoints `/admin/usage` and `/admin/health` require
  `X-Admin-Token` matching `PETROS_ADMIN_TOKEN` (fail-closed when empty;
  missing → 401, wrong → 403). A customer API key never opens them, and the
  admin token is never accepted as a customer API key.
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
- Only text chat content is supported; a non-text content part is rejected
  with 400 instead of silently dropped.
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
