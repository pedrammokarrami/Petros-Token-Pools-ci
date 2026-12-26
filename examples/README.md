# Examples

Set two environment variables and run any example:

```bash
export PETROS_BASE_URL=http://127.0.0.1:8080     # or https://api.example.com
export PETROS_API_KEY=pk_live_...                # your Petros API key
```

| File | What it shows |
|---|---|
| `curl.sh` | `/v1/models`, non-streaming chat and SSE streaming with cURL |
| `javascript.mjs` | `fetch` client (non-streaming + SSE parsing) and an OpenAI Node SDK snippet |
| `python_openai_sdk.py` | The official `openai` Python SDK with `base_url` changed only |
| `python_httpx.py` | Plain `httpx` client for both modes with no SDK |
| `claude_code.sh` | Runs Claude Code against the gateway's Anthropic Messages API |
| `claude_code_setup.sh` | One-shot Ubuntu setup: writes Claude Code's settings for the gateway |

Never put a provider key in a client application — the client only knows its
Petros API key and this Base URL.
