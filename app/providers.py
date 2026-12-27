"""Provider integrations (server-side only) and their verified model registry.

Both providers speak the OpenAI-compatible chat-completions protocol. The
NVIDIA registry holds only the 7 models that answered a real verification run
on 2026-12-22 (one call per model, max_tokens=16, temperature=0); nothing is
marked verified without a real call. Live health is tracked separately by the
pool (circuit state and model status), never assumed.

Keys are read from settings / environment, sent only in the upstream
Authorization header, and any error text kept or returned is scrubbed by
redact_secrets().
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import httpx

from .config import Settings
from .utils import redact_secrets

log = logging.getLogger(__name__)

DEEPSEEK = "deepseek"
NVIDIA = "nvidia"
GEMINI = "gemini"
OPENROUTER = "openrouter"
POLLINATIONS = "pollinations"
POLLINATIONS_GATEWAY = "pollinations_gateway"
DUCKDUCKGO = "duckduckgo"
AIFREE = "aifreeforever"
AIHORDE = "aihorde"
FREE_GATEWAY = "freegateway"
FREE_CODE = "freecode"
KILO = "kilo"
PROVIDER_NAMES: Tuple[str, ...] = (
    DEEPSEEK,
    NVIDIA,
    GEMINI,
    OPENROUTER,
    POLLINATIONS,
    POLLINATIONS_GATEWAY,
    DUCKDUCKGO,
    AIFREE,
    AIHORDE,
    FREE_GATEWAY,
    FREE_CODE,
    KILO,
)

# Browser-like User-Agent strings for the keyless sites that expect a browser.
USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1",
)
AIFREE_PATH = "/api/generate-ai-answer-openrouter"
MAX_RETRY_AFTER_S = 86_400

USAGE_FIELDS: Tuple[str, ...] = (
    "prompt_tokens",
    "completion_tokens",
    "reasoning_tokens",
    "cached_tokens",
    "total_tokens",
)
COUNTER_FIELDS: Tuple[str, ...] = USAGE_FIELDS + ("cache_miss_tokens",)

# Failure classification used by the circuit breaker.
PERSISTENT_CLASSES = {
    "account_404",
    "model_404",
    "endpoint_404",
    "degraded_400",
    "safety_503",
    "not_listed",
}
PROVIDER_LEVEL_CLASSES = {"auth", "balance", "forbidden"}
TRANSIENT_CLASSES = {
    "timeout",
    "network",
    "rate_limited",
    "server_error",
    "generation_failed",
    "empty_response",
}
REQUEST_CLASSES = {"invalid_request", "content_blocked"}

# ---------------------------------------------------------------------------
# NVIDIA registry: the 7 models verified on 2026-12-22 with a real call.
# The baseline numbers are historical test measurements, not a quota.
# ---------------------------------------------------------------------------
NVIDIA_VERIFIED_AT = "2026-12-22"
NVIDIA_VERIFY_NOTE = (
    "Registry verified on 2026-12-22 with one real non-streaming call per model "
    "(max_tokens=16, temperature=0). Live health is tracked per request."
)


def _baseline(
    prompt: int,
    completion: int,
    reasoning: int,
    cached: int,
    total: int,
    elapsed_ms: int,
    visible_reply: str,
) -> Dict[str, Any]:
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "reasoning_tokens": reasoning,
        "cached_tokens": cached,
        "total_tokens": total,
        "elapsed_ms": elapsed_ms,
        "visible_reply": visible_reply,
    }


NVIDIA_ACTIVE_MODELS: Tuple[Dict[str, Any], ...] = (
    {
        "model": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
        "capabilities": {
            "chat": True,
            "reasoning": True,
            "visible_text": "empty_at_16_tokens",
            "streaming": "unverified",
            "vision": "unverified",
        },
        "baseline": _baseline(23, 16, 16, 0, 39, 415, ""),
    },
    {
        "model": "nvidia/nemotron-3-ultra-550b-a55b",
        "capabilities": {
            "chat": True,
            "reasoning": True,
            "visible_text": "verified",
            "streaming": "unverified",
            "vision": "unverified",
        },
        "baseline": _baseline(23, 16, 14, 0, 39, 902, "ok"),
    },
    {
        "model": "nvidia/nemotron-3.5-lightning-30b-a3b",
        "capabilities": {
            "chat": True,
            "reasoning": True,
            "visible_text": "empty_at_16_tokens",
            "streaming": "unverified",
            "vision": "unverified",
        },
        "baseline": _baseline(23, 16, 16, 0, 39, 556, ""),
    },
    {
        "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "capabilities": {
            "chat": True,
            "reasoning": True,
            "visible_text": "empty_at_16_tokens",
            "streaming": "unverified",
            "vision": "unverified",
        },
        "baseline": _baseline(23, 16, 16, 0, 39, 721, ""),
    },
    {
        "model": "qwen/qwen4-35b-a3b",
        "capabilities": {
            "chat": True,
            "reasoning": True,
            "visible_text": "empty_at_16_tokens",
            "streaming": "unverified",
            "vision": "unverified",
        },
        "baseline": _baseline(29, 16, 16, 0, 45, 961, ""),
    },
    {
        "model": "poolside/laguna-xs-2.1",
        "capabilities": {
            "chat": True,
            "reasoning": False,
            "visible_text": "verified",
            "streaming": "unverified",
            "vision": "unverified",
        },
        "baseline": _baseline(50, 2, 0, 48, 52, 1005, "ok"),
    },
    {
        "model": "thinkingmachines/inkling-2-small",
        "capabilities": {
            "chat": True,
            "reasoning": True,
            "visible_text": "empty_at_16_tokens",
            "streaming": "unverified",
            "vision": "unverified",
        },
        "baseline": _baseline(22, 16, 14, 0, 38, 16242, ""),
    },
)


def _int(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


@dataclass
class ModelSpec:
    provider: str
    model: str
    capabilities: Dict[str, Any] = field(default_factory=dict)
    baseline: Dict[str, Any] = field(default_factory=dict)
    registry_note: str = ""


def nvidia_model_specs() -> List[ModelSpec]:
    return [
        ModelSpec(
            provider=NVIDIA,
            model=spec["model"],
            capabilities=dict(spec["capabilities"]),
            baseline=dict(spec["baseline"]),
            registry_note=f"verified-{NVIDIA_VERIFIED_AT}",
        )
        for spec in NVIDIA_ACTIVE_MODELS
    ]


def deepseek_model_spec(model: str) -> ModelSpec:
    return ModelSpec(
        provider=DEEPSEEK,
        model=model,
        capabilities={"chat": True, "reasoning": "provider-default", "streaming": True},
        baseline={},
        registry_note="configured",
    )


def nvidia_routes() -> List[str]:
    """The NVIDIA chat models in preference order (visible text first, then latency)."""

    def rank(spec: Dict[str, Any]) -> Tuple[int, int, str]:
        caps = spec.get("capabilities") or {}
        visible_first = 0 if caps.get("visible_text") == "verified" else 1
        baseline = spec.get("baseline") or {}
        return (visible_first, _int(baseline.get("elapsed_ms")), str(spec["model"]))

    return [spec["model"] for spec in sorted(NVIDIA_ACTIVE_MODELS, key=rank)]


def parse_usage(provider: str, raw: Any) -> Dict[str, int]:
    """Exact counters from the provider's own usage object (never estimated)."""
    usage = {name: 0 for name in COUNTER_FIELDS}
    if not isinstance(raw, dict):
        return usage
    prompt = _int(raw.get("prompt_tokens", raw.get("input_tokens")))
    completion = _int(raw.get("completion_tokens", raw.get("output_tokens")))
    total = _int(raw.get("total_tokens")) or (prompt + completion)
    completion_details = raw.get("completion_tokens_details") or raw.get("output_tokens_details") or {}
    if not isinstance(completion_details, dict):
        completion_details = {}
    prompt_details = raw.get("prompt_tokens_details") or {}
    if not isinstance(prompt_details, dict):
        prompt_details = {}
    cached = _int(
        raw.get(
            "prompt_cache_hit_tokens",
            raw.get("cache_read_input_tokens", prompt_details.get("cached_tokens")),
        )
    )
    usage.update(
        {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": total,
            "reasoning_tokens": _int(
                completion_details.get(
                    "reasoning_tokens", completion_details.get("thinking_tokens")
                )
            ),
            "cached_tokens": cached,
            "cache_miss_tokens": _int(raw.get("prompt_cache_miss_tokens")),
        }
    )
    return usage


