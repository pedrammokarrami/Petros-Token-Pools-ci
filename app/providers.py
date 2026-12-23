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

import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import httpx

from .config import Settings
from .utils import redact_secrets

log = logging.getLogger(__name__)

DEEPSEEK = "deepseek"
NVIDIA = "nvidia"
PROVIDER_NAMES: Tuple[str, ...] = (DEEPSEEK, NVIDIA)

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

    def __init__(self, error_class: str, status: int = 0, message: str = "") -> None:
        super().__init__(message or error_class)
        self.error_class = error_class or "unknown"
        self.status = int(status)
        self.message = message or error_class


@dataclass
class StreamEvent:
    kind: str  # "delta" | "usage" | "done"
    content: str = ""
    reasoning_content: str = ""
    finish_reason: str = ""
    usage: Optional[Dict[str, int]] = None


class OpenAICompatibleProvider:
    """Shared chat-completions client for OpenAI-compatible providers."""

    name: str = ""
    title: str = ""
    endpoint: str = "/v1/chat/completions"

    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        self.settings = settings
        self.client = client

    @property
    def key(self) -> str:
        raise NotImplementedError

    @property
    def configured(self) -> bool:
        return bool(self.key)

    @property
    def base(self) -> str:
        raise NotImplementedError

    @property
    def default_timeout(self) -> float:
        raise NotImplementedError

    def send_stream_options(self) -> bool:
        return False

    def models(self) -> List[ModelSpec]:
        raise NotImplementedError

    def routes(self) -> List[str]:
        return [spec.model for spec in self.models()]

    def headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def build_payload(
        self,
        *,
        model: str,
        messages: List[Dict[str, str]],
        temperature: Optional[float],
        max_tokens: int,
        stream: bool,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": int(max_tokens),
            "stream": bool(stream),
        }
        if temperature is not None:
            payload["temperature"] = float(temperature)
        if stream and self.send_stream_options():
            payload["stream_options"] = {"include_usage": True}
        return payload

    async def complete(
        self,
        *,
        model: str,
        messages: List[Dict[str, str]],
        temperature: Optional[float],
        max_tokens: int,
        timeout: float,
    ) -> CompletionResult:
        started = time.perf_counter()
        zero = {name: 0 for name in COUNTER_FIELDS}
        if not self.configured:
            return CompletionResult(
                self.name, model, False, 0, 0, usage=zero, error="no_key", error_class="not_configured"
            )
        url = self.base + self.endpoint
        payload = self.build_payload(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=False,
        )
        limit = max(1.0, min(float(timeout), float(self.default_timeout)))
        try:
            response = await self.client.post(
                url,
                json=payload,
                headers=self.headers(),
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
        if response.status_code >= 400:
            error_text = upstream_error_text(data, response.text[:300], response.status_code)
            error_class = classify_failure(response.status_code, error_text)
        error_obj = data.get("error")
        content = ""
        reasoning = ""
        finish_reason = ""
        choices = data.get("choices") if isinstance(data.get("choices"), list) else []
        if choices and isinstance(choices[0], dict):
            choice = choices[0]
            message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
            content = message_text(message.get("content"))
            reasoning = str(message.get("reasoning_content") or message.get("reasoning") or "")
            finish_reason = str(choice.get("finish_reason") or "")
        if response.status_code < 400 and error_obj is not None:
            error_text = upstream_error_text(data, "generation failed", 200)
            error_class = "generation_failed"
        if not error_class and not content and not reasoning:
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
        )

    async def stream(
        self,
        *,
        model: str,
        messages: List[Dict[str, str]],
        temperature: Optional[float],
        max_tokens: int,
        timeout: float,
    ) -> AsyncIterator[StreamEvent]:
        if not self.configured:
            raise ProviderCallError("not_configured", 0, "no_key")
        url = self.base + self.endpoint
        payload = self.build_payload(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=True,
        )
        limit = max(1.0, min(float(timeout), float(self.default_timeout)))
        request_timeout = httpx.Timeout(limit, connect=min(10.0, limit))
        status = 0
        try:
            async with self.client.stream(
                "POST", url, json=payload, headers=self.headers(), timeout=request_timeout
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
                        classify_failure(status, text) or "http_error", status, text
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
                    if content or reasoning:
                        yield StreamEvent(kind="delta", content=content, reasoning_content=reasoning)
                    if finish:
                        yield StreamEvent(kind="done", finish_reason=finish)
        except ProviderCallError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderCallError("timeout", status, redact_secrets(str(exc)[:300] or "timeout")) from None
        except Exception as exc:  # noqa: BLE001
            raise ProviderCallError("network", status, redact_secrets(str(exc)[:300])) from None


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


def build_providers(settings: Settings, client: httpx.AsyncClient) -> Dict[str, OpenAICompatibleProvider]:
    """The provider registry. Add a new provider by implementing the base class here."""
    return {
        DEEPSEEK: DeepSeekProvider(settings, client),
        NVIDIA: NvidiaProvider(settings, client),
    }
