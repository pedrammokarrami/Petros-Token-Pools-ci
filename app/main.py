"""Petros Token Pools HTTP API: an OpenAI-compatible AI API provider.

Endpoints:
  POST /v1/chat/completions   (streaming SSE and non-streaming; text + media parts)
  POST /v1/messages           (Anthropic Messages API for Claude Code; streaming + tools)
  POST /v1/messages/count_tokens (Anthropic input-token estimate)
  GET  /v1/models
  GET  /health                (public liveness, sanitized)
  GET  /admin                 (management panel UI)
  GET  /ai-admin              (dedicated AI API key manager page)
  GET  /get-ai                (minimal page: starts a local server, shows its URL and key)
  GET  /get-ai/sw.js          (the local server service worker)
  GET  /connect               (redirects to /get-ai)
  GET  /admin/connect         (operator: connection details incl. the API key)
  GET  /admin/usage           (operator, X-Admin-Token)
  GET  /admin/health          (operator, X-Admin-Token)
  GET  /admin/keys            (operator: managed API keys)
  POST /admin/keys            (operator: create a key, shown once)
  DELETE /admin/keys/{id}     (operator: revoke a key)
  GET  /admin/provider-keys   (operator: provider key ring; alias /ai-admin/api/provider-keys)
  POST /admin/provider-keys   (operator: add a provider API key, encrypted at rest)
  DELETE /admin/provider-keys/{provider}/{id}   (operator: remove a provider key)
  POST /admin/provider-keys/{provider}/{id}/reset (operator: reactivate an exhausted key)
  GET  /admin/quotas          (operator: daily quota limits)
  PUT  /admin/quotas          (operator: set runtime quota overrides)
  POST /admin/circuits/reset  (operator: close open circuits)
  POST /admin/chat            (operator: playground completion)
  GET  /                      (service index)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx
from fastapi import APIRouter, Body, Depends, FastAPI, Header, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .anthropic_api import (
    AnthropicRequestError,
    AnthropicStreamTranslator,
    completion_to_anthropic,
    error_body as anthropic_error_body,
    error_type_for_status as anthropic_error_type,
    estimate_input_tokens as estimate_anthropic_tokens,
    greeting_reply,
    parse_anthropic_request,
    sse_event as anthropic_sse_event,
)
from .config import Settings, get_settings
from .guard import (
    ASSISTANT_NAME,
    apply_guard,
    guard_decision,
    safe_models,
    safe_meta,
    sanitize_completion_body,
    sanitize_stream,
)
from .keys import KEY_PREFIX, KeyManager
from .keyring import KEY_PROVIDERS
from .pool import PoolError, ProviderPool, utc_day
from .providers import PROVIDER_NAMES
from .store import StateStore

log = logging.getLogger(__name__)

SERVICE_STARTED_AT = time.time()
_IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._-]{8,96}$")
_ALLOWED_ROLES = {"system", "developer", "user", "assistant", "tool"}


class ApiError(Exception):
    """A sanitized, OpenAI-compatible API error."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        error_type: str = "api_error",
        param: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message)
        self.error_type = str(error_type)
        self.param = param
        self.headers = dict(headers or {})

    def body(self) -> Dict[str, Any]:
        return {
            "error": {
                "message": self.message,
                "type": self.error_type,
                "param": self.param,
                "code": self.code,
            }
        }


@dataclass
class AuthContext:
    key_id: str
    label: str = ""


def _settings_of(request: Request) -> Settings:
    settings = getattr(request.app.state, "settings", None)
    return settings if settings is not None else get_settings()


async def require_api_key(
    request: Request,
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    x_api_key: Optional[str] = Header(default=None, alias="x-api-key"),
) -> AuthContext:
    """Bearer API-key authentication for the public /v1 API.

    The gateway is open by default (``PETROS_ALLOW_ANONYMOUS=true``): a request
    without a key — or with the placeholder key an OpenAI SDK sends — is served
    anonymously. A key from ``PETROS_API_KEYS`` or the operator panel is still
    accepted and recorded. Anthropic clients send the key in ``x-api-key``
    instead of ``Authorization``; both headers are read. With
    ``PETROS_ALLOW_ANONYMOUS=false`` a valid key is required and an
    unconfigured key list fails closed.
    """
    settings = _settings_of(request)
    keys = settings.api_key_list
    header = (authorization or "").strip()
    if not header:
        key_header = (x_api_key or "").strip()
        if key_header:
            header = "Bearer " + key_header
    if header:
        scheme, _, token = header.partition(" ")
        token = token.strip()
        if scheme.lower() == "bearer" and token:
            if any(hmac.compare_digest(token, key) for key in keys):
                key_id = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
                return AuthContext(key_id=key_id, label=key_id)
            store = getattr(request.app.state, "store", None)
            if store is not None:
                record = await KeyManager(settings, store).authenticate(token)
                if record is not None:
                    return AuthContext(
                        key_id=str(record.get("id") or ""),
                        label=str(record.get("label") or record.get("id") or ""),
                    )
    if bool(settings.allow_anonymous):
        # One anonymous rate-limit bucket per client, so one caller
        # never uses up another's allowance, and no IP is kept in the ledger.
        peer = request.client.host if request.client is not None else ""
        client_host = peer
        if peer in ("127.0.0.1", "::1"):
            # Behind the local reverse proxy: Cloudflare puts the visitor's
            # address in CF-Connecting-IP and nginx puts its peer in X-Real-IP.
            client_host = (
                (request.headers.get("cf-connecting-ip") or "").strip()
                or (request.headers.get("x-real-ip") or "").strip()
                or peer
            )
        bucket = hashlib.sha256(
            ("anonymous:" + (client_host or "unknown")).encode("utf-8")
        ).hexdigest()[:12]
        return AuthContext(key_id="anonymous:" + bucket, label="anonymous")
    if not keys:
        raise ApiError(
            401,
            "api_key_not_configured",
            "API key authentication is not configured on this server.",
            error_type="invalid_request_error",
        )
    if not header:
        raise ApiError(
            401,
            "invalid_api_key",
            "You didn't provide an API key. Send it in the Authorization: Bearer header.",
            error_type="invalid_request_error",
        )
    raise ApiError(401, "invalid_api_key", "Incorrect API key provided.", error_type="invalid_request_error")


async def require_admin(
    request: Request,
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
) -> None:
    """Fail-closed admin gate for /admin/* (never accepts a consumer API key)."""
    settings = _settings_of(request)
    secret = (settings.admin_token or "").strip()
    if not secret:
        raise ApiError(
            401,
            "admin_token_not_configured",
            "Admin token is not configured on this server.",
            error_type="authentication_error",
        )
    given = (x_admin_token or "").strip()
    if not given:
        raise ApiError(401, "admin_token_required", "Admin token is required.", error_type="authentication_error")
    if not hmac.compare_digest(given, secret):
        raise ApiError(403, "admin_token_rejected", "Admin token rejected.", error_type="authentication_error")


def _bad_content(index: int, message: str) -> ApiError:
    return ApiError(
        400,
        "invalid_request",
        message,
        error_type="invalid_request_error",
        param=f"messages[{index}].content",
    )