def classify_failure(status: int, error_text: str, timed_out: bool = False) -> str:
    text = (error_text or "").lower()
    status = int(status or 0)
    if timed_out:
        return "timeout"
    if status == 200:
        if "failed" in text or "error" in text:
            return "generation_failed"
        return ""
    if status == 0:
        return "network"
    if status == 401:
        return "auth"
    if status == 402:
        if "free limit" in text or "retry after" in text:
            return "rate_limited"
        return "balance"
    if status == 403:
        return "forbidden"
    if status == 408:
        return "timeout"
    if status == 429:
        return "rate_limited"
    if status == 404:
        if "not found for account" in text or "not found in account" in text:
            return "account_404"
        if "page not found" in text or "404 page" in text:
            return "endpoint_404"
        return "model_404"
    if status == 400:
        if "degraded" in text:
            return "degraded_400"
        if "content" in text and "risk" in text:
            return "content_blocked"
        return "invalid_request"
    if status == 503 and "safety" in text:
        return "safety_503"
    if status >= 500:
        return "server_error"
    if 200 <= status < 300:
        return ""
    return f"http_{status}"


def upstream_error_text(data: Any, fallback: str, status: int) -> str:
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            text = err.get("message") or err.get("code") or ""
            if text:
                return redact_secrets(str(text))[:300]
        elif isinstance(err, str) and err.strip():
            return redact_secrets(err)[:300]
        detail = data.get("detail") or data.get("message")
        if isinstance(detail, str) and detail.strip():
            return redact_secrets(detail)[:300]
    return redact_secrets(fallback or f"HTTP {status}")[:300]


def message_text(value: Any) -> str:
    """The text of an OpenAI message content (string or text parts)."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: List[str] = []
        for part in value:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    if value is None:
        return ""
    return str(value)


def flatten_messages(messages: List[Dict[str, Any]]) -> str:
    """The conversation as one prompt for the sites that take a question only."""
    parts: List[str] = []
    for message in messages or []:
        role = str(message.get("role") or "user")
        content = message_text(message.get("content"))
        if not content:
            continue
        if role == "system":
            parts.append(f"System: {content}")
        elif role == "assistant":
            parts.append(f"Assistant: {content}")
        else:
            parts.append(content if len(messages) == 1 else f"User: {content}")
    return "\n\n".join(parts)


def text_only_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Messages with string content, for sites that cannot read content parts."""
    cleaned: List[Dict[str, str]] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        content = message_text(message.get("content")).strip()
        if not content:
            continue
        cleaned.append(
            {"role": str(message.get("role") or "user"), "content": content}
        )
    return cleaned


