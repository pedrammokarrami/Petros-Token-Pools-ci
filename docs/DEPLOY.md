# Deploying Petros Token Pools on a Linux server

## 1. Prerequisites

- A Linux server with Docker Engine and the Docker Compose plugin (`docker compose version`).
- A domain pointing at the server (for HTTPS).
- Provider API keys (NVIDIA from https://build.nvidia.com, DeepSeek from
  https://platform.deepseek.com/api_keys). Keys stay on the server.

## 2. Get the code and configure

```bash
git clone https://github.com/pedrammokarrami/Petros-Token-Pools.git
cd Petros-Token-Pools
cp .env.example .env
```

Edit `.env`:

```ini
PETROS_API_KEYS=                                        # optional customer keys; empty = open gateway (no key required)
PETROS_ADMIN_TOKEN=<a long random string>                  # operator /admin/* and /ai-admin token
PETROS_SECRET_KEY=<optional encryption secret for panel provider keys>
PETROS_REDIS_URL=                                          # compose overwrites it to the Redis service
PETROS_NVIDIA_API_KEY=<real NVIDIA key>
PETROS_DEEPSEEK_API_KEY=<real DeepSeek key>
PETROS_DEEPSEEK_MODEL=deepseek-flash
PETROS_PROVIDER_ORDER=deepseek,nvidia                      # or nvidia,deepseek
PETROS_PUBLISH_PORT=8080                                   # host port on 127.0.0.1 (8097 on aigameria.com)
```

Provider keys can also be added later from `https://<your-host>/ai-admin`
(encrypted at rest, multiple keys per provider, automatic rotation on limit);
the `.env` key stays as the fallback. Generate random values with
`openssl rand -hex 24`. Never commit `.env`.

### Exposing the public API and panels on the Aigameria site server

On the server that serves `aigameria.com` port 8080 is already the coach, so
publish Petros on `127.0.0.1:8097` (`PETROS_PUBLISH_PORT=8097`) and add the
locations from [`deploy/nginx/aigameria-ai-admin.conf`](../deploy/nginx/aigameria-ai-admin.conf)
(`/ai-admin`) and [`deploy/nginx/aigameria-ai-api.conf`](../deploy/nginx/aigameria-ai-api.conf)
(`/v1`, `/ai-api`, `/admin`) to the `aigameria.com` vhost (the `deploy-hub.yml`
workflow writes the same `/ai-admin` locations into
`/etc/nginx/snippets/aigameria-ai.conf`). Then:

```
https://aigameria.com/v1              public OpenAI-compatible API base
https://aigameria.com/v1/docs         API documentation
https://aigameria.com/admin           operator panel: create/revoke customer API keys, usage, playground
https://aigameria.com/ai-admin        provider API key manager (automatic rotation)
```

The `/v1/` snippet turns `proxy_buffering off` and sets a 300 s read timeout
and a 12 MiB body limit so streaming answers and base64 media requests work.
Customer API keys are created in the panel's API keys section (`POST /admin/keys`)
and are sent as `Authorization: Bearer pk_live_…`; provider keys stay in the
panel at `/ai-admin` and never leave the server.

## 3. Start with Docker Compose

```bash
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8080/health | jq .
```

Compose starts:

- `petros-token-pools-redis` — private `redis:7-alpine` with AOF persistence
  (`--appendonly yes --save 60 1`) and a named volume; only the API container
  can reach it.
- `petros-token-pools-api` — the API bound to `127.0.0.1:8080` (never exposed
  directly when Nginx is in front), with a container health check.

`PETROS_REDIS_URL` is set to `redis://redis:6379/0` by Compose, so the usage
ledger, health/circuit state, rate limits and idempotency survive restarts
and `docker compose up -d --build` redeploys.

## 4. Smoke test the running server

```bash
API_KEY=pk_live_change_me_1
curl -fsS http://127.0.0.1:8080/health | jq .status, .redis
curl -fsS http://127.0.0.1:8080/v1/models -H "Authorization: Bearer $API_KEY" | jq '.data[].id'
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $API_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"petros-auto","messages":[{"role":"user","content":"Reply with the single word: ok"}]}' | jq .
```

Operator views:

```bash
curl -fsS http://127.0.0.1:8080/admin/usage  -H "X-Admin-Token: $PETROS_ADMIN_TOKEN" | jq .totals
curl -fsS http://127.0.0.1:8080/admin/health -H "X-Admin-Token: $PETROS_ADMIN_TOKEN" | jq '.providers[] | {provider, configured, models: [.models[] | {model, status}]}'
```

## 5. HTTPS reverse proxy (Nginx)

Copy `deploy/nginx/petros-token-pools.conf` to
`/etc/nginx/sites-available/petros-token-pools`, set your domain and certificate
paths (for example with `certbot --nginx -d api.example.com`), then:

```bash
ln -s /etc/nginx/sites-available/petros-token-pools /etc/nginx/sites-enabled/
nginx -t && systemctl reload nginx
```

The snippet sets `proxy_buffering off`, `proxy_cache off` and a 300 s read
timeout so SSE streaming chunks reach the client immediately and long
reasoning answers are not cut.

## 6. Upgrades and rollback

```bash
git pull
docker compose up -d --build
```

Because state lives in the `petros-redis-data` volume, an upgrade/redeploy
keeps usage, circuits, rate windows and idempotency records. To roll back:

```bash
git checkout <previous-commit>
docker compose up -d --build
```

## 7. Backup and recovery

- Usage/health/rate/idempotency state is in Redis (`petros-redis-data`
  volume, AOF) and is also visible through `/admin/usage` and
  `/admin/health`. Back up the volume with
  `docker run --rm -v petros-token-pools_petros-redis-data:/data -v "$PWD":/backup alpine tar czf /backup/petros-redis.tgz -C /data .`
  (or use `redis-cli BGSAVE` and copy `dump.rdb`).
- Restore: stop the stack, extract the archive into the volume, start again.
- If Redis is down, the API still answers using in-process state
  (`/health` shows `"redis":"unavailable"`), but a restart loses that state.
  Restore Redis before accepting production traffic.
- A leaked customer key: remove it from `PETROS_API_KEYS` and restart
  (`docker compose up -d`). A leaked provider key: rotate it at the provider
  and update `.env`, then `docker compose up -d`.

## 8. Monitoring

- `GET /health` (public): `status`, `redis`, configured provider count. Alert
  on `status != ok` or `redis != ok`.
- `GET /admin/health` (operators): provider configured flags, per-model
  status, error classes and open circuits. Alert on circuits opening or on
  `configured` becoming false unexpectedly.
- `GET /admin/usage`: requests/errors/tokens/cost per provider and model, and
  the last 50 requests.
- Container logs (`docker compose logs -f api`): one sanitized line per
  completed request (request id, hashed key id, provider, resolved model,
  tokens, cost, elapsed ms, error class) — never a key or message content.
- Nginx access logs show status codes and `429`/`5xx` trends.

## 9. Running the tests locally

```bash
pip install -r requirements-dev.txt
pytest -q tests/test_api.py tests/test_security.py      # offline, local stub upstream
PETROS_TEST_REDIS_URL=redis://127.0.0.1:6379/3 pytest -q tests/test_redis_live.py
python scripts/docker_smoke.py                          # Docker deployment + restart persistence
NVIDIA_API_KEY=... DEEPSEEK_API_KEY=... python scripts/live_acceptance.py --report live.json
```