def _media_part(kind: str, index: int, raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise _bad_content(index, f"The {kind} content part must be an object.")
    if kind == "image_url":
        url = str(raw.get("url") or "").strip()
        if not url or not (
            url.startswith("http://")
            or url.startswith("https://")
            or url.startswith("data:image/")
        ):
            raise _bad_content(index, "image_url.url must be an http(s) or data:image URL.")
        image: Dict[str, Any] = {"url": url}
        detail = raw.get("detail")
        if isinstance(detail, str) and detail.strip():
            image["detail"] = detail.strip()
        return {"type": "image_url", "image_url": image}
    if kind == "video_url":
        url = str(raw.get("url") or "").strip()
        if not url or not (
            url.startswith("http://")
            or url.startswith("https://")
            or url.startswith("data:video/")
        ):
            raise _bad_content(index, "video_url.url must be an http(s) or data:video URL.")
        return {"type": "video_url", "video_url": {"url": url}}
    if kind == "input_audio":
        data = str(raw.get("data") or "").strip()
        audio_format = str(raw.get("format") or "").strip().lower()
        if not data or not audio_format:
            raise _bad_content(index, "input_audio needs base64 'data' and a 'format'.")
        return {"type": "input_audio", "input_audio": {"data": data, "format": audio_format}}
    raise _bad_content(index, "Unsupported content part type.")


def _content_value(content: Any, index: int) -> Any:
    """A message content as text, or as OpenAI content parts when media is sent."""
    if isinstance(content, str):
        if not content.strip():
            raise _bad_content(index, f"messages[{index}].content must not be empty.")
        return content
    if isinstance(content, list):
        parts: List[Dict[str, Any]] = []
        text_parts: List[str] = []
        has_media = False
        for part in content:
            if isinstance(part, str):
                if part.strip():
                    text_parts.append(part)
                    parts.append({"type": "text", "text": part})
                continue
            if not isinstance(part, dict):
                raise _bad_content(index, "messages content parts must be objects or strings.")
            kind = part.get("type")
            if kind in (None, "text", "input_text"):
                value = part.get("text")
                if isinstance(value, str) and value.strip():
                    text_parts.append(value)
                    parts.append({"type": "text", "text": value})
            elif kind in ("image_url", "video_url", "input_audio"):
                parts.append(_media_part(kind, index, part.get(kind)))
                has_media = True
            else:
                raise _bad_content(index, "Unsupported content part type.")
        if not parts:
            raise _bad_content(index, f"messages[{index}].content must not be empty.")
        if not has_media:
            return "\n".join(text_parts)
        return parts
    if content is None:
        raise _bad_content(index, f"messages[{index}].content must not be empty.")
    raise _bad_content(index, "messages content must be a string or an array of content parts.")


def _content_chars(content: Any) -> int:
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(
            len(str(part.get("text") or ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return 0


def _normalize_messages(raw: Any, settings: Settings) -> List[Dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise ApiError(
            400,
            "invalid_request",
            "'messages' must be a non-empty array.",
            error_type="invalid_request_error",
            param="messages",
        )
    if len(raw) > max(1, int(settings.max_messages)):
        raise ApiError(
            400,
            "invalid_request",
            f"'messages' may hold at most {settings.max_messages} entries.",
            error_type="invalid_request_error",
            param="messages",
        )
    messages: List[Dict[str, Any]] = []
    total_chars = 0
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ApiError(
                400,
                "invalid_request",
                f"messages[{index}] must be an object.",
                error_type="invalid_request_error",
                param=f"messages[{index}]",
            )
        role = str(item.get("role") or "").strip().lower()
        if role not in _ALLOWED_ROLES:
            raise ApiError(
                400,
                "invalid_request",
                f"messages[{index}].role must be system, developer, user, assistant or tool.",
                error_type="invalid_request_error",
                param=f"messages[{index}].role",
            )
        if role == "developer":
            role = "system"
        raw_tool_calls = item.get("tool_calls")
        tool_calls: Optional[List[Dict[str, Any]]] = None
        if raw_tool_calls is not None:
            if not isinstance(raw_tool_calls, list) or not all(
                isinstance(call, dict) for call in raw_tool_calls
            ):
                raise ApiError(
                    400,
                    "invalid_request",
                    f"messages[{index}].tool_calls must be an array of objects.",
                    error_type="invalid_request_error",
                    param=f"messages[{index}].tool_calls",
                )
            tool_calls = raw_tool_calls or None
        raw_content = item.get("content")
        if role == "assistant" and tool_calls and raw_content in (None, "", []):
            content: Any = ""
        else:
            content = _content_value(raw_content, index)
        total_chars += _content_chars(content)
        message: Dict[str, Any] = {"role": role, "content": content}
        if tool_calls:
            message["tool_calls"] = tool_calls
        if role == "tool":
            tool_call_id = item.get("tool_call_id")
            if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                raise ApiError(
                    400,
                    "invalid_request",
                    f"messages[{index}].tool_call_id is required for a tool message.",
                    error_type="invalid_request_error",
                    param=f"messages[{index}].tool_call_id",
                )
            message["tool_call_id"] = tool_call_id.strip()
            name = item.get("name")
            if isinstance(name, str) and name.strip():
                message["name"] = name.strip()
        messages.append(message)
    if total_chars > max(1, int(settings.max_input_chars)):
        raise ApiError(
            413,
            "request_too_large",
            "The conversation is larger than this server accepts.",
            error_type="invalid_request_error",
        )
    return messages


def parse_chat_request(settings: Settings, payload: Any) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ApiError(400, "invalid_request", "The request body must be a JSON object.", error_type="invalid_request_error")
    model = payload.get("model")
    if model is None or model == "":
        model = settings.default_model
    if not isinstance(model, str) or len(model) > 200:
        raise ApiError(400, "invalid_request", "'model' must be a string.", error_type="invalid_request_error", param="model")
    model = model.strip() or settings.default_model
    messages = _normalize_messages(payload.get("messages"), settings)
    temperature = payload.get("temperature")
    if temperature is not None:
        if isinstance(temperature, bool) or not isinstance(temperature, (int, float)) or temperature < 0 or temperature > 2:
            raise ApiError(
                400,
                "invalid_request",
                "'temperature' must be a number between 0 and 2.",
                error_type="invalid_request_error",
                param="temperature",
            )
        temperature = float(temperature)
    raw_max = payload.get("max_tokens", payload.get("max_completion_tokens"))
    cap = max(1, int(settings.max_tokens_cap))
    if raw_max is None:
        max_tokens = min(int(settings.default_max_tokens), cap)
    else:
        if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 1:
            raise ApiError(
                400,
                "invalid_request",
                "'max_tokens' must be a positive integer.",
                error_type="invalid_request_error",
                param="max_tokens",
            )
        if raw_max > cap:
            raise ApiError(
                400,
                "invalid_request",
                f"'max_tokens' must be <= {cap}.",
                error_type="invalid_request_error",
                param="max_tokens",
            )
        max_tokens = int(raw_max)
    stream = payload.get("stream", False)
    if not isinstance(stream, bool):
        raise ApiError(400, "invalid_request", "'stream' must be a boolean.", error_type="invalid_request_error", param="stream")
    n = payload.get("n", 1)
    if n not in (None, 1):
        raise ApiError(400, "invalid_request", "Only n=1 is supported.", error_type="invalid_request_error", param="n")
    tools = payload.get("tools")
    if tools is not None:
        if not isinstance(tools, list) or not all(isinstance(item, dict) for item in tools):
            raise ApiError(
                400,
                "invalid_request",
                "'tools' must be an array of objects.",
                error_type="invalid_request_error",
                param="tools",
            )
        if not tools:
            tools = None
    tool_choice = payload.get("tool_choice")
    if tool_choice is not None and not isinstance(tool_choice, (str, dict)):
        raise ApiError(
            400,
            "invalid_request",
            "'tool_choice' must be a string or an object.",
            error_type="invalid_request_error",
            param="tool_choice",
        )
    return {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": bool(stream),
        "tools": tools,
        "tool_choice": tool_choice,
    }


def _idempotency_key(request: Request) -> Optional[str]:
    raw = request.headers.get("idempotency-key")
    if raw is None:
        return None
    key = str(raw).strip()
    if not key:
        return None
    if not _IDEMPOTENCY_RE.match(key):
        raise ApiError(
            400,
            "invalid_request",
            "Idempotency-Key must be 8-96 characters of A-Za-z0-9._-.",
            error_type="invalid_request_error",
            param="Idempotency-Key",
        )
    return key


def _idempotency_scope(key_id: str) -> str:
    """Bucket for an Idempotency-Key record.

    A client's address can change between a request and its retry (mobile
    networks, NAT pools), so anonymous callers share one idempotency scope
    keyed on the Idempotency-Key itself rather than the per-IP rate-limit
    bucket. Identified keys keep their own scope.
    """
    if key_id.startswith("anonymous:"):
        return "anonymous"
    return key_id


def _fingerprint(parsed: Dict[str, Any]) -> str:
    canonical_obj: Dict[str, Any] = {
        "model": parsed["model"],
        "messages": parsed["messages"],
        "temperature": parsed["temperature"],
        "max_tokens": parsed["max_tokens"],
    }
    if parsed.get("tools") is not None:
        canonical_obj["tools"] = parsed["tools"]
    if parsed.get("tool_choice") is not None:
        canonical_obj["tool_choice"] = parsed["tool_choice"]
    canonical = json.dumps(
        canonical_obj,
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _check_rate_limit(request: Request, key_id: str) -> None:
    settings = _settings_of(request)
    limit = int(settings.rate_limit_per_minute or 0)
    if limit <= 0:
        return
    store: StateStore = request.app.state.store
    window = int(time.time() // 60)
    count = await store.incr(store.key(f"ratelimit:{key_id}:{window}"), 120)
    if count > limit:
        retry_after = max(1, 60 - int(time.time() % 60))
        raise ApiError(
            429,
            "rate_limit_exceeded",
            "Rate limit reached for your API key. Please retry shortly.",
            error_type="rate_limit_error",
            headers={
                "Retry-After": str(retry_after),
                "x-ratelimit-limit-requests": str(limit),
                "x-ratelimit-remaining-requests": "0",
            },
        )


def _sse(payload: Dict[str, Any]) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n\n"


def create_app() -> FastAPI:
    boot_settings = get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings = get_settings()
        logging.basicConfig(
            level=getattr(logging, settings.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(float(settings.request_timeout), connect=10.0),
            limits=httpx.Limits(max_connections=60, max_keepalive_connections=15),
            follow_redirects=False,
            headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        store = StateStore(settings)
        await store.connect()
        pool = ProviderPool(settings, client, store)
        await pool.keyring.refresh(force=True)
        app.state.settings = settings
        app.state.store = store
        app.state.pool = pool
        configured = [name for name in pool.providers if pool.providers[name].configured]
        log.info(
            "%s %s started (providers configured=%s, redis=%s)",
            settings.service_name,
            __version__,
            configured,
            "ok" if store.redis_ok else "unavailable",
        )
        try:
            yield
        finally:
            await store.close()
            await client.aclose()
            log.info("%s shut down cleanly", settings.service_name)

    public_description = (
        "Aipetros AI API: an OpenAI-compatible and Anthropic-compatible AI "
        "assistant service."
    )
    detailed_description = (
        "Open, keyless AI gateway with OpenAI-compatible and Anthropic-compatible endpoints:\n\n"
        "* `POST /v1/chat/completions` — streaming and non-streaming chat completions\n"
        "* `POST /v1/messages` — Anthropic Messages API for Claude Code (streaming, tools, system messages)\n"
        "* `POST /v1/messages/count_tokens` — approximate Anthropic input token estimate\n"
        "* `GET /v1/models` — configured models\n\n"
        "**Routing policy (`petros-auto`, current):** the keyless **Kilo Gateway free models** are tried first "
        "(`upstage/solar-mini-4-5-free`, `recursive/flint-v1.1:free`, `kilo-auto/free` — no API key, tool calling, "
        "large context, ~1s responses). Fallbacks in order: Pollinations classic (`openai-fast`), AI Horde, "
        "then freecode.sh. No tokened or balance-backed provider is in the default chain.\n\n"
        "**Limits and adaptation:** Kilo accepts full Claude Code prompts as-is. Only the Pollinations fallback "
        "compacts tools and messages under its free 16,000-character cap and waits out its 45-second anonymous "
        "window inside the request. Plain greetings (`hello`, `hi`, `سلام`, ...) are answered instantly by a "
        "local fast path without spending a provider request. Provider keys and credentials stay on the server."
    )
    app = FastAPI(
        title="Aipetros AI API" if boot_settings.hide_internal_details else "Petros Token Pools",
        version=__version__,
        description=(
            public_description
            if boot_settings.hide_internal_details
            else detailed_description
        ),
        lifespan=lifespan,
        docs_url=(
            "/docs"
            if boot_settings.docs_enabled and not boot_settings.hide_internal_details
            else None
        ),
        redoc_url=None,
        openapi_url=(
            "/openapi.json"
            if boot_settings.docs_enabled and not boot_settings.hide_internal_details
            else None
        ),
    )

    cors_origins = [item.strip() for item in (boot_settings.cors_origins or "*").split(",") if item.strip()] or ["*"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-Id"],
        expose_headers=[
            "x-request-id",
            "Retry-After",
            "Idempotency-Replayed",
            "x-ratelimit-limit-requests",
            "x-ratelimit-remaining-requests",
        ],
        max_age=600,
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Permissions-Policy", "geolocation=(), microphone=(), camera=()"
        )
        if request.url.path.startswith(("/v1", "/admin", "/ai-admin")):
            if "cache-control" not in response.headers:
                response.headers["Cache-Control"] = "no-store"
        if boot_settings.hide_internal_details:
            response.headers["Server"] = ASSISTANT_NAME
        return response

    def _local_openai_body(
        *,
        request_id: str,
        requested_model: str,
        content: str,
        stream: bool,
        settings: Settings,
        local_model: str = "local",
    ) -> Dict[str, Any]:
        prompt_tokens = 8
        completion_tokens = max(1, len(content) // 4)
        meta = safe_meta(
            {
                "request_id": request_id,
                "requested_model": requested_model,
                "provider": "local",
                "model": local_model,
                "failover_from": [],
                "attempts": 0,
                "cost_usd": 0.0,
                "elapsed_ms": 0,
                "stream": bool(stream),
            },
            requested_model,
            settings,
        )
        return {
            "id": "chatcmpl-" + uuid.uuid4().hex[:24],
            "object": "chat.completion",
            "created": int(time.time()),
            "model": requested_model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                    "logprobs": None,
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
                "prompt_tokens_details": {"cached_tokens": 0},
                "completion_tokens_details": {"reasoning_tokens": 0},
            },
            "petros": meta,
        }

    def _local_openai_response(
        *,
        request_id: str,
        requested_model: str,
        content: str,
        stream: bool,
        settings: Settings,
        local_model: str = "local",
    ):
        body = _local_openai_body(
            request_id=request_id,
            requested_model=requested_model,
            content=content,
            stream=stream,
            settings=settings,
            local_model=local_model,
        )
        if not stream:
            return JSONResponse(
                status_code=200, content=body, headers={"x-request-id": request_id}
            )
        meta = body["petros"]
        completion_id = body["id"]
        created = body["created"]
        first = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": requested_model,
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": ""},
                    "finish_reason": None,
                }
            ],
            "petros": meta,
        }
        content_chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": requested_model,
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": content},
                    "finish_reason": None,
                }
            ],
        }
        finish = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": requested_model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": body["usage"],
        }

        async def events() -> AsyncIterator[str]:
            yield _sse(first)
            yield _sse(content_chunk)
            yield _sse(finish)
            yield "data: [DONE]\n\n"

        headers = {
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "x-request-id": request_id,
        }
        return StreamingResponse(events(), media_type="text/event-stream", headers=headers)

    def _anthropic_local_response(
        *,
        requested_model: str,
        content: str,
        request_id: str,
        stream: bool,
        settings: Settings,
        local_model: str = "local",
    ):
        message_id = "msg_" + uuid.uuid4().hex
        usage = {
            "input_tokens": 8,
            "output_tokens": max(1, len(content) // 4),
        }
        petros = safe_meta(
            {
                "request_id": request_id,
                "requested_model": requested_model,
                "provider": "local",
                "model": local_model,
                "failover_from": [],
                "attempts": 0,
                "cost_usd": 0.0,
                "elapsed_ms": 0,
                "stream": bool(stream),
            },
            requested_model,
            settings,
        )
        if stream:
            events = [
                anthropic_sse_event(
                    "message_start",
                    {
                        "message": {
                            "id": message_id,
                            "type": "message",
                            "role": "assistant",
                            "model": requested_model,
                            "content": [],
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": {"input_tokens": usage["input_tokens"], "output_tokens": 0},
                        },
                        "petros": petros,
                    },
                ),
                anthropic_sse_event(
                    "content_block_start",
                    {"index": 0, "content_block": {"type": "text", "text": ""}},
                ),
                anthropic_sse_event(
                    "content_block_delta",
                    {"index": 0, "delta": {"type": "text_delta", "text": content}},
                ),
                anthropic_sse_event("content_block_stop", {"index": 0}),
                anthropic_sse_event(
                    "message_delta",
                    {
                        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                        "usage": {"output_tokens": usage["output_tokens"]},
                    },
                ),
                anthropic_sse_event("message_stop", {"type": "message_stop"}),
            ]
            return StreamingResponse(
                iter(events),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                    "x-request-id": request_id,
                    "request-id": request_id,
                },
            )
        return JSONResponse(
            status_code=200,
            content={
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "model": requested_model,
                "content": [{"type": "text", "text": content}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": usage,
                "petros": petros,
            },
            headers={"x-request-id": request_id, "request-id": request_id},
        )

    def _is_anthropic_path(request: Request) -> bool:
        path = request.url.path or ""
        return path == "/v1/messages" or path.startswith("/v1/messages/")

    # -- error handlers (OpenAI-compatible error bodies; Anthropic shape on /v1/messages)
    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        if _is_anthropic_path(request):
            return JSONResponse(
                status_code=exc.status_code,
                content=anthropic_error_body(
                    anthropic_error_type(exc.status_code, exc.code), exc.message
                ),
                headers=exc.headers,
            )
        return JSONResponse(status_code=exc.status_code, content=exc.body(), headers=exc.headers)

    @app.exception_handler(PoolError)
    async def pool_error_handler(request: Request, exc: PoolError) -> JSONResponse:
        log.info("pool error code=%s status=%s", exc.code, exc.status_code)
        headers: Dict[str, str] = {}
        if exc.retry_after:
            headers["Retry-After"] = str(exc.retry_after)
        if _is_anthropic_path(request):
            return JSONResponse(
                status_code=exc.status_code,
                content=anthropic_error_body(
                    anthropic_error_type(exc.status_code, exc.code), exc.message
                ),
                headers=headers,
            )
        return JSONResponse(status_code=exc.status_code, content=exc.body(), headers=headers)

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        if exc.status_code == 404:
            code, message, kind = "not_found", "The requested resource was not found.", "invalid_request_error"
        elif exc.status_code == 405:
            code, message, kind = "method_not_allowed", "That method is not allowed for this route.", "invalid_request_error"
        else:
            code, message, kind = f"http_{exc.status_code}", str(exc.detail or "Request failed."), "api_error"
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"message": message, "type": kind, "param": None, "code": code}},
        )

    # -- request size limit ------------------------------------------------
    @app.middleware("http")
    async def request_size_limit(request: Request, call_next):
        if request.url.path.startswith("/v1/"):
            settings = getattr(request.app.state, "settings", None) or get_settings()
            limit = max(1, int(settings.max_request_bytes))
            raw = request.headers.get("content-length")
            if raw and raw.strip().isdigit() and int(raw.strip()) > limit:
                return JSONResponse(
                    status_code=413,
                    content={
                        "error": {
                            "message": "The request body is larger than this server accepts.",
                            "type": "invalid_request_error",
                            "param": None,
                            "code": "request_too_large",
                        }
                    },
                )
        return await call_next(request)

    # -- public API --------------------------------------------------------
    connect_html_path = Path(__file__).with_name("connect.html")

    def connect_page_html() -> HTMLResponse:
        try:
            html = connect_html_path.read_text(encoding="utf-8")
        except OSError:
            html = (
                "<!doctype html><meta charset='utf-8'><title>Petros Token Pools</title>"
                "<body style='font-family:system-ui;background:#080c16;color:#e6edf7;padding:40px'>"
                "<h1>Petros Token Pools</h1><p>The connection page file is missing.</p></body>"
            )
        if boot_settings.hide_internal_details:
            html = html.replace("Petros Token Pools", "Aipetros AI").replace(
                "Your local Petros server", "Your local Aipetros server"
            )
        return HTMLResponse(
            content=html, headers={"Cache-Control": "no-store", "Vary": "Accept"}
        )

    @app.get("/")
    async def root(request: Request):
        if "text/html" in (request.headers.get("accept") or "").lower():
            return connect_page_html()
        settings = _settings_of(request)
        return JSONResponse(
            content={
                "service": ASSISTANT_NAME if settings.hide_internal_details else settings.service_name,
                "version": __version__,
                "api_base": "/v1",
                "docs": "/v1/docs" if settings.docs_enabled else None,
                "health": "/health",
                "connect": "/get-ai",
            },
            headers={"Vary": "Accept"},
        )

    @app.get("/get-ai", include_in_schema=False)
    @app.get("/get-ai/", include_in_schema=False)
    async def get_ai_page() -> HTMLResponse:
        return connect_page_html()

    @app.get("/connect", include_in_schema=False)
    @app.get("/connect/", include_in_schema=False)
    @app.get("/connect/get-ai", include_in_schema=False)
    @app.get("/connect/get-ai/", include_in_schema=False)
    async def connect_redirect() -> RedirectResponse:
        return RedirectResponse(url="/get-ai", status_code=308)

    get_ai_sw_path = Path(__file__).with_name("get_ai_sw.js")

    @app.get("/get-ai/sw.js", include_in_schema=False)
    async def get_ai_service_worker() -> Response:
        try:
            script = get_ai_sw_path.read_text(encoding="utf-8")
        except OSError:
            script = "self.addEventListener('install', function () { self.skipWaiting(); });"
        return Response(
            content=script,
            media_type="application/javascript",
            headers={
                "Service-Worker-Allowed": "/get-ai",
                "Cache-Control": "no-cache",
                "Vary": "Accept",
            },
        )

    @app.get("/v1")
    async def v1_index(request: Request) -> Dict[str, Any]:
        settings = _settings_of(request)
        index: Dict[str, Any] = {
            "object": "aipetros.api" if settings.hide_internal_details else "petros.api",
            "service": ASSISTANT_NAME if settings.hide_internal_details else settings.service_name,
            "assistant": ASSISTANT_NAME,
            "version": __version__,
            "api_base": "/v1",
            "auth": "optional: none (anonymous) or Authorization: Bearer <api key>",
            "endpoints": {
                "chat_completions": "POST /v1/chat/completions",
                "messages": "POST /v1/messages",
                "count_tokens": "POST /v1/messages/count_tokens",
                "models": "GET /v1/models",
                "docs": "/v1/docs" if settings.docs_enabled else None,
                "openapi": "/v1/openapi.json" if settings.docs_enabled else None,
            },
        }
        if not settings.hide_internal_details:
            index["routing_policy"] = {
                "auto_model": settings.default_model,
                "auto_order": settings.provider_order_list,
                "primary_provider": "kilo",
                "primary_note": "keyless Kilo Gateway free models: tools, large context, no key",
                "fallbacks": ["pollinations", "aihorde", "freecode"],
                "pollinations_fallback": (
                    "compacts large prompts under the free 16k cap and waits out its 45s window"
                ),
                "greeting_fast_path": "local, no provider request",
            }
        return index

    if boot_settings.docs_enabled:

        @app.get("/v1/openapi.json", include_in_schema=False)
        async def v1_openapi() -> Dict[str, Any]:
            schema = app.openapi()
            if boot_settings.hide_internal_details:
                paths: Dict[str, Any] = {}
                for path, ops in (schema.get("paths") or {}).items():
                    if path != "/v1" and not (
                        path.startswith("/v1/")
                        and path not in ("/v1/openapi.json", "/v1/docs")
                    ):
                        continue
                    clean_ops: Dict[str, Any] = {}
                    for method, operation in (ops or {}).items():
                        if not isinstance(operation, dict):
                            continue
                        clean_ops[method] = {
                            key: value
                            for key, value in operation.items()
                            if key not in ("description", "summary", "examples", "example", "externalDocs")
                        }
                    paths[path] = clean_ops
                public: Dict[str, Any] = {
                    "openapi": schema.get("openapi") or "3.1.0",
                    "info": {
                        "title": "Aipetros AI API",
                        "version": __version__,
                        "description": public_description,
                    },
                    "paths": paths,
                }
                if isinstance(schema.get("components"), dict):
                    public["components"] = schema["components"]
                return public
            public = dict(schema)
            public["paths"] = {
                path: ops
                for path, ops in (schema.get("paths") or {}).items()
                if path == "/v1" or (path.startswith("/v1/") and path != "/v1/openapi.json")
            }
            return public

        @app.get("/v1/docs", include_in_schema=False)
        async def v1_docs() -> HTMLResponse:
            return get_swagger_ui_html(
                openapi_url="/v1/openapi.json",
                title=(
                    "Aipetros AI API — Docs"
                    if boot_settings.hide_internal_details
                    else "Petros Token Pools — API"
                ),
            )

    @app.get("/health")
    async def health(request: Request) -> Dict[str, Any]:
        settings = _settings_of(request)
        pool: ProviderPool = request.app.state.pool
        store: StateStore = request.app.state.store
        await pool.keyring.refresh()
        redis_ok = await store.ping()
        configured = sum(1 for provider in pool.providers.values() if provider.configured)
        registered = sum(len(provider.models()) for provider in pool.providers.values())
        if settings.hide_internal_details:
            return {
                "status": "ok",
                "service": ASSISTANT_NAME,
                "version": __version__,
                "uptime_s": int(time.time() - SERVICE_STARTED_AT),
            }
        return {
            "status": "ok",
            "service": settings.service_name,
            "version": __version__,
            "uptime_s": int(time.time() - SERVICE_STARTED_AT),
            "redis": "ok" if redis_ok else "unavailable",
            "providers": {"configured": configured, "total": len(pool.providers)},
            "models": {"registered": registered},
        }

    @app.get("/v1/models")
    async def list_models(
        request: Request, auth: AuthContext = Depends(require_api_key)
    ) -> Dict[str, Any]:
        """List the configured models (keyless Kilo Gateway free models first)."""
        settings = _settings_of(request)
        pool: ProviderPool = request.app.state.pool
        await pool.keyring.refresh()
        return {"object": "list", "data": safe_models(pool.model_catalog(), settings)}

    @app.post("/v1/chat/completions")
    async def chat_completions(
        request: Request, auth: AuthContext = Depends(require_api_key)
    ):
        """OpenAI-compatible chat completions; `petros-auto` routes to Kilo Gateway free models first."""
        settings = _settings_of(request)
        pool: ProviderPool = request.app.state.pool
        store: StateStore = request.app.state.store
        request_id = "req_" + uuid.uuid4().hex
        raw = await request.body()
        if len(raw) > max(1, int(settings.max_request_bytes)):
            raise ApiError(
                413,
                "request_too_large",
                "The request body is larger than this server accepts.",
                error_type="invalid_request_error",
            )
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001 - any malformed body is a 400
            raise ApiError(
                400,
                "invalid_request",
                "The request body is not valid JSON.",
                error_type="invalid_request_error",
            ) from None
        parsed = parse_chat_request(settings, payload)
        if (
            settings.hide_internal_details
            and parsed["model"] != settings.default_model
        ):
            raise ApiError(
                404,
                "model_not_found",
                f"The model '{parsed['model']}' does not exist.",
                error_type="invalid_request_error",
                param="model",
            )
        await _check_rate_limit(request, auth.key_id)
        decision = guard_decision(parsed["messages"], settings)
        if decision:
            return _local_openai_response(
                request_id=request_id,
                requested_model=parsed["model"],
                content=decision["content"],
                stream=parsed["stream"],
                settings=settings,
                local_model="guard",
            )
        if settings.guard_enabled:
            greeting = greeting_reply(parsed["messages"])
            if greeting:
                return _local_openai_response(
                    request_id=request_id,
                    requested_model=parsed["model"],
                    content=greeting,
                    stream=parsed["stream"],
                    settings=settings,
                    local_model="greeting",
                )
        fingerprint = _fingerprint(parsed)
        guarded_messages = apply_guard(parsed["messages"], settings)
        idempotency_key = _idempotency_key(request)
        idem_storage_key: Optional[str] = None
        if idempotency_key and not parsed["stream"]:
            idem_storage_key = store.key(
                "idem:"
                + _idempotency_scope(auth.key_id)
                + ":"
                + hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
            )
            stored = await store.get_json(idem_storage_key)
            if isinstance(stored, dict):
                if str(stored.get("fingerprint") or "") != fingerprint:
                    raise ApiError(
                        409,
                        "idempotency_conflict",
                        "This Idempotency-Key was already used with a different request.",
                        error_type="invalid_request_error",
                        param="Idempotency-Key",
                    )
                stored_body = stored.get("body") if isinstance(stored.get("body"), dict) else {}
                return JSONResponse(
                    status_code=int(stored.get("status_code") or 200),
                    content=stored_body,
                    headers={"Idempotency-Replayed": "true", "x-request-id": request_id},
                )
        if parsed["stream"]:
            generator = sanitize_stream(
                pool.stream_chat(
                    requested_model=parsed["model"],
                    messages=guarded_messages,
                    temperature=parsed["temperature"],
                    max_tokens=parsed["max_tokens"],
                    request_id=request_id,
                    api_key_id=auth.key_id,
                    tools=parsed.get("tools"),
                    tool_choice=parsed.get("tool_choice"),
                ),
                parsed["model"],
                settings,
            )
            first_chunk = await generator.__anext__()

            async def sse_events() -> AsyncIterator[str]:
                try:
                    yield _sse(first_chunk)
                    async for chunk in generator:
                        yield _sse(chunk)
                    yield "data: [DONE]\n\n"
                except PoolError as exc:
                    log.info("stream error request=%s code=%s", request_id, exc.code)
                    yield _sse({"error": exc.body()["error"]})
                    yield "data: [DONE]\n\n"
                except Exception:  # noqa: BLE001 - never leak an internal trace to the client
                    log.exception("stream failed request=%s", request_id)
                    yield _sse(
                        {
                            "error": {
                                "message": "The stream was interrupted.",
                                "type": "api_error",
                                "param": None,
                                "code": "stream_error",
                            }
                        }
                    )
                    yield "data: [DONE]\n\n"
                finally:
                    try:
                        await generator.aclose()
                    except Exception:  # noqa: BLE001
                        pass

            headers = {
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "x-request-id": request_id,
            }
            return StreamingResponse(sse_events(), media_type="text/event-stream", headers=headers)
        body = await pool.complete_chat(
            requested_model=parsed["model"],
            messages=guarded_messages,
            temperature=parsed["temperature"],
            max_tokens=parsed["max_tokens"],
            request_id=request_id,
            api_key_id=auth.key_id,
            tools=parsed.get("tools"),
            tool_choice=parsed.get("tool_choice"),
        )
        body = sanitize_completion_body(body, parsed["model"], settings)
        if idem_storage_key:
            await store.set_json(
                idem_storage_key,
                {"fingerprint": fingerprint, "status_code": 200, "body": body},
                ttl=max(1, int(settings.idempotency_ttl_s)),
            )
        return JSONResponse(status_code=200, content=body, headers={"x-request-id": request_id})

    @app.post("/v1/messages")
    async def anthropic_messages(
        request: Request, auth: AuthContext = Depends(require_api_key)
    ):
        """Anthropic Messages API for Claude Code (open gateway; no key needed).

        The request is translated to the OpenAI-shaped pool request, and the
        pool's answer back to Anthropic message objects or SSE events.
        """
        settings = _settings_of(request)
        pool: ProviderPool = request.app.state.pool
        request_id = "req_" + uuid.uuid4().hex
        try:
            raw = await request.body()
            if len(raw) > max(1, int(settings.max_request_bytes)):
                return JSONResponse(
                    status_code=413,
                    content=anthropic_error_body(
                        "request_too_large",
                        "The request body is larger than this server accepts.",
                    ),
                )
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except Exception:  # noqa: BLE001 - any malformed body is a 400
                return JSONResponse(
                    status_code=400,
                    content=anthropic_error_body(
                        "invalid_request_error", "The request body is not valid JSON."
                    ),
                )
            parsed = parse_anthropic_request(settings, payload)
            requested_model = parsed["model"]
            await pool.keyring.refresh()
            known = pool._known_models()
            if settings.hide_internal_details:
                pool_model = settings.default_model
            else:
                pool_model = (
                    requested_model
                    if requested_model == settings.default_model or requested_model in known
                    else settings.default_model
                )
            await _check_rate_limit(request, auth.key_id)
            decision = guard_decision(parsed["messages"], settings)
            if decision:
                return _anthropic_local_response(
                    requested_model=requested_model,
                    content=decision["content"],
                    request_id=request_id,
                    stream=bool(parsed["stream"]),
                    settings=settings,
                    local_model="guard",
                )
            greeting = greeting_reply(parsed["messages"])
            if greeting:
                return _anthropic_local_response(
                    requested_model=requested_model,
                    content=greeting,
                    request_id=request_id,
                    stream=bool(parsed["stream"]),
                    settings=settings,
                    local_model="greeting",
                )
            guarded_messages = apply_guard(parsed["messages"], settings)
            if parsed["stream"]:
                generator = sanitize_stream(
                    pool.stream_chat(
                        requested_model=pool_model,
                        messages=guarded_messages,
                        temperature=parsed["temperature"],
                        max_tokens=parsed["max_tokens"],
                        request_id=request_id,
                        api_key_id=auth.key_id,
                        tools=parsed.get("tools"),
                        tool_choice=parsed.get("tool_choice"),
                    ),
                    requested_model,
                    settings,
                )
                first_chunk = await generator.__anext__()
                translator = AnthropicStreamTranslator(requested_model)

                async def anthropic_events() -> AsyncIterator[str]:
                    try:
                        for line in translator.start():
                            yield line
                        for line in translator.feed(first_chunk):
                            yield line
                        async for chunk in generator:
                            for line in translator.feed(chunk):
                                yield line
                        for line in translator.finish():
                            yield line
                    except PoolError as exc:
                        yield anthropic_sse_event(
                            "error",
                            {
                                "error": {
                                    "type": anthropic_error_type(exc.status_code, exc.code),
                                    "message": exc.message,
                                }
                            },
                        )
                    except Exception:  # noqa: BLE001 - never leak an internal trace
                        log.exception("anthropic stream failed request=%s", request_id)
                        yield anthropic_sse_event(
                            "error",
                            {
                                "error": {
                                    "type": "api_error",
                                    "message": "The stream was interrupted.",
                                }
                            },
                        )
                    finally:
                        try:
                            await generator.aclose()
                        except Exception:  # noqa: BLE001
                            pass

                headers = {
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                    "x-request-id": request_id,
                    "request-id": request_id,
                }
                return StreamingResponse(
                    anthropic_events(), media_type="text/event-stream", headers=headers
                )
            body = await pool.complete_chat(
                requested_model=pool_model,
                messages=guarded_messages,
                temperature=parsed["temperature"],
                max_tokens=parsed["max_tokens"],
                request_id=request_id,
                api_key_id=auth.key_id,
                tools=parsed.get("tools"),
                tool_choice=parsed.get("tool_choice"),
            )
            body = sanitize_completion_body(body, requested_model, settings)
            message = completion_to_anthropic(body, requested_model)
            return JSONResponse(
                status_code=200,
                content=message,
                headers={"x-request-id": request_id, "request-id": request_id},
            )
        except AnthropicRequestError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content=anthropic_error_body(exc.error_type, exc.message),
            )
        except PoolError as exc:
            headers = {"x-request-id": request_id}
            if exc.retry_after:
                headers["retry-after"] = str(int(exc.retry_after))
            return JSONResponse(
                status_code=exc.status_code,
                content=anthropic_error_body(
                    anthropic_error_type(exc.status_code, exc.code), exc.message
                ),
                headers=headers,
            )
        except ApiError as exc:
            headers = dict(exc.headers or {})
            headers["x-request-id"] = request_id
            return JSONResponse(
                status_code=exc.status_code,
                content=anthropic_error_body(
                    anthropic_error_type(exc.status_code, exc.code), exc.message
                ),
                headers=headers,
            )

    @app.post("/v1/messages/count_tokens")
    async def anthropic_count_tokens(
        request: Request, auth: AuthContext = Depends(require_api_key)
    ) -> Dict[str, Any]:
        """An approximate input-token count for Anthropic clients (Claude Code)."""
        try:
            raw = await request.body()
            payload = json.loads(raw.decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            payload = {}
        return {"input_tokens": estimate_anthropic_tokens(payload)}

    # -- operator API (admin token only, fail-closed) ----------------------
    @app.get("/admin/usage")
    async def admin_usage(request: Request, _admin: None = Depends(require_admin)) -> Dict[str, Any]:
        pool: ProviderPool = request.app.state.pool
        store: StateStore = request.app.state.store
        snapshot = await pool.admin_usage()
        snapshot["redis"] = "ok" if store.redis_ok else "unavailable"
        return snapshot

    @app.get("/admin/health")
    async def admin_health(request: Request, _admin: None = Depends(require_admin)) -> Dict[str, Any]:
        pool: ProviderPool = request.app.state.pool
        store: StateStore = request.app.state.store
        snapshot = await pool.admin_health()
        snapshot["redis"] = "ok" if store.redis_ok else "unavailable"
        return snapshot

    @app.get("/admin/connect")
    async def admin_connect(request: Request, _admin: None = Depends(require_admin)) -> Dict[str, Any]:
        """Connection details for the operator: base path, env API key and models."""
        settings = _settings_of(request)
        pool: ProviderPool = request.app.state.pool
        store: StateStore = request.app.state.store
        await pool.keyring.refresh()
        env_keys = settings.api_key_list
        managed = await KeyManager(settings, store).list()
        models = [
            str(item.get("id"))
            for item in pool.model_catalog()
            if isinstance(item, dict) and item.get("id")
        ]
        return {
            "ok": True,
            "api_base": "/v1",
            "api_key": env_keys[0] if env_keys else "",
            "env_key_count": len(env_keys),
            "managed_keys": managed,
            "default_model": settings.default_model,
            "models": models,
        }

    # -- management panel (static shell + operator endpoints) --------------
    admin_html_path = Path(__file__).with_name("admin.html")
    ai_admin_html_path = Path(__file__).with_name("ai_admin.html")

    @app.get("/admin", include_in_schema=False)
    @app.get("/admin/", include_in_schema=False)
    async def admin_page() -> HTMLResponse:
        try:
            html = admin_html_path.read_text(encoding="utf-8")
        except OSError:
            html = (
                "<!doctype html><meta charset='utf-8'><title>Petros Token Pools</title>"
                "<body style='font-family:system-ui;background:#080c16;color:#e6edf7;padding:40px'>"
                "<h1>Petros Token Pools</h1><p>The admin panel file is missing.</p></body>"
            )
        return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})

    @app.get("/ai-admin", include_in_schema=False)
    @app.get("/ai-admin/", include_in_schema=False)
    async def ai_admin_page() -> HTMLResponse:
        try:
            html = ai_admin_html_path.read_text(encoding="utf-8")
        except OSError:
            html = (
                "<!doctype html><meta charset='utf-8'><title>AI API keys</title>"
                "<body style='font-family:system-ui;background:#080c16;color:#e6edf7;padding:40px'>"
                "<h1>AI API keys</h1><p>The AI key manager page is missing.</p></body>"
            )
        return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})

    provider_keys_router = APIRouter(dependencies=[Depends(require_admin)])

    @provider_keys_router.get("/provider-keys")
    async def list_provider_keys(request: Request) -> Dict[str, Any]:
        settings = _settings_of(request)
        pool: ProviderPool = request.app.state.pool
        env_keys = {name: provider.key for name, provider in pool.providers.items()}
        keyless = {
            name: bool(getattr(provider, "keyless", False))
            for name, provider in pool.providers.items()
        }
        rows = await pool.keyring.list_providers(env_keys, keyless)
        titles = {name: pool.providers[name].title for name in KEY_PROVIDERS if name in pool.providers}
        return {
            "ok": True,
            "providers": [
                {**row, "title": titles.get(row["provider"], row["provider"])} for row in rows
            ],
            "cooldown_seconds": float(settings.key_cooldown_seconds),
            "rotation": "automatic",
        }

    @provider_keys_router.post("/provider-keys")
    async def add_provider_key(
        request: Request, payload: Dict[str, Any] = Body(default={})
    ) -> JSONResponse:
        pool: ProviderPool = request.app.state.pool
        body = payload if isinstance(payload, dict) else {}
        provider = str(body.get("provider") or "").strip().lower()
        label = body.get("label")
        secret = body.get("key")
        if provider not in KEY_PROVIDERS:
            raise ApiError(
                400,
                "invalid_request",
                f"'provider' must be one of: {', '.join(KEY_PROVIDERS)}.",
                error_type="invalid_request_error",
                param="provider",
            )
        if not isinstance(secret, str) or not secret.strip():
            raise ApiError(
                400,
                "invalid_request",
                "'key' is required.",
                error_type="invalid_request_error",
                param="key",
            )
        try:
            record = await pool.keyring.add_key(provider, str(label or ""), secret)
        except ValueError as exc:
            raise ApiError(
                400, "invalid_request", str(exc), error_type="invalid_request_error", param="key"
            ) from None
        return JSONResponse(status_code=201, content={"ok": True, "record": record})

    @provider_keys_router.delete("/provider-keys/{provider}/{key_id}")
    async def delete_provider_key(
        provider: str, key_id: str, request: Request
    ) -> Dict[str, Any]:
        pool: ProviderPool = request.app.state.pool
        try:
            removed = await pool.keyring.delete_key(provider.strip().lower(), key_id)
        except ValueError as exc:
            raise ApiError(
                400, "invalid_request", str(exc), error_type="invalid_request_error", param="id"
            ) from None
        if not removed:
            raise ApiError(
                404,
                "key_not_found",
                "That provider key does not exist.",
                error_type="invalid_request_error",
            )
        return {"ok": True, "removed": key_id}

    @provider_keys_router.post("/provider-keys/{provider}/{key_id}/reset")
    async def reset_provider_key(
        provider: str, key_id: str, request: Request
    ) -> Dict[str, Any]:
        pool: ProviderPool = request.app.state.pool
        reset = await pool.keyring.reset_key(provider.strip().lower(), key_id)
        if not reset:
            raise ApiError(
                404,
                "key_not_found",
                "That provider key does not exist or was not exhausted.",
                error_type="invalid_request_error",
            )
        return {"ok": True, "reset": key_id}

    app.include_router(provider_keys_router, prefix="/admin")
    app.include_router(provider_keys_router, prefix="/ai-admin/api")

    @app.get("/admin/keys")
    async def admin_list_keys(request: Request, _admin: None = Depends(require_admin)) -> Dict[str, Any]:
        settings = _settings_of(request)
        store: StateStore = request.app.state.store
        return {
            "ok": True,
            "keys": await KeyManager(settings, store).list(),
            "env_key_count": len(settings.api_key_list),
            "prefix": KEY_PREFIX,
        }

    @app.post("/admin/keys")
    async def admin_create_key(
        request: Request,
        payload: Dict[str, Any] = Body(default={}),
        _admin: None = Depends(require_admin),
    ) -> JSONResponse:
        settings = _settings_of(request)
        store: StateStore = request.app.state.store
        label = payload.get("label") if isinstance(payload, dict) else ""
        record, token = await KeyManager(settings, store).create(str(label or ""))
        return JSONResponse(status_code=201, content={"ok": True, "key": token, "record": record})

    @app.delete("/admin/keys/{key_id}")
    async def admin_revoke_key(
        key_id: str, request: Request, _admin: None = Depends(require_admin)
    ) -> Dict[str, Any]:
        settings = _settings_of(request)
        store: StateStore = request.app.state.store
        revoked = await KeyManager(settings, store).revoke(key_id)
        if not revoked:
            raise ApiError(
                404,
                "key_not_found",
                "That API key does not exist.",
                error_type="invalid_request_error",
            )
        return {"ok": True, "revoked": key_id}

    @app.get("/admin/quotas")
    async def admin_list_quotas(
        request: Request, _admin: None = Depends(require_admin)
    ) -> Dict[str, Any]:
        pool: ProviderPool = request.app.state.pool
        return {"ok": True, "day": utc_day(), "quotas": await pool.quota.limits_view()}

    @app.put("/admin/quotas")
    async def admin_set_quotas(
        request: Request,
        payload: Dict[str, Any] = Body(default={}),
        _admin: None = Depends(require_admin),
    ) -> Dict[str, Any]:
        pool: ProviderPool = request.app.state.pool
        body = payload if isinstance(payload, dict) else {}
        updates_raw = body.get("updates") if isinstance(body.get("updates"), dict) else body
        updates: Dict[str, Dict[str, Optional[int]]] = {}
        for name, limits in updates_raw.items():
            provider = str(name).strip().lower()
            if not provider or not isinstance(limits, dict):
                raise ApiError(
                    400,
                    "invalid_request",
                    "Send limits per provider as an object, for example {\"pollinations\": {\"requests\": 50}}.",
                    error_type="invalid_request_error",
                    param="quotas",
                )
            if provider not in PROVIDER_NAMES:
                raise ApiError(
                    400,
                    "invalid_request",
                    f"Unknown provider '{provider}'.",
                    error_type="invalid_request_error",
                    param=provider,
                )
            entry: Dict[str, Optional[int]] = {}
            for kind in ("requests", "tokens"):
                if kind not in limits:
                    continue
                value = limits[kind]
                if value is None:
                    entry[kind] = None
                    continue
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ApiError(
                        400,
                        "invalid_request",
                        f"{provider}.{kind} must be a non-negative integer or null.",
                        error_type="invalid_request_error",
                        param=f"{provider}.{kind}",
                    )
                entry[kind] = int(value)
            if entry:
                updates[provider] = entry
        await pool.quota.set_limits(updates)
        return {"ok": True, "day": utc_day(), "quotas": await pool.quota.limits_view()}

    @app.post("/admin/circuits/reset")
    async def admin_reset_circuits(
        request: Request,
        payload: Dict[str, Any] = Body(default={}),
        _admin: None = Depends(require_admin),
    ) -> Dict[str, Any]:
        pool: ProviderPool = request.app.state.pool
        raw_provider = payload.get("provider") if isinstance(payload, dict) else None
        provider: Optional[str] = None
        if raw_provider not in (None, ""):
            provider = str(raw_provider).strip().lower()
            if provider not in PROVIDER_NAMES:
                raise ApiError(
                    400,
                    "invalid_request",
                    f"Unknown provider '{provider}'.",
                    error_type="invalid_request_error",
                    param="provider",
                )
        return {"ok": True, "reset": await pool.health.reset(provider)}

    @app.post("/admin/chat")
    async def admin_chat(
        request: Request,
        payload: Dict[str, Any] = Body(default={}),
        _admin: None = Depends(require_admin),
    ) -> Dict[str, Any]:
        settings = _settings_of(request)
        pool: ProviderPool = request.app.state.pool
        parsed = parse_chat_request(settings, payload)
        if parsed["stream"]:
            raise ApiError(
                400,
                "invalid_request",
                "The operator playground answers without streaming.",
                error_type="invalid_request_error",
                param="stream",
            )
        decision = guard_decision(parsed["messages"], settings)
        if decision:
            request_id = "req_" + uuid.uuid4().hex
            return _local_openai_body(
                request_id=request_id,
                requested_model=parsed["model"],
                content=decision["content"],
                stream=False,
                settings=settings,
                local_model="guard",
            )
        guarded_messages = apply_guard(parsed["messages"], settings)
        body = await pool.complete_chat(
            requested_model=parsed["model"],
            messages=guarded_messages,
            temperature=parsed["temperature"],
            max_tokens=parsed["max_tokens"],
            request_id="req_" + uuid.uuid4().hex,
            api_key_id="admin",
            tools=parsed.get("tools"),
            tool_choice=parsed.get("tool_choice"),
        )
        return sanitize_completion_body(body, parsed["model"], settings)

    return app


app = create_app()