def first_image_file(messages: List[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    """The first data-URL image in an OpenAI content array as AIFreeForever's file."""
    for message in messages or []:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            raw = part.get("image_url")
            url = str((raw.get("url") if isinstance(raw, dict) else raw) or "")
            if url.startswith("data:image/") and ";base64," in url[:64]:
                header, data = url.split(";base64,", 1)
                return {
                    "data": data,
                    "type": header[len("data:") :] or "image/jpeg",
                    "name": "image.jpg",
                }
    return None


def configured_model_specs(
    provider: str,
    models: List[str],
    *,
    note: str = "configured",
    capabilities: Optional[Dict[str, Any]] = None,
) -> List[ModelSpec]:
    caps: Dict[str, Any] = {"chat": True, "streaming": True}
    if capabilities:
        caps.update(capabilities)
    return [
        ModelSpec(
            provider=provider,
            model=str(model).strip(),
            capabilities=dict(caps),
            baseline={},
            registry_note=note,
        )
        for model in models
        if str(model).strip()
    ]


def split_csv(raw: str) -> List[str]:
    return [item.strip() for item in (raw or "").split(",") if item.strip()]


def parse_retry_after(headers: Any) -> Optional[int]:
    """Seconds from an upstream Retry-After header (integer form only)."""
    if headers is None:
        return None
    try:
        raw = headers.get("retry-after")
    except Exception:  # noqa: BLE001
        return None
    if raw is None:
        return None
    try:
        seconds = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return None
    if seconds < 1:
        return None
    return min(seconds, MAX_RETRY_AFTER_S)


@dataclass
class CompletionResult:
    provider: str
    model: str
    ok: bool
    status: int
    elapsed_ms: int
    content: str = ""
    reasoning_content: str = ""
    finish_reason: str = ""
    usage: Dict[str, int] = field(default_factory=dict)
    error: str = ""
    error_class: str = ""
    retry_after: Optional[int] = None
    key_id: str = ""
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)

    def to_attempt(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "ok": self.ok,
            "status": self.status,
            "error_class": self.error_class,
            "elapsed_ms": self.elapsed_ms,
        }


class ProviderCallError(Exception):
    """A streaming call that failed before or during the upstream stream."""

    def __init__(
        self,
        error_class: str,
        status: int = 0,
        message: str = "",
        *,
        retry_after: Optional[int] = None,
        key_id: str = "",
    ) -> None:
        super().__init__(message or error_class)
        self.error_class = error_class or "unknown"
        self.status = int(status)
        self.message = message or error_class
        self.retry_after = retry_after
        self.key_id = key_id


@dataclass
class StreamEvent:
    kind: str  # "delta" | "usage" | "done"
    content: str = ""
    reasoning_content: str = ""
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    finish_reason: str = ""
    usage: Optional[Dict[str, int]] = None
    key_id: str = ""


class OpenAICompatibleProvider:
    """Shared chat-completions client for OpenAI-compatible providers."""

    name: str = ""
    title: str = ""
    endpoint: str = "/v1/chat/completions"
    keyless: bool = False
    supports_tools: bool = True
    keyring: Any = None

    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        self.settings = settings
        self.client = client

    @property
    def key(self) -> str:
        raise NotImplementedError

    @property
    def configured(self) -> bool:
        if self.key:
            return True
        return bool(self.keyring is not None and self.keyring.has_keys(self.name))

    async def resolve_key(self) -> Tuple[str, str]:
        """The (key_id, secret) to use for this call, from the panel key ring."""
        if self.keyring is not None:
            return await self.keyring.active_key(self.name, self.key)
        return (("env", self.key) if self.key else ("", ""))

    @property
    def base(self) -> str:
        raise NotImplementedError

    @property
    def default_timeout(self) -> float:
        raise NotImplementedError

    def send_stream_options(self) -> bool:
        return False

    def extra_payload(self) -> Dict[str, Any]:
        """Fields some OpenAI-compatible services accept besides the standard ones."""
        return {}

    def models(self) -> List[ModelSpec]:
        raise NotImplementedError

    def routes(self) -> List[str]:
        return [spec.model for spec in self.models()]

    def headers(self, key: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        use_key = self.key if key is None else key
        if use_key:
            headers["Authorization"] = f"Bearer {use_key}"
        return headers

    def build_payload(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        temperature: Optional[float],
        max_tokens: int,
        stream: bool,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": int(max_tokens),
            "stream": bool(stream),
        }
        if temperature is not None:
            payload["temperature"] = float(temperature)
        if tools:
            payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        if stream and self.send_stream_options():
            payload["stream_options"] = {"include_usage": True}
        payload.update(self.extra_payload())
        return payload

    async def complete(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        temperature: Optional[float],
        max_tokens: int,
        timeout: float,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> CompletionResult:
        started = time.perf_counter()
        zero = {name: 0 for name in COUNTER_FIELDS}
        if not self.configured:
            return CompletionResult(
                self.name, model, False, 0, 0, usage=zero, error="no_key", error_class="not_configured"
            )
        key_id, active_key = await self.resolve_key()
        if not active_key and not self.keyless:
            return CompletionResult(
                self.name,
                model,
                False,
                429,
                0,
                usage=zero,
                error="all API keys for this provider are rate limited",
                error_class="keys_exhausted",
            )
        url = self.base + self.endpoint
        payload = self.build_payload(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=False,
            tools=tools,
            tool_choice=tool_choice,
        )
        limit = max(1.0, min(float(timeout), float(self.default_timeout)))
        try:
            response = await self.client.post(
                url,
                json=payload,
                headers=self.headers(active_key),
                timeout=httpx.Timeout(limit, connect=min(10.0, limit)),
            )
        except httpx.TimeoutException as exc:
            return CompletionResult(
                self.name,
                model,
                False,
                0,
                int((time.perf_counter() - started) * 1000),
                usage=zero,
                error=redact_secrets(str(exc)[:300] or "timeout"),
                error_class="timeout",
                key_id=key_id,
            )
        except Exception as exc:  # noqa: BLE001 - any transport error is a network failure
            return CompletionResult(
                self.name,
                model,
                False,
                0,
                int((time.perf_counter() - started) * 1000),
                usage=zero,
                error=redact_secrets(str(exc)[:300]),
                error_class="network",
                key_id=key_id,
            )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        try:
            data = response.json()
        except Exception:  # noqa: BLE001
            data = {}
        if not isinstance(data, dict):
            data = {}
        usage = parse_usage(self.name, data.get("usage") or {})
        error_text = ""
        error_class = ""
        retry_after: Optional[int] = None
        if response.status_code >= 400:
            retry_after = parse_retry_after(response.headers)
            error_text = upstream_error_text(data, response.text[:300], response.status_code)
            error_class = classify_failure(response.status_code, error_text)
        error_obj = data.get("error")
        content = ""
        reasoning = ""
        finish_reason = ""
        tool_calls: List[Dict[str, Any]] = []
        choices = data.get("choices") if isinstance(data.get("choices"), list) else []
        if choices and isinstance(choices[0], dict):
            choice = choices[0]
            message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
            content = message_text(message.get("content"))
            reasoning = str(message.get("reasoning_content") or message.get("reasoning") or "")
            finish_reason = str(choice.get("finish_reason") or "")
            raw_tool_calls = message.get("tool_calls")
            if isinstance(raw_tool_calls, list):
                tool_calls = [item for item in raw_tool_calls if isinstance(item, dict)]
        if response.status_code < 400 and error_obj is not None:
            error_text = upstream_error_text(data, "generation failed", 200)
            error_class = "generation_failed"
        if not error_class and not content and not reasoning and not tool_calls:
            error_text = "the model returned an empty answer"
            error_class = "empty_response"
        ok = not error_class
        return CompletionResult(
            self.name,
            model,
            ok,
            response.status_code,
            elapsed_ms,
            content=content,
            reasoning_content=reasoning,
            finish_reason=finish_reason,
            usage=usage,
            error="" if ok else (error_text or "failed"),
            error_class="" if ok else (error_class or "unknown"),
            retry_after=retry_after if not ok else None,
            key_id=key_id,
            tool_calls=tool_calls,
        )

    async def stream(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        temperature: Optional[float],
        max_tokens: int,
        timeout: float,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> AsyncIterator[StreamEvent]:
        if not self.configured:
            raise ProviderCallError("not_configured", 0, "no_key")
        key_id, active_key = await self.resolve_key()
        if not active_key and not self.keyless:
            raise ProviderCallError("keys_exhausted", 429, "all API keys for this provider are rate limited")
        url = self.base + self.endpoint
        payload = self.build_payload(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=True,
            tools=tools,
            tool_choice=tool_choice,
        )
        limit = max(1.0, min(float(timeout), float(self.default_timeout)))
        request_timeout = httpx.Timeout(limit, connect=min(10.0, limit))
        status = 0
        done_sent = False
        try:
            async with self.client.stream(
                "POST", url, json=payload, headers=self.headers(active_key), timeout=request_timeout
            ) as response:
                status = response.status_code
                if status >= 400:
                    raw = (await response.aread()).decode("utf-8", "replace")[:500]
                    try:
                        parsed = json.loads(raw) if raw else {}
                    except Exception:  # noqa: BLE001
                        parsed = {}
                    text = upstream_error_text(parsed, raw, status)
                    raise ProviderCallError(
                        classify_failure(status, text) or "http_error",
                        status,
                        text,
                        retry_after=parse_retry_after(response.headers),
                        key_id=key_id,
                    )
                async for raw_line in response.aiter_lines():
                    line = (raw_line or "").strip()
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_text = line[5:].strip()
                    if data_text == "[DONE]":
                        break
                    if not data_text:
                        continue
                    try:
                        obj = json.loads(data_text)
                    except Exception:  # noqa: BLE001
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if obj.get("error") is not None:
                        text = upstream_error_text(obj, "generation failed", 200)
                        raise ProviderCallError(
                            classify_failure(200, text) or "generation_failed",
                            status or 200,
                            text,
                            key_id=key_id,
                        )
                    usage_obj = obj.get("usage")
                    if isinstance(usage_obj, dict):
                        parsed_usage = parse_usage(self.name, usage_obj)
                        if (
                            parsed_usage["total_tokens"] > 0
                            or parsed_usage["prompt_tokens"] > 0
                            or parsed_usage["completion_tokens"] > 0
                        ):
                            yield StreamEvent(kind="usage", usage=parsed_usage)
                    choices = obj.get("choices") if isinstance(obj.get("choices"), list) else []
                    if not choices or not isinstance(choices[0], dict):
                        continue
                    choice = choices[0]
                    delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
                    content = message_text(delta.get("content")) if delta.get("content") is not None else ""
                    reasoning = str(delta.get("reasoning_content") or delta.get("reasoning") or "")
                    finish = str(choice.get("finish_reason") or "")
                    raw_tool_calls = delta.get("tool_calls")
                    tool_calls = (
                        [item for item in raw_tool_calls if isinstance(item, dict)]
                        if isinstance(raw_tool_calls, list)
                        else []
                    )
                    if content or reasoning or tool_calls:
                        yield StreamEvent(
                            kind="delta",
                            content=content,
                            reasoning_content=reasoning,
                            tool_calls=tool_calls,
                        )
                    if finish:
                        done_sent = True
                        yield StreamEvent(kind="done", finish_reason=finish, key_id=key_id)
            if not done_sent:
                yield StreamEvent(kind="done", finish_reason="stop", key_id=key_id)
        except ProviderCallError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderCallError(
                "timeout", status, redact_secrets(str(exc)[:300] or "timeout"), key_id=key_id
            ) from None
        except Exception as exc:  # noqa: BLE001
            raise ProviderCallError(
                "network", status, redact_secrets(str(exc)[:300]), key_id=key_id
            ) from None


class DeepSeekProvider(OpenAICompatibleProvider):
    name = DEEPSEEK
    title = "DeepSeek"
    endpoint = "/chat/completions"

    @property
    def key(self) -> str:
        return (self.settings.deepseek_api_key or "").strip() or (
            os.environ.get("DEEPSEEK_API_KEY") or ""
        ).strip()

    @property
    def base(self) -> str:
        return (self.settings.deepseek_base or "https://api.deepseek.com").strip().rstrip("/")

    @property
    def default_timeout(self) -> float:
        return float(self.settings.deepseek_timeout)

    def send_stream_options(self) -> bool:
        return bool(self.settings.deepseek_send_stream_options)

    def models(self) -> List[ModelSpec]:
        return [deepseek_model_spec((self.settings.deepseek_model or "deepseek-flash").strip())]


class NvidiaProvider(OpenAICompatibleProvider):
    name = NVIDIA
    title = "NVIDIA"
    endpoint = "/v1/chat/completions"

    @property
    def key(self) -> str:
        return (self.settings.nvidia_api_key or "").strip() or (
            os.environ.get("NVIDIA_API_KEY") or ""
        ).strip()

    @property
    def base(self) -> str:
        return (
            (self.settings.nvidia_base or "https://integrate.api.nvidia.com").strip().rstrip("/")
        )

    @property
    def default_timeout(self) -> float:
        return float(self.settings.nvidia_timeout)

    def send_stream_options(self) -> bool:
        return bool(self.settings.nvidia_send_stream_options)

    def models(self) -> List[ModelSpec]:
        return nvidia_model_specs()

    def routes(self) -> List[str]:
        return nvidia_routes()


class GeminiProvider(OpenAICompatibleProvider):
    name = GEMINI
    title = "Google Gemini"
    endpoint = "/chat/completions"

    @property
    def key(self) -> str:
        return (self.settings.gemini_api_key or "").strip() or (
            os.environ.get("GEMINI_API_KEY") or ""
        ).strip()

    @property
    def base(self) -> str:
        return (
            (self.settings.gemini_base or "https://generativelanguage.googleapis.com/v1beta/openai")
            .strip()
            .rstrip("/")
        )

    @property
    def default_timeout(self) -> float:
        return float(self.settings.gemini_timeout)

    def models(self) -> List[ModelSpec]:
        return configured_model_specs(GEMINI, split_csv(self.settings.gemini_models))


class OpenRouterProvider(OpenAICompatibleProvider):
    name = OPENROUTER
    title = "OpenRouter"
    endpoint = "/chat/completions"

    @property
    def key(self) -> str:
        return (self.settings.openrouter_api_key or "").strip() or (
            os.environ.get("OPENROUTER_API_KEY") or ""
        ).strip()

    @property
    def base(self) -> str:
        return (self.settings.openrouter_base or "https://openrouter.ai/api/v1").strip().rstrip("/")

    @property
    def default_timeout(self) -> float:
        return float(self.settings.openrouter_timeout)

    def send_stream_options(self) -> bool:
        return True

    def models(self) -> List[ModelSpec]:
        return configured_model_specs(
            OPENROUTER, [self.settings.openrouter_model or "openrouter/free"]
        )


POLLINATIONS_FREE_TARGET_CHARS = 15500


def clip_text(value: str, limit: int) -> str:
    """Keep the head and tail of a long string within a character budget."""
    text = str(value or "")
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit < 120:
        return text[:limit]
    marker = "\n...[truncated]...\n"
    tail = min(900, max(40, int(limit * 0.2)))
    head = max(1, limit - tail - len(marker))
    if head + tail >= len(text):
        return text[:limit]
    return text[:head].rstrip() + marker + text[-tail:].lstrip()


def compact_json_schema(schema: Any, *, depth: int = 0, required_only: bool = False) -> Dict[str, Any]:
    """A small JSON schema: types, required properties, enums and items only."""
    if not isinstance(schema, dict) or depth > 2:
        return {}
    out: Dict[str, Any] = {}
    kind = schema.get("type")
    if isinstance(kind, str):
        out["type"] = kind
    elif isinstance(kind, list):
        kinds = [str(item) for item in kind if isinstance(item, str)]
        if kinds:
            out["type"] = kinds[:4]
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        out["enum"] = enum[:20]
    for combo in ("anyOf", "oneOf"):
        options = schema.get(combo)
        if isinstance(options, list) and options:
            out[combo] = [
                compact_json_schema(option, depth=depth + 1, required_only=required_only)
                for option in options[:4]
            ]
    required_raw = schema.get("required")
    required = [str(item) for item in required_raw] if isinstance(required_raw, list) else []
    properties = schema.get("properties")
    if isinstance(properties, dict) and properties and depth < 2:
        names = [str(name) for name in properties.keys()]
        if required_only:
            names = [name for name in names if name in required]
        kept: Dict[str, Any] = {}
        for name in names[:30]:
            kept[name] = compact_json_schema(
                properties.get(name), depth=depth + 1, required_only=required_only
            )
        if kept:
            out["properties"] = kept
    if required and depth < 2:
        out["required"] = required[:30]
    items = schema.get("items")
    if isinstance(items, dict) and depth < 2:
        out["items"] = compact_json_schema(items, depth=depth + 1, required_only=required_only)
    return out


def compact_tool_definitions(tools: Any, *, max_chars: int = 6000) -> List[Dict[str, Any]]:
    """OpenAI tool definitions trimmed to fit Pollinations' free 16k prompt cap."""
    raw_tools = tools if isinstance(tools, list) else []
    if not raw_tools:
        return []

    def build(description_limit: int, required_only: bool) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        for tool in raw_tools:
            if not isinstance(tool, dict):
                continue
            function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            name = str(function.get("name") or "").strip()
            if not name:
                continue
            description = " ".join(str(function.get("description") or "").split())
            if description_limit <= 0:
                description = ""
            elif len(description) > description_limit:
                description = description[: description_limit - 1].rstrip() + "…"
            schema = function.get("parameters")
            result.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": description,
                        "parameters": compact_json_schema(
                            schema if isinstance(schema, dict) else {},
                            required_only=required_only,
                        ),
                    },
                }
            )
        return result

    compact: List[Dict[str, Any]] = []
    for description_limit, required_only in ((70, False), (40, False), (0, False), (0, True)):
        compact = build(description_limit, required_only)
        size = len(json.dumps(compact, ensure_ascii=False, separators=(",", ":")))
        if size <= max_chars:
            return compact
    return compact


def compact_pollinations_messages(messages: Any, budget_chars: int) -> List[Dict[str, Any]]:
    """Messages trimmed to a character budget, keeping the newest turn and system text."""
    normalized: List[Dict[str, Any]] = []
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user")
        item: Dict[str, Any] = {"role": role}
        content = message_text(message.get("content"))
        if content:
            item["content"] = content
        raw_calls = message.get("tool_calls")
        if isinstance(raw_calls, list) and raw_calls:
            calls: List[Dict[str, Any]] = []
            for call in raw_calls[:20]:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = str(function.get("name") or "").strip()
                if not name:
                    continue
                arguments = function.get("arguments")
                args_text = (
                    arguments
                    if isinstance(arguments, str)
                    else json.dumps(arguments or {}, ensure_ascii=False)
                )
                calls.append(
                    {
                        "id": str(call.get("id") or ""),
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": clip_text(args_text, 1500),
                        },
                    }
                )
            if calls:
                item["tool_calls"] = calls
        if message.get("tool_call_id"):
            item["tool_call_id"] = str(message["tool_call_id"])
        if message.get("name"):
            item["name"] = str(message["name"])
        if "content" not in item and role != "assistant":
            item["content"] = ""
        normalized.append(item)

    system_texts: List[str] = []
    conversation: List[Dict[str, Any]] = []
    for item in normalized:
        if item["role"] == "system":
            if item.get("content"):
                system_texts.append(str(item["content"]))
        else:
            conversation.append(item)
    system_text = "\n\n".join(system_texts).strip()
    for item in conversation:
        content = str(item.get("content") or "")
        if len(content) > 4000:
            item["content"] = clip_text(content, 4000)

    def serialized_size(value: Any) -> int:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))

    minimum_system = min(len(system_text), 2500)
    while len(conversation) > 1 and serialized_size(conversation) > max(500, budget_chars - minimum_system):
        conversation.pop(0)
        while conversation and conversation[0].get("role") == "tool":
            conversation.pop(0)
    if not conversation:
        conversation = [{"role": "user", "content": ""}]
    remaining = max(0, budget_chars - serialized_size(conversation))
    if serialized_size(conversation) > budget_chars - 200:
        last = conversation[-1]
        content = str(last.get("content") or "")
        if content:
            overflow = serialized_size(conversation) - max(200, budget_chars - 200)
            last["content"] = clip_text(content, max(120, len(content) - overflow - 20))
        while len(conversation) > 1 and serialized_size(conversation) > budget_chars:
            conversation.pop(0)
            while conversation and conversation[0].get("role") == "tool":
                conversation.pop(0)
        remaining = max(0, budget_chars - serialized_size(conversation))
    system_clipped = clip_text(system_text, remaining - 40) if system_text and remaining > 40 else ""
    result: List[Dict[str, Any]] = []
    if system_clipped:
        result.append({"role": "system", "content": system_clipped})
    result.extend(conversation)
    return result


