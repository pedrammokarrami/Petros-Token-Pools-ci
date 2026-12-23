"""Petros Token Pools HTTP API: an OpenAI-compatible AI API provider.

Endpoints:
  POST /v1/chat/completions   (streaming SSE and non-streaming)
  GET  /v1/models
  GET  /health                (public liveness, sanitized)
  GET  /admin/usage           (operator, X-Admin-Token)
  GET  /admin/health          (operator, X-Admin-Token)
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
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx
from fastapi import Body, Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .config import Settings, get_settings
from .pool import PoolError, ProviderPool
from .store import StateStore

log = logging.getLogger(__name__)

SERVICE_STARTED_AT = time.time()
_IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._-]{8,96}$")
_ALLOWED_ROLES = {"system", "developer", "user", "assistant"}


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
) -> AuthContext:
    """Standard Bearer API-key authentication for the public /v1 API."""
    settings = _settings_of(request)
    keys = settings.api_key_list
    if not keys:
        environment = (settings.environment or "production").strip().lower()
        if environment in ("development", "dev") and bool(settings.allow_anonymous):
            return AuthContext(key_id="anonymous", label="anonymous")
        raise ApiError(
            401,
            "api_key_not_configured",
            "API key authentication is not configured on this server.",
            error_type="invalid_request_error",
        )
    header = (authorization or "").strip()
    if not header:
        raise ApiError(
            401,
            "invalid_api_key",
            "You didn't provide an API key. Send it in the Authorization: Bearer header.",
            error_type="invalid_request_error",
        )
    scheme, _, token = header.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise ApiError(401, "invalid_api_key", "Incorrect API key provided.", error_type="invalid_request_error")
    if not any(hmac.compare_digest(token, key) for key in keys):
        raise ApiError(401, "invalid_api_key", "Incorrect API key provided.", error_type="invalid_request_error")
    key_id = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
    return AuthContext(key_id=key_id, label=key_id)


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


def _content_text(content: Any, index: int) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                kind = part.get("type")
                if kind in (None, "text", "input_text"):
                    value = part.get("text")
                    if isinstance(value, str):
                        parts.append(value)
                else:
                    raise ApiError(
                        400,
                        "invalid_request",
                        "Only text content parts are supported.",
                        error_type="invalid_request_error",
                        param=f"messages[{index}].content",
                    )
            else:
                raise ApiError(
                    400,
                    "invalid_request",
                    "messages content parts must be objects or strings.",
                    error_type="invalid_request_error",
                    param=f"messages[{index}].content",
                )
        return "\n".join(parts)
    if content is None:
        return ""
    raise ApiError(
        400,
        "invalid_request",
        "messages content must be a string or an array of text parts.",
        error_type="invalid_request_error",
        param=f"messages[{index}].content",
    )


def _normalize_messages(raw: Any, settings: Settings) -> List[Dict[str, str]]:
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
    messages: List[Dict[str, str]] = []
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
                f"messages[{index}].role must be system, developer, user or assistant.",
                error_type="invalid_request_error",
                param=f"messages[{index}].role",
            )
        if role == "developer":
            role = "system"
        text = _content_text(item.get("content"), index)
        if not text.strip():
            raise ApiError(
                400,
                "invalid_request",
                f"messages[{index}].content must not be empty.",
                error_type="invalid_request_error",
                param=f"messages[{index}].content",
            )
        total_chars += len(text)
        messages.append({"role": role, "content": text})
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
    return {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": bool(stream),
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


def _fingerprint(parsed: Dict[str, Any]) -> str:
    canonical = json.dumps(
        {
            "model": parsed["model"],
            "messages": parsed["messages"],
            "temperature": parsed["temperature"],
            "max_tokens": parsed["max_tokens"],
        },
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

    app = FastAPI(
        title="Petros Token Pools",
        version=__version__,
        description=(
            "OpenAI-compatible AI API provider: POST /v1/chat/completions (streaming and "
            "non-streaming), GET /v1/models. Provider keys stay on the server."
        ),
        lifespan=lifespan,
        docs_url="/docs" if boot_settings.docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if boot_settings.docs_enabled else None,
    )

    # -- error handlers (OpenAI-compatible error bodies) ------------------
    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.body(), headers=exc.headers)

    @app.exception_handler(PoolError)
    async def pool_error_handler(request: Request, exc: PoolError) -> JSONResponse:
        log.info("pool error code=%s status=%s", exc.code, exc.status_code)
        headers: Dict[str, str] = {}
        if exc.retry_after:
            headers["Retry-After"] = str(exc.retry_after)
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
    @app.get("/")
    async def root(request: Request) -> Dict[str, Any]:
        settings = _settings_of(request)
        return {
            "service": settings.service_name,
            "version": __version__,
            "api_base": "/v1",
            "docs": "/docs" if settings.docs_enabled else None,
            "health": "/health",
        }

    @app.get("/health")
    async def health(request: Request) -> Dict[str, Any]:
        settings = _settings_of(request)
        pool: ProviderPool = request.app.state.pool
        store: StateStore = request.app.state.store
        redis_ok = await store.ping()
        configured = sum(1 for provider in pool.providers.values() if provider.configured)
        registered = sum(len(provider.models()) for provider in pool.providers.values())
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
        pool: ProviderPool = request.app.state.pool
        return {"object": "list", "data": pool.model_catalog()}

    @app.post("/v1/chat/completions")
    async def chat_completions(
        request: Request, auth: AuthContext = Depends(require_api_key)
    ):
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
        await _check_rate_limit(request, auth.key_id)
        idempotency_key = _idempotency_key(request)
        fingerprint = _fingerprint(parsed)
        idem_storage_key: Optional[str] = None
        if idempotency_key and not parsed["stream"]:
            idem_storage_key = store.key(
                "idem:" + auth.key_id + ":" + hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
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
            generator = pool.stream_chat(
                requested_model=parsed["model"],
                messages=parsed["messages"],
                temperature=parsed["temperature"],
                max_tokens=parsed["max_tokens"],
                request_id=request_id,
                api_key_id=auth.key_id,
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
            messages=parsed["messages"],
            temperature=parsed["temperature"],
            max_tokens=parsed["max_tokens"],
            request_id=request_id,
            api_key_id=auth.key_id,
        )
        if idem_storage_key:
            await store.set_json(
                idem_storage_key,
                {"fingerprint": fingerprint, "status_code": 200, "body": body},
                ttl=max(1, int(settings.idempotency_ttl_s)),
            )
        return JSONResponse(status_code=200, content=body, headers={"x-request-id": request_id})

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

    return app


app = create_app()
