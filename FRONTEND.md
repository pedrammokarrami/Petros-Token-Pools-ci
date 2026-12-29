# Connect a frontend to the Petros AI API

The API is complete and ready for any browser or mobile frontend. It is an
OpenAI-compatible, keyless gateway with streaming, tool calling, an Anthropic
`/v1/messages` endpoint and public discovery routes.

## Base URL

- Hosted: `https://aipetros.xyz/v1` (also `https://aigameria.com/v1`)
- Local server: `http://127.0.0.1:8080/v1` (`docker compose up -d --build`)

`GET /v1` returns the service index and `GET /v1/models` returns the configured
models. `GET /v1/docs` is the interactive documentation and `GET /v1/openapi.json`
is the schema.

## Browser access (CORS)

`PETROS_CORS_ORIGINS=*` is the default: every frontend origin may call `/v1`
without cookies. Allowed methods are `GET`, `POST` and `OPTIONS`; allowed headers
are `Authorization`, `Content-Type`, `Idempotency-Key` and `X-Request-Id`.
Restrict it in `.env` with a comma-separated origin list when needed.

The gateway is open: no API key is required. Sending a placeholder
`Authorization: Bearer <anything>` (or an optional configured Petros key) is
accepted, so OpenAI SDKs work unchanged.

## Minimal frontend client (JavaScript)

```js
const API = 'https://aipetros.xyz/v1';

export async function ask(text, { messages = [], model = 'petros-auto' } = {}) {
  const response = await fetch(`${API}/chat/completions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      model,
      messages: [{ role: 'user', content: text }, ...messages],
      max_tokens: 1024,
    }),
  });
  const body = await response.json();
  if (!response.ok) throw new Error(body?.error?.message || `HTTP ${response.status}`);
  return body.choices[0].message.content;
}
```

Streaming (SSE):

```js
export async function stream(text, onDelta) {
  const response = await fetch(`${API}/chat/completions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      model: 'petros-auto',
      stream: true,
      messages: [{ role: 'user', content: text }],
    }),
  });
  if (!response.ok || !response.body) throw new Error(`HTTP ${response.status}`);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split('\n');
    buffer = lines.pop() || '';
    for (const line of lines) {
      if (!line.startsWith('data:')) continue;
      const data = line.slice(5).trim();
      if (!data || data === '[DONE]') continue;
      try {
        const event = JSON.parse(data);
        const delta = event.choices?.[0]?.delta?.content;
        if (delta) onDelta(delta);
      } catch {
        // keepalive / comment line
      }
    }
  }
}
```

With the official OpenAI SDK only the Base URL changes:

```js
import OpenAI from 'openai';

const client = new OpenAI({ baseURL: 'https://aipetros.xyz/v1', apiKey: 'petros-open' });
const answer = await client.chat.completions.create({
  model: 'petros-auto',
  messages: [{ role: 'user', content: 'Hello Petros' }],
});
```

## Other useful routes

| Route | Purpose |
|---|---|
| `POST /v1/chat/completions` | OpenAI chat, non-streaming and SSE streaming (`stream: true`) |
| `POST /v1/messages` | Anthropic Messages API for Claude-compatible clients |
| `GET /v1/models` | OpenAI model list (public list advertises `petros-auto`; the assistant is `aipetros`) |
| `GET /v1` | Service index and `assistant: "aipetros"` |
| `GET /v1/docs` | Swagger UI |
| `GET /health` | Health, Redis state and provider circuits |

Errors use OpenAI's shape: `{"error":{"message","type","code"}}`. Provider
failover, quotas and circuit breakers happen inside the API, so the frontend
only sees one stable endpoint.

See [`docs/API.md`](./docs/API.md) for the full request/response reference and
[`docs/API_FA.md`](./docs/API_FA.md) for the Persian guide.