class PollinationsProvider(OpenAICompatibleProvider):
    """Pollinations classic text API: keyless (optional free token)."""

    name = POLLINATIONS
    title = "Pollinations (keyless)"
    endpoint = "/openai"
    keyless = True
    free_limit_max_wait_s = 50.0

    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        super().__init__(settings, client)
        # Claude Code can send more than one request at a time; serialize this
        # provider so two requests never race for the same 45-second window.
        self._free_limit_lock = asyncio.Lock()

    @property
    def key(self) -> str:
        return (self.settings.pollinations_token or "").strip() or (
            os.environ.get("POLLINATIONS_TOKEN") or ""
        ).strip() or (os.environ.get("AIGAMERIA_POLLINATIONS_TOKEN") or "").strip()

    @property
    def configured(self) -> bool:
        if not self.settings.pollinations_enabled:
            return False
        # The classic route answers without a token too; a token only unlocks
        # the signed-in tier.
        return True

    @property
    def base(self) -> str:
        return (self.settings.pollinations_base or "https://text.pollinations.ai").strip().rstrip("/")

    @property
    def default_timeout(self) -> float:
        return float(self.settings.pollinations_timeout)

    def extra_payload(self) -> Dict[str, Any]:
        return {
            "private": True,
            "referrer": (self.settings.pollinations_referrer or "petros-token-pools").strip(),
        }

    def models(self) -> List[ModelSpec]:
        if not self.configured:
            return []
        return configured_model_specs(
            POLLINATIONS,
            [self.settings.pollinations_model or "openai-fast"],
            note="keyless",
        )

    def build_payload(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        temperature: Optional[float],
        max_tokens: int,
        stream: bool,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> Dict[str, Any]:
        fitted_messages, fitted_tools = self._fit_pollinations_prompt(messages, tools)
        return super().build_payload(
            model=model,
            messages=fitted_messages,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=stream,
            tools=fitted_tools or None,
            tool_choice=tool_choice if fitted_tools else None,
        )

    def _fit_pollinations_prompt(
        self, messages: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]]
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Fit under Pollinations' free 16,000-character prompt cap (messages + tools)."""
        tool_list = tools or []
        original_chars = len(
            json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
        ) + len(json.dumps(tool_list, ensure_ascii=False, separators=(",", ":")))
        if original_chars <= POLLINATIONS_FREE_TARGET_CHARS:
            return messages, tool_list
        compact_tools = compact_tool_definitions(tool_list, max_chars=6000)
        tools_chars = len(
            json.dumps(compact_tools, ensure_ascii=False, separators=(",", ":"))
        )
        budget = max(2500, POLLINATIONS_FREE_TARGET_CHARS - tools_chars - 200)
        compact_messages = compact_pollinations_messages(messages, budget)
        for _ in range(3):
            messages_chars = len(
                json.dumps(compact_messages, ensure_ascii=False, separators=(",", ":"))
            )
            total = messages_chars + tools_chars
            if total <= POLLINATIONS_FREE_TARGET_CHARS:
                break
            budget = max(1200, budget - (total - POLLINATIONS_FREE_TARGET_CHARS + 200))
            compact_messages = compact_pollinations_messages(messages, budget)
        log.info(
            "pollinations prompt compacted: %s -> %s chars (tools %s, messages %s)",
            original_chars,
            len(json.dumps(compact_messages, ensure_ascii=False, separators=(",", ":")))
            + tools_chars,
            len(compact_tools),
            len(compact_messages),
        )
        return compact_messages, compact_tools

    async def complete(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        temperature: Optional[float],
        max_tokens: int,
        timeout: float,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> CompletionResult:
        async with self._free_limit_lock:
            deadline = time.monotonic() + max(1.0, float(timeout))
            attempts = 0
            result: Optional[CompletionResult] = None
            while True:
                remaining = max(1.0, deadline - time.monotonic())
                result = await super().complete(
                    model=model,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout=remaining,
                    tools=tools,
                    tool_choice=tool_choice,
                )
                if not tools:
                    return result
                wait = self._free_limit_wait(result, remaining)
                if wait is None:
                    return result
                attempts += 1
                if attempts >= 3:
                    return result
                await asyncio.sleep(wait)

    async def stream(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        temperature: Optional[float],
        max_tokens: int,
        timeout: float,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> AsyncIterator[StreamEvent]:
        async with self._free_limit_lock:
            if not tools:
                async for event in super().stream(
                    model=model,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout=timeout,
                    tools=tools,
                    tool_choice=tool_choice,
                ):
                    yield event
                return
            deadline = time.monotonic() + max(1.0, float(timeout))
            attempts = 0
            while True:
                remaining = max(1.0, deadline - time.monotonic())
                emitted = False
                try:
                    async for event in super().stream(
                        model=model,
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        timeout=remaining,
                        tools=tools,
                        tool_choice=tool_choice,
                    ):
                        emitted = True
                        yield event
                    return
                except ProviderCallError as exc:
                    if emitted:
                        raise
                    wait = self._free_limit_wait(exc, remaining)
                    if wait is None:
                        raise
                    attempts += 1
                    if attempts >= 3:
                        raise
                    await asyncio.sleep(wait)

    def _free_limit_wait(self, failure: Any, timeout: float) -> Optional[float]:
        """Seconds to wait for Pollinations' 45s anonymous window, or None."""
        if getattr(failure, "ok", False):
            return None
        error_class = getattr(failure, "error_class", "")
        retry_after = getattr(failure, "retry_after", None)
        if error_class != "rate_limited" or not retry_after:
            return None
        wait = float(retry_after) + 1.0
        if wait > self.free_limit_max_wait_s or wait >= float(timeout):
            return None
        return wait


class PollinationsGatewayProvider(OpenAICompatibleProvider):
    """Pollinations gateway: the whole catalog, keyed by the free token."""

    name = POLLINATIONS_GATEWAY
    title = "Pollinations Gateway"
    endpoint = "/chat/completions"

    @property
    def key(self) -> str:
        return (self.settings.pollinations_token or "").strip() or (
            os.environ.get("AIGAMERIA_POLLINATIONS_TOKEN") or ""
        ).strip() or (os.environ.get("POLLINATIONS_TOKEN") or "").strip()

    @property
    def base(self) -> str:
        return (
            (self.settings.pollinations_gateway_base or "https://gen.pollinations.ai/v1")
            .strip()
            .rstrip("/")
        )

    @property
    def default_timeout(self) -> float:
        return float(self.settings.pollinations_gateway_timeout)

    def models(self) -> List[ModelSpec]:
        return configured_model_specs(
            POLLINATIONS_GATEWAY,
            [self.settings.pollinations_gateway_model or "openai/gpt-6.3-astra"],
        )

    def send_stream_options(self) -> bool:
        return True


async def buffered_stream(
    provider: Any,
    *,
    model: str,
    messages: List[Dict[str, str]],
    temperature: Optional[float],
    max_tokens: int,
    timeout: float,
) -> AsyncIterator[StreamEvent]:
    """SSE for a site that only answers in one piece: one delta, then done."""
    result: CompletionResult = await provider.complete(
        model=model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=timeout,
    )
    if not result.ok:
        raise ProviderCallError(
            result.error_class or "upstream_error",
            result.status,
            result.error,
            retry_after=result.retry_after,
        )
    if result.content or result.reasoning_content:
        yield StreamEvent(kind="delta", content=result.content, reasoning_content=result.reasoning_content)
    yield StreamEvent(kind="done", finish_reason=result.finish_reason or "stop")


class DuckDuckGoProvider(OpenAICompatibleProvider):
    """DuckDuckGo AI Chat: keyless, needs the x-vqd-4 handshake token."""

    name = DUCKDUCKGO
    title = "DuckDuckGo AI Chat"
    keyless = True
    supports_tools = False

    @property
    def key(self) -> str:
        return ""

    @property
    def configured(self) -> bool:
        return bool(self.settings.duckduckgo_enabled)

    @property
    def base(self) -> str:
        return (self.settings.duckduckgo_base or "https://duckduckgo.com").strip().rstrip("/")

    @property
    def default_timeout(self) -> float:
        return float(self.settings.duckduckgo_timeout)

    def models(self) -> List[ModelSpec]:
        if not self.configured:
            return []
        return configured_model_specs(
            DUCKDUCKGO,
            [self.settings.duckduckgo_model or "gpt-4o-mini"],
            note="keyless",
            capabilities={"streaming": "buffered"},
        )

    async def _vqd(
        self,
        base_url: str,
        messages: List[Dict[str, str]],
        user_agent: str,
        timeout: httpx.Timeout,
    ) -> str:
        status = await self.client.get(
            f"{base_url}/duckchat/v1/status",
            headers={
                "User-Agent": user_agent,
                "Accept": "text/event-stream",
                "x-vqd-accept": "1",
            },
            timeout=timeout,
        )
        vqd = ""
        if status.status_code == 200:
            vqd = status.headers.get("x-vqd-4") or ""
            if not vqd:
                try:
                    vqd = str((status.json() or {}).get("vqd") or "")
                except Exception:  # noqa: BLE001
                    vqd = ""
        if not vqd:
            # The status route can refuse without a browser token; take the
            # token DuckDuckGo embeds in its HTML search page instead.
            try:
                page = await self.client.get(
                    base_url + "/",
                    params={"q": flatten_messages(messages)[:300]},
                    headers={
                        "User-Agent": user_agent,
                        "Accept": "text/html,application/xhtml+xml",
                    },
                    timeout=timeout,
                )
                match = re.search(r'vqd="([^"]+)"', page.text or "")
                if match:
                    vqd = match.group(1)
            except Exception as exc:  # noqa: BLE001
                log.debug("could not fetch the DuckDuckGo page token: %s", exc)
        return vqd

    async def complete(
        self,
        *,
        model: str,
        messages: List[Dict[str, str]],
        temperature: Optional[float],
        max_tokens: int,
        timeout: float,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> CompletionResult:
        started = time.perf_counter()
        zero = {name: 0 for name in COUNTER_FIELDS}
        if not self.configured:
            return CompletionResult(
                self.name, model, False, 0, 0, usage=zero, error="disabled", error_class="not_configured"
            )
        limit = max(1.0, min(float(timeout or self.default_timeout), float(self.default_timeout)))
        request_timeout = httpx.Timeout(limit, connect=min(10.0, limit))
        base_url = self.base
        user_agent = random.choice(USER_AGENTS)
        try:
            vqd = await self._vqd(base_url, messages, user_agent, request_timeout)
            if not vqd:
                return CompletionResult(
                    self.name,
                    model,
                    False,
                    0,
                    int((time.perf_counter() - started) * 1000),
                    usage=zero,
                    error="missing x-vqd-4 token",
                    error_class="generation_failed",
                )
            messages_for_site = text_only_messages(messages) or [
                {"role": "user", "content": flatten_messages(messages) or "Describe the attached media."}
            ]
            response = await self.client.post(
                f"{base_url}/duckchat/v1/chat",
                json={"model": model, "messages": messages_for_site, "canFetchMetadata": False},
                headers={
                    "User-Agent": user_agent,
                    "Accept": "text/event-stream",
                    "Content-Type": "application/json",
                    "x-vqd-4": vqd,
                },
                timeout=request_timeout,
            )
        except httpx.TimeoutException as exc:
            return CompletionResult(
                self.name,
                model,
                False,
                0,
                int((time.perf_counter() - started) * 1000),
                usage=zero,
                error=redact_secrets(str(exc)[:300] or "timeout"),
                error_class="timeout",
            )
        except Exception as exc:  # noqa: BLE001
            return CompletionResult(
                self.name,
                model,
                False,
                0,
                int((time.perf_counter() - started) * 1000),
                usage=zero,
                error=redact_secrets(str(exc)[:300]),
                error_class="network",
            )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if response.status_code >= 400:
            text = redact_secrets((response.text or f"HTTP {response.status_code}")[:300])
            return CompletionResult(
                self.name,
                model,
                False,
                response.status_code,
                elapsed_ms,
                usage=zero,
                error=text,
                error_class=classify_failure(response.status_code, text) or "http_error",
                retry_after=parse_retry_after(response.headers),
            )
        chunks: List[str] = []
        error_text = ""
        for line in (response.text or "").splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if raw in ("", "[DONE]"):
                if raw == "[DONE]":
                    break
                continue
            try:
                event = json.loads(raw)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(event, dict):
                continue
            if event.get("action") == "error":
                error_text = redact_secrets(str(event.get("type") or event)[:200])
                break
            message = event.get("message")
            if message:
                chunks.append(str(message))
        content = "".join(chunks)
        if error_text:
            return CompletionResult(
                self.name,
                model,
                False,
                response.status_code,
                elapsed_ms,
                usage=zero,
                error=error_text,
                error_class="generation_failed",
            )
        if not content:
            return CompletionResult(
                self.name,
                model,
                False,
                response.status_code,
                elapsed_ms,
                usage=zero,
                error="the model returned an empty answer",
                error_class="empty_response",
            )
        return CompletionResult(
            self.name,
            model,
            True,
            200,
            elapsed_ms,
            content=content,
            finish_reason="stop",
            usage=zero,
        )

    async def stream(
        self,
        *,
        model: str,
        messages: List[Dict[str, str]],
        temperature: Optional[float],
        max_tokens: int,
        timeout: float,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> AsyncIterator[StreamEvent]:
        async for event in buffered_stream(
            self,
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
        ):
            yield event


class AIFreeForeverProvider(OpenAICompatibleProvider):
    """AIFreeForever: keyless chat endpoint (question + model, no key)."""

    name = AIFREE
    title = "AIFreeForever"
    keyless = True
    supports_tools = False

    @property
    def key(self) -> str:
        return ""

    @property
    def configured(self) -> bool:
        return bool(self.settings.aifree_enabled)

    @property
    def base(self) -> str:
        return (self.settings.aifree_base or "https://aifreeforever.com").strip().rstrip("/")

    @property
    def default_timeout(self) -> float:
        return float(self.settings.aifree_timeout)

    def models(self) -> List[ModelSpec]:
        if not self.configured:
            return []
        return configured_model_specs(
            AIFREE,
            [self.settings.aifree_model or "gpt-6-3-astra"],
            note="keyless",
            capabilities={"streaming": "buffered"},
        )

    def _parse_answer(self, text: str) -> Tuple[str, str]:
        stripped = (text or "").strip()
        if not stripped:
            return "", ""
        pieces: List[str] = []
        saw_event = False
        for line in stripped.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            saw_event = True
            raw = line[5:].strip()
            if raw in ("", "[DONE]"):
                continue
            try:
                event = json.loads(raw)
            except Exception:  # noqa: BLE001
                pieces.append(raw)
                continue
            if not isinstance(event, dict):
                continue
            if event.get("error"):
                return "", redact_secrets(str(event.get("error"))[:200])
            if isinstance(event.get("token"), str):
                pieces.append(event["token"])
            elif isinstance(event.get("answer"), str):
                pieces.append(event["answer"])
        if saw_event:
            return "".join(pieces).strip(), ""
        try:
            data = json.loads(stripped)
        except Exception:  # noqa: BLE001
            return stripped, ""
        if isinstance(data, dict):
            if data.get("error"):
                return "", redact_secrets(str(data.get("error"))[:200])
            for key in ("answer", "text", "completion"):
                if isinstance(data.get(key), str):
                    return data[key], ""
            return "", ""
        return "", ""

    async def complete(
        self,
        *,
        model: str,
        messages: List[Dict[str, str]],
        temperature: Optional[float],
        max_tokens: int,
        timeout: float,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> CompletionResult:
        started = time.perf_counter()
        zero = {name: 0 for name in COUNTER_FIELDS}
        if not self.configured:
            return CompletionResult(
                self.name, model, False, 0, 0, usage=zero, error="disabled", error_class="not_configured"
            )
        base_url = self.base
        payload = {
            "question": flatten_messages(messages).strip(),
            "tone": "friendly",
            "format": "paragraph",
            "language": "en",
            "followUps": False,
            "conversationHistory": [],
            "timeZone": "UTC",
            "model": model or self.settings.aifree_model or "gpt-6-3-astra",
        }
        image_file = first_image_file(messages)
        if image_file:
            payload["file"] = image_file
        headers = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
            "Origin": base_url,
            "Referer": f"{base_url}/",
            "x-email-gate": "own",
            "x-chat-id": f"petros-{random.randint(10**8, 10**9)}",
        }
        limit = max(1.0, min(float(timeout or self.default_timeout), float(self.default_timeout)))
        try:
            response = await self.client.post(
                f"{base_url}{AIFREE_PATH}",
                json=payload,
                headers=headers,
                timeout=httpx.Timeout(limit, connect=min(10.0, limit)),
            )
        except httpx.TimeoutException as exc:
            return CompletionResult(
                self.name,
                model,
                False,
                0,
                int((time.perf_counter() - started) * 1000),
                usage=zero,
                error=redact_secrets(str(exc)[:300] or "timeout"),
                error_class="timeout",
            )
        except Exception as exc:  # noqa: BLE001
            return CompletionResult(
                self.name,
                model,
                False,
                0,
                int((time.perf_counter() - started) * 1000),
                usage=zero,
                error=redact_secrets(str(exc)[:300]),
                error_class="network",
            )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if response.status_code >= 400:
            text = redact_secrets((response.text or f"HTTP {response.status_code}")[:300])
            return CompletionResult(
                self.name,
                model,
                False,
                response.status_code,
                elapsed_ms,
                usage=zero,
                error=text,
                error_class=classify_failure(response.status_code, text) or "http_error",
                retry_after=parse_retry_after(response.headers),
            )
        content, error_text = self._parse_answer(response.text)
        if error_text:
            return CompletionResult(
                self.name,
                model,
                False,
                response.status_code,
                elapsed_ms,
                usage=zero,
                error=error_text,
                error_class=classify_failure(200, error_text) or "generation_failed",
            )
        if not content:
            return CompletionResult(
                self.name,
                model,
                False,
                response.status_code,
                elapsed_ms,
                usage=zero,
                error="the model returned an empty answer",
                error_class="empty_response",
            )
        return CompletionResult(
            self.name,
            model,
            True,
            200,
            elapsed_ms,
            content=content,
            finish_reason="stop",
            usage=zero,
        )

    async def stream(
        self,
        *,
        model: str,
        messages: List[Dict[str, str]],
        temperature: Optional[float],
        max_tokens: int,
        timeout: float,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> AsyncIterator[StreamEvent]:
        async for event in buffered_stream(
            self,
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
        ):
            yield event


class FreeGatewayProvider(OpenAICompatibleProvider):
    """An OpenAI-compatible free gateway you configure (for example a local router)."""

    name = FREE_GATEWAY
    title = "Free gateway"
    endpoint = "/chat/completions"

    @property
    def key(self) -> str:
        return (self.settings.free_gateway_api_key or "").strip() or (
            os.environ.get("FREE_LLM_API_KEY") or ""
        ).strip()

    @property
    def base(self) -> str:
        configured = (self.settings.free_gateway_base or "").strip() or (
            os.environ.get("FREE_LLM_BASE_URL") or ""
        ).strip()
        return configured.rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.base)

    @property
    def keyless(self) -> bool:
        return not bool(self.key) and not (
            self.keyring is not None and self.keyring.has_keys(self.name)
        )

    @property
    def default_timeout(self) -> float:
        return float(self.settings.free_gateway_timeout)

    def send_stream_options(self) -> bool:
        return True

    def models(self) -> List[ModelSpec]:
        if not self.configured:
            return []
        return configured_model_specs(FREE_GATEWAY, split_csv(self.settings.free_gateway_models))


class FreeCodeProvider(OpenAICompatibleProvider):
    """freecode.sh: the free AI coding agent's OpenAI-compatible API.

    Its ``/api/v1`` routes (``GET /models``, ``POST /chat/completions``) were
    observed answering ``401 {"error":"unauthorized"}`` without the account key
    (checked from the site on 2026-12-26). The provider works without a key
    like the other keyless sites: it is configured as soon as it is enabled,
    the key is optional (sent as a Bearer token when set), and a refusal is a
    normal upstream failure the pool fails over from. The model ids default to
    the ones freecode's own web client names (``free``, ``muse-ember``,
    ``gpt-astra``, ``ergo``, ``gemini-neon``); set ``PETROS_FREECODE_MODELS`` if
    the API uses a different list. No live call is claimed for it here.
    """

    name = FREE_CODE
    title = "freecode.sh"
    endpoint = "/chat/completions"
    keyless = True

    @property
    def key(self) -> str:
        return (
            (self.settings.freecode_api_key or "").strip()
            or (os.environ.get("FREECODE_API_KEY") or "").strip()
            or (os.environ.get("FREECODE_TOKEN") or "").strip()
        )

    @property
    def base(self) -> str:
        return (self.settings.freecode_base or "https://freecode.sh/api/v1").strip().rstrip("/")

    @property
    def configured(self) -> bool:
        if not self.settings.freecode_enabled or not self.base:
            return False
        return bool(split_csv(self.settings.freecode_models))

    @property
    def default_timeout(self) -> float:
        return float(self.settings.freecode_timeout)

    def send_stream_options(self) -> bool:
        return True

    def models(self) -> List[ModelSpec]:
        if not (self.settings.freecode_enabled and self.base):
            return []
        return configured_model_specs(
            FREE_CODE,
            split_csv(self.settings.freecode_models),
            note="coding",
            capabilities={"streaming": True, "coding": True},
        )


class AIHordeProvider(OpenAICompatibleProvider):
    """AI Horde text generation: keyless anonymous router (async submit + poll)."""

    name = AIHORDE
    title = "AI Horde (keyless)"
    keyless = True
    supports_tools = False

    @property
    def key(self) -> str:
        return (self.settings.aihorde_api_key or "0000000000").strip() or "0000000000"

    @property
    def configured(self) -> bool:
        return bool(self.settings.aihorde_enabled)

    @property
    def base(self) -> str:
        return (self.settings.aihorde_base or "https://aihorde.net/api/v2").strip().rstrip("/")

    @property
    def default_timeout(self) -> float:
        return float(self.settings.aihorde_timeout)

    def models(self) -> List[ModelSpec]:
        if not self.configured:
            return []
        return configured_model_specs(
            AIHORDE,
            [self.settings.aihorde_model or "aihorde-auto"],
            note="keyless",
            capabilities={"streaming": "buffered"},
        )

    def headers(self, key: Optional[str] = None) -> Dict[str, str]:
        return {
            "apikey": self.key if key is None else key,
            "Client-Agent": "aigameria-petros:1.0:petros-token-pools",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def build_prompt(self, messages: List[Dict[str, Any]]) -> str:
        parts: List[str] = []
        for message in messages or []:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "user")
            content = message_text(message.get("content")).strip()
            if not content:
                continue
            if role == "system":
                parts.append(f"System: {content}")
            elif role == "assistant":
                parts.append(f"Assistant: {content}")
            else:
                parts.append(f"User: {content}")
        return "\n".join(parts + ["Assistant:"])

    async def complete(
        self,
        *,
        model: str,
        messages: List[Dict[str, str]],
        temperature: Optional[float],
        max_tokens: int,
        timeout: float,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> CompletionResult:
        started = time.perf_counter()
        zero = {name: 0 for name in COUNTER_FIELDS}
        if not self.configured:
            return CompletionResult(
                self.name, model, False, 0, 0, usage=zero, error="disabled", error_class="not_configured"
            )
        base_url = self.base
        limit = max(1.0, min(float(timeout or self.default_timeout), float(self.default_timeout)))
        deadline = started + limit
        try:
            poll_interval = max(0.01, float(self.settings.aihorde_poll_interval or 2.0))
        except (TypeError, ValueError):
            poll_interval = 2.0
        context = int(self.settings.aihorde_max_context or 4096)
        params: Dict[str, Any] = {
            "max_length": max(16, min(int(max_tokens or 128), 1024)),
            "max_context_length": max(512, min(context, 4096)),
        }
        if temperature is not None:
            try:
                params["temperature"] = max(0.0, min(float(temperature), 5.0))
            except (TypeError, ValueError):
                pass
        payload: Dict[str, Any] = {"prompt": self.build_prompt(messages), "params": params}
        selected = str(model or "").strip()
        if selected and selected not in ("aihorde-auto", AIHORDE):
            payload["models"] = [selected]
        try:
            response = await self.client.post(
                f"{base_url}/generate/text/async",
                json=payload,
                headers=self.headers(),
                timeout=httpx.Timeout(min(30.0, limit), connect=min(10.0, limit)),
            )
        except httpx.TimeoutException as exc:
            return CompletionResult(
                self.name,
                model,
                False,
                0,
                int((time.perf_counter() - started) * 1000),
                usage=zero,
                error=redact_secrets(str(exc)[:300] or "timeout"),
                error_class="timeout",
            )
        except Exception as exc:  # noqa: BLE001
            return CompletionResult(
                self.name,
                model,
                False,
                0,
                int((time.perf_counter() - started) * 1000),
                usage=zero,
                error=redact_secrets(str(exc)[:300]),
                error_class="network",
            )
        if response.status_code >= 400:
            text = redact_secrets((response.text or f"HTTP {response.status_code}")[:300])
            return CompletionResult(
                self.name,
                model,
                False,
                response.status_code,
                int((time.perf_counter() - started) * 1000),
                usage=zero,
                error=text,
                error_class=classify_failure(response.status_code, text) or "http_error",
                retry_after=parse_retry_after(response.headers),
            )
        try:
            submitted = response.json()
        except Exception:  # noqa: BLE001
            submitted = {}
        if not isinstance(submitted, dict):
            submitted = {}
        job_id = str(submitted.get("id") or "").strip()
        if not job_id:
            text = upstream_error_text(submitted, "AI Horde returned no job id", response.status_code)
            return CompletionResult(
                self.name,
                model,
                False,
                response.status_code,
                int((time.perf_counter() - started) * 1000),
                usage=zero,
                error=text,
                error_class="generation_failed",
            )
        status_url = f"{base_url}/generate/text/status/{job_id}"
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return CompletionResult(
                    self.name,
                    model,
                    False,
                    0,
                    int((time.perf_counter() - started) * 1000),
                    usage=zero,
                    error="timed out waiting for AI Horde",
                    error_class="timeout",
                )
            await asyncio.sleep(min(poll_interval, remaining))
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return CompletionResult(
                    self.name,
                    model,
                    False,
                    0,
                    int((time.perf_counter() - started) * 1000),
                    usage=zero,
                    error="timed out waiting for AI Horde",
                    error_class="timeout",
                )
            try:
                poll = await self.client.get(
                    status_url,
                    headers=self.headers(),
                    timeout=httpx.Timeout(min(30.0, remaining), connect=min(10.0, remaining)),
                )
            except httpx.TimeoutException as exc:
                return CompletionResult(
                    self.name,
                    model,
                    False,
                    0,
                    int((time.perf_counter() - started) * 1000),
                    usage=zero,
                    error=redact_secrets(str(exc)[:300] or "timeout"),
                    error_class="timeout",
                )
            except Exception as exc:  # noqa: BLE001
                return CompletionResult(
                    self.name,
                    model,
                    False,
                    0,
                    int((time.perf_counter() - started) * 1000),
                    usage=zero,
                    error=redact_secrets(str(exc)[:300]),
                    error_class="network",
                )
            if poll.status_code >= 400:
                text = redact_secrets((poll.text or f"HTTP {poll.status_code}")[:300])
                return CompletionResult(
                    self.name,
                    model,
                    False,
                    poll.status_code,
                    int((time.perf_counter() - started) * 1000),
                    usage=zero,
                    error=text,
                    error_class=classify_failure(poll.status_code, text) or "http_error",
                    retry_after=parse_retry_after(poll.headers),
                )
            try:
                status = poll.json()
            except Exception:  # noqa: BLE001
                status = {}
            if not isinstance(status, dict):
                status = {}
            if status.get("faulted"):
                text = upstream_error_text(status, "the AI Horde generation failed", 200)
                return CompletionResult(
                    self.name,
                    model,
                    False,
                    200,
                    int((time.perf_counter() - started) * 1000),
                    usage=zero,
                    error=text,
                    error_class="generation_failed",
                )
            if not status.get("done"):
                continue
            generations = status.get("generations") if isinstance(status.get("generations"), list) else []
            content = ""
            if generations and isinstance(generations[0], dict):
                content = str(generations[0].get("text") or "")
            if not content.strip():
                return CompletionResult(
                    self.name,
                    model,
                    False,
                    200,
                    int((time.perf_counter() - started) * 1000),
                    usage=zero,
                    error="the model returned an empty answer",
                    error_class="empty_response",
                )
            return CompletionResult(
                self.name,
                model,
                True,
                200,
                int((time.perf_counter() - started) * 1000),
                content=content,
                finish_reason="stop",
                usage=zero,
            )

    async def stream(
        self,
        *,
        model: str,
        messages: List[Dict[str, str]],
        temperature: Optional[float],
        max_tokens: int,
        timeout: float,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> AsyncIterator[StreamEvent]:
        async for event in buffered_stream(
            self,
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
        ):
            yield event


class KiloProvider(OpenAICompatibleProvider):
    """Kilo Gateway public free models: OpenAI-compatible, no key required."""

    name = KILO
    title = "Kilo Gateway (free)"
    endpoint = "/chat/completions"
    keyless = True

    @property
    def key(self) -> str:
        return (self.settings.kilo_api_key or "").strip() or (
            os.environ.get("KILO_API_KEY") or ""
        ).strip()

    @property
    def base(self) -> str:
        return (self.settings.kilo_base or "https://ai-gateway.kilo.ai/api/v1").strip().rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(
            self.settings.kilo_enabled
            and self.base
            and split_csv(self.settings.kilo_models)
        )

    @property
    def default_timeout(self) -> float:
        return float(self.settings.kilo_timeout)

    def models(self) -> List[ModelSpec]:
        if not (self.settings.kilo_enabled and self.base):
            return []
        return configured_model_specs(
            KILO,
            split_csv(self.settings.kilo_models),
            note="keyless-free",
            capabilities={"tools": True, "coding": True},
        )

    def routes(self) -> List[str]:
        # The first free model is the fast routing model; the other public free
        # models stay available as explicit model ids.
        return [spec.model for spec in self.models()[:1]]


def build_providers(settings: Settings, client: httpx.AsyncClient) -> Dict[str, OpenAICompatibleProvider]:
    """The provider registry. Add a new provider by implementing the base class here."""
    return {
        DEEPSEEK: DeepSeekProvider(settings, client),
        NVIDIA: NvidiaProvider(settings, client),
        GEMINI: GeminiProvider(settings, client),
        OPENROUTER: OpenRouterProvider(settings, client),
        POLLINATIONS: PollinationsProvider(settings, client),
        POLLINATIONS_GATEWAY: PollinationsGatewayProvider(settings, client),
        DUCKDUCKGO: DuckDuckGoProvider(settings, client),
        AIFREE: AIFreeForeverProvider(settings, client),
        AIHORDE: AIHordeProvider(settings, client),
        FREE_GATEWAY: FreeGatewayProvider(settings, client),
        FREE_CODE: FreeCodeProvider(settings, client),
        KILO: KiloProvider(settings, client),
    }
