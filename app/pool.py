"""Provider pool: routing, failover, streaming, circuits, usage and cost.

The pool owns every provider-side decision of Petros Token Pools:

* choose the eligible candidate chain (auto route across configured providers,
  or the one explicitly named model),
* call the provider, fail over on a real failure before any client byte,
* keep per-model circuits with exponential cooldown and skip open circuits,
* stream OpenAI-compatible SSE chunks,
* record exact usage, cost and an audit row for every request.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import httpx

from .config import Settings
from .keyring import ProviderKeyRing
from .providers import (
    COUNTER_FIELDS,
    DEEPSEEK,
    NVIDIA,
    PERSISTENT_CLASSES,
    PROVIDER_LEVEL_CLASSES,
    PROVIDER_NAMES,
    REQUEST_CLASSES,
    TRANSIENT_CLASSES,
    USAGE_FIELDS,
    CompletionResult,
    ModelSpec,
    OpenAICompatibleProvider,
    ProviderCallError,
    StreamEvent,
    _float,
    _int,
    build_providers,
    parse_usage,
)
from .store import StateStore
from .router import ModelRouter
from .utils import now_iso, redact_secrets

log = logging.getLogger(__name__)

HEALTH_KEY = "health"
USAGE_KEY = "usage"
RECENT_KEPT = 50
COUNTER_KEYS = ("requests", "errors") + USAGE_FIELDS + ("cost_usd",)
QUOTA_TTL_S = 2 * 24 * 3600
QUOTA_LIMITS_KEY = "quota_limits"
# Upstream failures that mean the key itself hit its limit or was refused:
# the pool switches to the next key in the ring for the whole backend.
# (A 401 auth failure stays a provider-level failure and opens its circuit.)
KEY_LIMIT_CLASSES = {"rate_limited", "balance", "forbidden"}


def utc_day(now: Optional[float] = None) -> str:
    """The UTC calendar day a daily quota counter belongs to."""
    stamp = time.time() if now is None else now
    return time.strftime("%Y-%m-%d", time.gmtime(stamp))


def seconds_until_utc_midnight(now: Optional[float] = None) -> int:
    stamp = time.time() if now is None else now
    day_end = (int(stamp) // 86400 + 1) * 86400
    return max(1, int(day_end - stamp))


class DailyQuota:
    """Per-provider daily request/token counters (UTC day) kept in the state store.

    A provider whose counter reached its configured limit is skipped during
    planning and the next provider answers; the counters expire after two days
    so an old day never leaks into a new one. A limit of 0 means unlimited.
    Limits start from the environment and the operator panel may override them
    at runtime (persisted in the state store).
    """

    def __init__(self, settings: Settings, store: StateStore) -> None:
        self.settings = settings
        self.store = store
        self.request_limits = dict(settings.daily_request_limits)
        self.token_limits = dict(settings.daily_token_limits)
        self._overrides: Optional[Dict[str, Dict[str, int]]] = None
        self._overrides_at = 0.0

    def _empty_overrides(self) -> Dict[str, Dict[str, int]]:
        return {"requests": {}, "tokens": {}}

    async def _load_overrides(self, force: bool = False) -> Dict[str, Dict[str, int]]:
        now = time.time()
        if not force and self._overrides is not None and now - self._overrides_at < 5.0:
            return self._overrides
        stored = await self.store.get_json(self.store.key(QUOTA_LIMITS_KEY))
        clean = self._empty_overrides()
        if isinstance(stored, dict):
            for kind in ("requests", "tokens"):
                raw = stored.get(kind)
                if not isinstance(raw, dict):
                    continue
                for name, value in raw.items():
                    if name in PROVIDER_NAMES:
                        clean[kind][str(name)] = _int(value)
        self._overrides = clean
        self._overrides_at = now
        return clean

    async def limits(self, provider: str) -> Tuple[int, int]:
        overrides = await self._load_overrides()
        request_limit = overrides["requests"].get(
            provider, _int(self.request_limits.get(provider))
        )
        token_limit = overrides["tokens"].get(
            provider, _int(self.token_limits.get(provider))
        )
        return request_limit, token_limit

    async def set_limits(self, updates: Dict[str, Dict[str, Optional[int]]]) -> None:
        overrides = await self._load_overrides(force=True)
        for provider, limits in updates.items():
            if provider not in PROVIDER_NAMES:
                continue
            for kind in ("requests", "tokens"):
                if kind not in limits:
                    continue
                value = limits[kind]
                if value is None:
                    overrides[kind].pop(provider, None)
                else:
                    overrides[kind][provider] = max(0, _int(value))
        await self.store.set_json(self.store.key(QUOTA_LIMITS_KEY), overrides)
        self._overrides = overrides
        self._overrides_at = time.time()

    async def limits_view(self) -> List[Dict[str, Any]]:
        overrides = await self._load_overrides()
        rows: List[Dict[str, Any]] = []
        for provider in PROVIDER_NAMES:
            env_requests = _int(self.request_limits.get(provider))
            env_tokens = _int(self.token_limits.get(provider))
            rows.append(
                {
                    "provider": provider,
                    "requests": overrides["requests"].get(provider, env_requests),
                    "tokens": overrides["tokens"].get(provider, env_tokens),
                    "requests_override": provider in overrides["requests"],
                    "tokens_override": provider in overrides["tokens"],
                    "requests_env": env_requests,
                    "tokens_env": env_tokens,
                }
            )
        return rows

    def _keys(self, provider: str, day: Optional[str] = None) -> Tuple[str, str]:
        today = day or utc_day()
        base = f"quota:{provider}:{today}"
        return self.store.key(base + ":requests"), self.store.key(base + ":tokens")

    async def used(self, provider: str, day: Optional[str] = None) -> Tuple[int, int]:
        request_key, token_key = self._keys(provider, day)
        requests = await self.store.get_int(request_key)
        tokens = await self.store.get_int(token_key)
        return requests, tokens

    async def exhausted_reason(self, provider: str) -> str:
        request_limit, token_limit = await self.limits(provider)
        if request_limit <= 0 and token_limit <= 0:
            return ""
        requests, tokens = await self.used(provider)
        if request_limit > 0 and requests >= request_limit:
            return "requests"
        if token_limit > 0 and tokens >= token_limit:
            return "tokens"
        return ""

    async def record(self, provider: str, tokens: int = 0) -> None:
        # Counters are kept for every provider (not only the ones with a
        # configured limit) so the daily use is visible in /admin/health and
        # a limit added later applies to the same day.
        request_key, token_key = self._keys(provider)
        await self.store.incr(request_key, QUOTA_TTL_S, 1)
        if tokens > 0:
            await self.store.incr(token_key, QUOTA_TTL_S, tokens)

    async def status(self, provider: str) -> Dict[str, Any]:
        request_limit, token_limit = await self.limits(provider)
        day = utc_day()
        requests, tokens = await self.used(provider, day)
        return {
            "day": day,
            "requests": requests,
            "requests_limit": request_limit,
            "tokens": tokens,
            "tokens_limit": token_limit,
        }


class PoolError(Exception):
    """A sanitized, OpenAI-compatible failure of a chat request."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        error_type: str = "api_error",
        param: Optional[str] = None,
        retry_after: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message)
        self.error_type = str(error_type)
        self.param = param
        self.retry_after = retry_after

    def body(self) -> Dict[str, Any]:
        return {
            "error": {
                "message": self.message,
                "type": self.error_type,
                "param": self.param,
                "code": self.code,
            }
        }


def empty_usage() -> Dict[str, int]:
    return {name: 0 for name in USAGE_FIELDS}


def clean_usage(raw: Any) -> Dict[str, int]:
    data = raw if isinstance(raw, dict) else {}
    return {name: _int(data.get(name)) for name in USAGE_FIELDS}


def add_usage(first: Dict[str, int], second: Dict[str, int]) -> Dict[str, int]:
    return {name: _int(first.get(name)) + _int(second.get(name)) for name in USAGE_FIELDS}


def openai_usage(usage: Dict[str, Any]) -> Dict[str, Any]:
    exact = clean_usage(usage)
    return {
        "prompt_tokens": exact["prompt_tokens"],
        "completion_tokens": exact["completion_tokens"],
        "total_tokens": exact["total_tokens"],
        "prompt_tokens_details": {"cached_tokens": exact["cached_tokens"]},
        "completion_tokens_details": {"reasoning_tokens": exact["reasoning_tokens"]},
    }


def compute_cost(settings: Settings, provider: str, usage: Dict[str, Any]) -> float:
    input_rate = _float(getattr(settings, f"{provider}_input_usd_per_1m", 0.0))
    output_rate = _float(getattr(settings, f"{provider}_output_usd_per_1m", 0.0))
    prompt = _int((usage or {}).get("prompt_tokens"))
    completion = _int((usage or {}).get("completion_tokens"))
    return round((prompt * input_rate + completion * output_rate) / 1_000_000.0, 8)


class HealthTracker:
    """Per-model health and circuit state, persisted in the state store."""

    def __init__(self, settings: Settings, store: StateStore) -> None:
        self.settings = settings
        self.store = store
        self._lock = asyncio.Lock()
        self._memory: Optional[Dict[str, Any]] = None

    def default_entry(self) -> Dict[str, Any]:
        return {
            "status": "unverified",
            "failures": 0,
            "error_class": "",
            "last_error": "",
            "status_code": 0,
            "latency_ms": 0,
            "last_attempt_at": "",
            "last_success_at": "",
            "circuit_open_until": 0.0,
        }

    def _fresh(self) -> Dict[str, Any]:
        return {
            "providers": {
                name: {
                    "circuit_open_until": 0.0,
                    "last_error_class": "",
                    "last_error_at": "",
                    "models": {},
                }
                for name in PROVIDER_NAMES
            },
            "updated_at": "",
        }

    def _normalize(self, stored: Any) -> Dict[str, Any]:
        state = self._fresh()
        if not isinstance(stored, dict):
            return state
        providers = stored.get("providers")
        if isinstance(providers, dict):
            for name in PROVIDER_NAMES:
                raw = providers.get(name)
                if not isinstance(raw, dict):
                    continue
                bucket = state["providers"][name]
                bucket["circuit_open_until"] = _float(raw.get("circuit_open_until"))
                bucket["last_error_class"] = str(raw.get("last_error_class") or "")
                bucket["last_error_at"] = str(raw.get("last_error_at") or "")
                models = raw.get("models")
                if isinstance(models, dict):
                    for model, entry in models.items():
                        if not isinstance(entry, dict):
                            continue
                        clean = self.default_entry()
                        clean["status"] = str(entry.get("status") or "unverified")
                        clean["failures"] = _int(entry.get("failures"))
                        clean["error_class"] = str(entry.get("error_class") or "")
                        clean["last_error"] = str(entry.get("last_error") or "")
                        clean["status_code"] = _int(entry.get("status_code"))
                        clean["latency_ms"] = _int(entry.get("latency_ms"))
                        clean["last_attempt_at"] = str(entry.get("last_attempt_at") or "")
                        clean["last_success_at"] = str(entry.get("last_success_at") or "")
                        clean["circuit_open_until"] = _float(entry.get("circuit_open_until"))
                        bucket["models"][str(model)] = clean
        state["updated_at"] = str(stored.get("updated_at") or "")
        return state

    async def load(self) -> Dict[str, Any]:
        stored = await self.store.get_json(self.store.key(HEALTH_KEY))
        if isinstance(stored, dict):
            state = self._normalize(stored)
            self._memory = state
            return state
        if self._memory is not None:
            return self._memory
        return self._fresh()

    async def save(self, state: Dict[str, Any]) -> None:
        state["updated_at"] = now_iso()
        self._memory = state
        await self.store.set_json(self.store.key(HEALTH_KEY), state)

    def _bucket(self, state: Dict[str, Any], provider: str) -> Dict[str, Any]:
        providers = state.setdefault("providers", {})
        bucket = providers.get(provider)
        if not isinstance(bucket, dict):
            bucket = {
                "circuit_open_until": 0.0,
                "last_error_class": "",
                "last_error_at": "",
                "models": {},
            }
            providers[provider] = bucket
        bucket.setdefault("models", {})
        return bucket

    def peek(self, state: Dict[str, Any], provider: str, model: str) -> Dict[str, Any]:
        bucket = (state.get("providers") or {}).get(provider) or {}
        entry = (bucket.get("models") or {}).get(model)
        return entry if isinstance(entry, dict) else self.default_entry()

    def _ensure_entry(self, state: Dict[str, Any], provider: str, model: str) -> Dict[str, Any]:
        bucket = self._bucket(state, provider)
        models = bucket["models"]
        entry = models.get(model)
        if not isinstance(entry, dict):
            entry = self.default_entry()
            models[model] = entry
            return entry
        for key, value in self.default_entry().items():
            entry.setdefault(key, value)
        return entry

    def eligible(self, state: Dict[str, Any], provider: str, model: str, now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        bucket = self._bucket(state, provider)
        if _float(bucket.get("circuit_open_until")) > now:
            return False
        entry = self.peek(state, provider, model)
        return _float(entry.get("circuit_open_until")) <= now

    def _cooldown(
        self,
        error_class: str,
        failures: int,
        retry_after: Optional[int] = None,
    ) -> float:
        if error_class in PROVIDER_LEVEL_CLASSES or error_class in PERSISTENT_CLASSES:
            return max(1.0, float(self.settings.unavailable_cooldown_seconds))
        if error_class == "rate_limited":
            default = max(1.0, float(self.settings.rate_limit_cooldown_seconds))
            ceiling = max(default, float(self.settings.unavailable_cooldown_seconds))
            if retry_after:
                return min(max(1.0, float(retry_after)), ceiling)
            return min(default, ceiling)
        base = max(1.0, float(self.settings.cooldown_seconds))
        ceiling = max(base, float(self.settings.unavailable_cooldown_seconds))
        return min(base * (2 ** max(0, failures - 1)), ceiling)

    async def record_success(self, provider: str, model: str, latency_ms: int) -> None:
        async with self._lock:
            state = await self.load()
            entry = self._ensure_entry(state, provider, model)
            bucket = self._bucket(state, provider)
            entry["status"] = "healthy"
            entry["failures"] = 0
            entry["error_class"] = ""
            entry["last_error"] = ""
            entry["status_code"] = 200
            entry["latency_ms"] = max(0, int(latency_ms))
            entry["last_attempt_at"] = now_iso()
            entry["last_success_at"] = entry["last_attempt_at"]
            entry["circuit_open_until"] = 0.0
            bucket["circuit_open_until"] = 0.0
            bucket["last_error_class"] = ""
            await self.save(state)

    async def record_failure(
        self,
        provider: str,
        model: str,
        error_class: str,
        status: int = 0,
        message: str = "",
        retry_after: Optional[int] = None,
    ) -> None:
        error_class = error_class or "unknown"
        async with self._lock:
            state = await self.load()
            entry = self._ensure_entry(state, provider, model)
            bucket = self._bucket(state, provider)
            now = time.time()
            entry["failures"] = _int(entry.get("failures")) + 1
            entry["error_class"] = error_class
            entry["last_error"] = redact_secrets(str(message or ""))[:300]
            entry["status_code"] = _int(status)
            entry["last_attempt_at"] = now_iso()
            threshold = max(1, int(self.settings.failure_threshold))
            if error_class in PERSISTENT_CLASSES or error_class in PROVIDER_LEVEL_CLASSES:
                entry["status"] = "unavailable"
            elif entry["failures"] >= threshold:
                entry["status"] = "unavailable"
            else:
                entry["status"] = "degraded"
            cooldown = self._cooldown(error_class, entry["failures"], retry_after)
            entry["circuit_open_until"] = now + cooldown
            if error_class in PROVIDER_LEVEL_CLASSES:
                bucket["last_error_class"] = error_class
                bucket["last_error_at"] = now_iso()
                bucket["circuit_open_until"] = now + cooldown
            await self.save(state)

    async def reset(self, provider: Optional[str] = None) -> List[str]:
        """Close the open circuits of one provider (or every provider)."""
        async with self._lock:
            state = await self.load()
            targets = [provider] if provider else list(PROVIDER_NAMES)
            for name in targets:
                if name not in PROVIDER_NAMES:
                    continue
                bucket = self._bucket(state, name)
                bucket["circuit_open_until"] = 0.0
                bucket["last_error_class"] = ""
                bucket["last_error_at"] = ""
                for model in list((bucket.get("models") or {}).keys()):
                    bucket["models"][model] = self.default_entry()
            await self.save(state)
            return [name for name in targets if name in PROVIDER_NAMES]


class UsageLedger:
    """Exact usage, cost and request audit persisted in the state store."""

    def __init__(self, settings: Settings, store: StateStore) -> None:
        self.settings = settings
        self.store = store
        self._lock = asyncio.Lock()

    def _empty_counters(self) -> Dict[str, Any]:
        counters: Dict[str, Any] = {key: 0 for key in COUNTER_KEYS}
        counters["cost_usd"] = 0.0
        return counters

    def _fresh(self) -> Dict[str, Any]:
        return {
            "totals": self._empty_counters(),
            "providers": {name: self._empty_counters() for name in PROVIDER_NAMES},
            "models": {},
            "recent": [],
            "updated_at": "",
        }

    def _clean_counters(self, raw: Any) -> Dict[str, Any]:
        source = raw if isinstance(raw, dict) else {}
        counters = self._empty_counters()
        for key in COUNTER_KEYS:
            if key == "cost_usd":
                counters[key] = round(_float(source.get(key)), 8)
            else:
                counters[key] = _int(source.get(key))
        return counters

    def _normalize(self, stored: Any) -> Dict[str, Any]:
        state = self._fresh()
        if not isinstance(stored, dict):
            return state
        state["totals"] = self._clean_counters(stored.get("totals"))
        providers = stored.get("providers")
        if isinstance(providers, dict):
            for name in PROVIDER_NAMES:
                state["providers"][name] = self._clean_counters(providers.get(name))
        models = stored.get("models")
        if isinstance(models, dict):
            for name, counters in models.items():
                if isinstance(counters, dict):
                    state["models"][str(name)] = self._clean_counters(counters)
        recent = stored.get("recent")
        if isinstance(recent, list):
            state["recent"] = [item for item in recent if isinstance(item, dict)][-RECENT_KEPT:]
        state["updated_at"] = str(stored.get("updated_at") or "")
        return state

    async def load(self) -> Dict[str, Any]:
        stored = await self.store.get_json(self.store.key(USAGE_KEY))
        if isinstance(stored, dict):
            return self._normalize(stored)
        return self._fresh()

    async def record(self, entry: Dict[str, Any]) -> None:
        async with self._lock:
            state = await self.load()
            usage = clean_usage(entry.get("usage"))
            cost = _float(entry.get("cost_usd"))
            success = bool(entry.get("success"))
            provider = str(entry.get("provider") or "unknown")
            model = str(entry.get("resolved_model") or "")
            for target in (state["totals"], state["providers"].setdefault(provider, self._empty_counters())):
                target["requests"] = _int(target.get("requests")) + 1
                if not success:
                    target["errors"] = _int(target.get("errors")) + 1
                for field in USAGE_FIELDS:
                    target[field] = _int(target.get(field)) + _int(usage.get(field))
                target["cost_usd"] = round(_float(target.get("cost_usd")) + cost, 8)
            if model:
                model_target = state["models"].setdefault(model, self._empty_counters())
                model_target["requests"] = _int(model_target.get("requests")) + 1
                if not success:
                    model_target["errors"] = _int(model_target.get("errors")) + 1
                for field in USAGE_FIELDS:
                    model_target[field] = _int(model_target.get(field)) + _int(usage.get(field))
                model_target["cost_usd"] = round(_float(model_target.get("cost_usd")) + cost, 8)
            recent = list(state.get("recent") or [])
            recent.append(entry)
            state["recent"] = recent[-RECENT_KEPT:]
            state["updated_at"] = now_iso()
            await self.store.set_json(self.store.key(USAGE_KEY), state)


class ProviderPool:
    def __init__(self, settings: Settings, client: httpx.AsyncClient, store: StateStore) -> None:
        self.settings = settings
        self.client = client
        self.store = store
        self.health = HealthTracker(settings, store)
        self.ledger = UsageLedger(settings, store)
        self.quota = DailyQuota(settings, store)
        self.keyring = ProviderKeyRing(settings, store)
        self.router = ModelRouter(settings, client)
        self.providers = build_providers(settings, client)
        for provider in self.providers.values():
            provider.keyring = self.keyring

    # -- catalog and planning --------------------------------------------
    def configured_providers(self) -> List[str]:
        return [name for name in self.settings.provider_order_list if self.providers[name].configured]

    def model_catalog(self) -> List[Dict[str, Any]]:
        created = int(time.time())
        auto_meta: Dict[str, Any] = {
            "role": "auto-router",
            "providers_configured": len(self.configured_providers()),
        }
        if self.router.enabled:
            router_meta: Dict[str, Any] = {
                "provider": self.router.provider,
                "model": self.router.model_name,
                "mode": "first",
            }
            chain = self.router.chain_meta()
            if len(chain) > 1:
                router_meta["chain"] = chain
            auto_meta["router"] = router_meta
        items: List[Dict[str, Any]] = [
            {
                "id": self.settings.default_model,
                "object": "model",
                "created": created,
                "owned_by": "petros-token-pools",
                "petros": auto_meta,
            }
        ]
        seen_ids = {self.settings.default_model}
        for provider_name in self.configured_providers():
            provider = self.providers[provider_name]
            for spec in provider.models():
                if spec.model in seen_ids:
                    continue
                seen_ids.add(spec.model)
                items.append(
                    {
                        "id": spec.model,
                        "object": "model",
                        "created": created,
                        "owned_by": "petros-token-pools",
                        "petros": {
                            "provider": provider_name,
                            "registry": spec.registry_note,
                            "capabilities": spec.capabilities,
                        },
                    }
                )
        return items

    def _known_models(self) -> Dict[str, str]:
        known: Dict[str, str] = {}
        # Configured providers win a model id another provider also lists.
        for configured in (True, False):
            for provider_name in PROVIDER_NAMES:
                provider = self.providers[provider_name]
                if provider.configured != configured:
                    continue
                for spec in provider.models():
                    known.setdefault(spec.model, provider_name)
        return known

    def _router_choices(self, candidates: List[Dict[str, str]]) -> List[Dict[str, Any]]:
        specs: Dict[Tuple[str, str], ModelSpec] = {}
        for candidate in candidates:
            provider_name = candidate["provider"]
            if provider_name not in self.providers:
                continue
            provider = self.providers[provider_name]
            for spec in provider.models():
                specs[(provider_name, spec.model)] = spec
        choices: List[Dict[str, Any]] = []
        for candidate in candidates:
            provider_name = candidate["provider"]
            provider = self.providers[provider_name]
            spec = specs.get((provider_name, candidate["model"]))
            choices.append(
                {
                    "provider": provider_name,
                    "model": candidate["model"],
                    "title": getattr(provider, "title", "") or "",
                    "capabilities": dict(spec.capabilities) if spec else {},
                    "registry": spec.registry_note if spec else "",
                }
            )
        return choices

    async def _auto_chain(
        self,
        state: Dict[str, Any],
        now: float,
        skipped: List[Dict[str, str]],
        tools: bool = False,
    ) -> List[Dict[str, str]]:
        """Candidates of ``petros-auto``: provider order, quota and circuits applied.

        Providers are interleaved round-robin: every provider's first eligible
        model appears before any provider's second model, so one provider with
        many model ids cannot fill ``PETROS_MAX_ATTEMPTS`` and hide the next
        provider from failover. When the request carries tools, providers that
        cannot call them (AI Horde, DuckDuckGo, AIFreeForever) are skipped so
        Claude Code never receives a tool-less answer after a rate limit.
        """
        provider_routes: List[List[Dict[str, str]]] = []
        for provider_name in self.settings.provider_order_list:
            provider = self.providers[provider_name]
            if not provider.configured:
                skipped.append({"provider": provider_name, "reason": "not_configured"})
                continue
            if tools and not bool(getattr(provider, "supports_tools", True)):
                skipped.append({"provider": provider_name, "reason": "no_tool_support"})
                continue
            if not self.keyring.available(
                provider_name, provider.key, bool(getattr(provider, "keyless", False))
            ):
                skipped.append({"provider": provider_name, "reason": "keys_exhausted"})
                continue
            quota_reason = await self.quota.exhausted_reason(provider_name)
            if quota_reason:
                skipped.append(
                    {
                        "provider": provider_name,
                        "reason": "daily_quota",
                        "quota": quota_reason,
                    }
                )
                continue
            routes: List[Dict[str, str]] = []
            all_routes = list(provider.routes())
            for model_id in all_routes:
                if self.health.eligible(state, provider_name, model_id, now):
                    routes.append({"provider": provider_name, "model": model_id})
                else:
                    entry = self.health.peek(state, provider_name, model_id)
                    skipped.append(
                        {
                            "provider": provider_name,
                            "model": model_id,
                            "reason": "circuit_open",
                            "error_class": str(entry.get("error_class") or ""),
                        }
                    )
            if tools and not routes and all_routes:
                # A tool request has very few providers that can serve it; do
                # not answer 503 while the only tool-capable provider's circuit
                # is merely resting. Try its first route as a half-open probe.
                routes.append({"provider": provider_name, "model": all_routes[0]})
            if routes:
                provider_routes.append(routes)
        candidates: List[Dict[str, str]] = []
        round_index = 0
        while any(round_index < len(routes) for routes in provider_routes):
            for routes in provider_routes:
                if round_index < len(routes):
                    candidates.append(routes[round_index])
            round_index += 1
        return candidates

    async def _plan_internal(
        self,
        requested_model: str,
        messages: Optional[List[Dict[str, Any]]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[List[Dict[str, str]], List[Dict[str, str]], Optional[Dict[str, Any]]]:
        await self.keyring.refresh()
        model = (requested_model or self.settings.default_model).strip() or self.settings.default_model
        state = await self.health.load()
        now = time.time()
        skipped: List[Dict[str, str]] = []
        max_attempts = max(1, int(self.settings.max_attempts))
        needs_tools = bool(tools)
        if model == self.settings.default_model:
            candidates = await self._auto_chain(state, now, skipped, tools=needs_tools)
            router_meta: Optional[Dict[str, Any]] = None
            if messages is not None and self.router.enabled and candidates:
                decision = await self.router.select(
                    candidates=self._router_choices(candidates),
                    messages=messages,
                    tools=tools,
                    timeout=float(self.settings.router_timeout),
                )
                router_meta = decision.meta()
                if decision.selected_model:
                    selected = next(
                        (
                            candidate
                            for candidate in candidates
                            if candidate["model"] == decision.selected_model
                            and (
                                not decision.selected_provider
                                or candidate["provider"] == decision.selected_provider
                            )
                        ),
                        None,
                    )
                    if selected is not None:
                        candidates = [selected] + [
                            candidate for candidate in candidates if candidate is not selected
                        ]
            return candidates[:max_attempts], skipped, router_meta
        provider_name = self._known_models().get(model)
        if provider_name is None:
            raise PoolError(
                404,
                "model_not_found",
                f"The model '{model}' does not exist.",
                error_type="invalid_request_error",
                param="model",
            )
        provider = self.providers[provider_name]
        if not provider.configured:
            raise PoolError(
                503,
                "provider_not_configured",
                "The provider for that model is not configured on this server.",
            )
        if not self.keyring.available(
            provider_name, provider.key, bool(getattr(provider, "keyless", False))
        ):
            wait = await self.keyring.retry_after(provider_name, provider.key)
            raise PoolError(
                429,
                "rate_limit_exceeded",
                "All API keys for that provider are rate limited; retry shortly.",
                error_type="rate_limit_error",
                retry_after=int(wait or self.settings.rate_limit_cooldown_seconds),
            )
        quota_reason = await self.quota.exhausted_reason(provider_name)
        if quota_reason:
            raise PoolError(
                429,
                "daily_quota_exceeded",
                "The provider's daily quota is used up; retry after the UTC daily reset.",
                error_type="rate_limit_error",
                retry_after=seconds_until_utc_midnight(),
            )
        # The named model is attempted first, even when its circuit is open.
        # If it fails for any reason the pool fails over to the auto chain (the
        # provider order petros-auto uses) so the request is not lost.
        explicit = [{"provider": provider_name, "model": model}]
        fallbacks = await self._auto_chain(state, now, [], tools=needs_tools)
        chain = explicit + [
            candidate
            for candidate in fallbacks
            if not (
                candidate["provider"] == provider_name and candidate["model"] == model
            )
        ]
        return chain[:max_attempts], skipped, None

    async def plan(self, requested_model: str) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
        candidates, skipped, _router = await self._plan_internal(requested_model)
        return candidates, skipped

    async def plan_for_request(
        self,
        requested_model: str,
        messages: Optional[List[Dict[str, Any]]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[List[Dict[str, str]], List[Dict[str, str]], Optional[Dict[str, Any]]]:
        return await self._plan_internal(requested_model, messages, tools)

    def _no_candidates_error(self, tools: bool = False) -> PoolError:
        configured = any(provider.configured for provider in self.providers.values())
        if not configured:
            return PoolError(503, "provider_not_configured", "No AI provider is configured on this server.")
        if tools:
            return PoolError(
                503,
                "model_unavailable",
                "No tool-capable AI provider is currently available; retry shortly.",
                error_type="overloaded_error",
                retry_after=max(1, int(self.settings.rate_limit_cooldown_seconds)),
            )
        return PoolError(503, "model_unavailable", "No model is currently available; retry shortly.")

    def _error_from(self, result: CompletionResult) -> PoolError:
        error_class = (result.error_class or "").strip().lower()
        if error_class == "not_configured":
            return PoolError(503, "provider_not_configured", "No AI provider is configured on this server.")
        if error_class == "keys_exhausted":
            return PoolError(
                429,
                "rate_limit_exceeded",
                "All API keys for the model provider are rate limited; retry shortly.",
                error_type="rate_limit_error",
                retry_after=int(self.settings.rate_limit_cooldown_seconds),
            )
        if error_class == "timeout":
            return PoolError(504, "upstream_timeout", "The model did not answer in time.")
        if error_class == "rate_limited":
            retry_after = result.retry_after or int(self.settings.rate_limit_cooldown_seconds)
            return PoolError(
                429,
                "rate_limit_exceeded",
                "The model is rate limiting requests; retry shortly.",
                error_type="rate_limit_error",
                retry_after=int(retry_after),
            )
        if error_class == "invalid_request":
            return PoolError(
                400,
                "invalid_request",
                "The model rejected the request as invalid.",
                error_type="invalid_request_error",
            )
        if error_class == "content_blocked":
            return PoolError(
                400,
                "content_filter",
                "The request was blocked by the model's content filter.",
                error_type="invalid_request_error",
            )
        return PoolError(502, "upstream_error", "The model request failed.")

    async def _key_limit_error(
        self, result: CompletionResult, provider_name: str, provider: Any
    ) -> PoolError:
        wait = await self.keyring.retry_after(provider_name, provider.key)
        retry_after = result.retry_after or wait or int(self.settings.rate_limit_cooldown_seconds)
        return PoolError(
            429,
            "rate_limit_exceeded",
            "The model provider is rate limiting requests; retry shortly.",
            error_type="rate_limit_error",
            retry_after=int(retry_after),
        )

    # -- ledger and logging ----------------------------------------------
    async def _record(
        self,
        *,
        request_id: str,
        api_key_id: str,
        requested_model: str,
        provider: str,
        resolved_model: str,
        status_code: int,
        stream: bool,
        success: bool,
        usage: Dict[str, Any],
        cost_usd: float,
        elapsed_ms: int,
        error_class: str,
        attempts: List[Dict[str, Any]],
        usage_reported: bool = True,
    ) -> None:
        exact = clean_usage(usage)
        entry = {
            "at": now_iso(),
            "request_id": request_id,
            "api_key_id": api_key_id,
            "requested_model": requested_model,
            "provider": provider,
            "resolved_model": resolved_model,
            "status_code": int(status_code),
            "stream": bool(stream),
            "success": bool(success),
            "usage": exact,
            "usage_reported": bool(usage_reported),
            "cost_usd": round(float(cost_usd), 8),
            "elapsed_ms": int(elapsed_ms),
            "error_class": str(error_class or ""),
            "attempts": attempts,
        }
        try:
            await self.ledger.record(entry)
        except Exception as exc:  # noqa: BLE001 - accounting never breaks a response
            log.warning("usage ledger write failed: %s", exc)
        log.info(
            "request=%s key=%s requested_model=%s provider=%s resolved_model=%s status=%s "
            "stream=%s success=%s prompt_tokens=%s completion_tokens=%s total_tokens=%s "
            "cost_usd=%s elapsed_ms=%s error_class=%s attempts=%s",
            request_id,
            api_key_id,
            requested_model,
            provider or "-",
            resolved_model or "-",
            status_code,
            stream,
            success,
            exact["prompt_tokens"],
            exact["completion_tokens"],
            exact["total_tokens"],
            round(float(cost_usd), 8),
            elapsed_ms,
            error_class or "-",
            len(attempts),
        )

    # -- response builders ------------------------------------------------
    def _meta(
        self,
        *,
        request_id: str,
        requested_model: str,
        provider: str,
        model: str,
        attempts: List[Dict[str, Any]],
        cost_usd: float,
        elapsed_ms: int,
        stream: bool,
        router: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        failover_from = [f"{item['provider']}:{item['model']}" for item in attempts[:-1]]
        meta: Dict[str, Any] = {
            "request_id": request_id,
            "requested_model": requested_model,
            "provider": provider,
            "model": model,
            "failover_from": failover_from,
            "attempts": len(attempts),
            "cost_usd": round(float(cost_usd), 8),
            "elapsed_ms": int(elapsed_ms),
            "stream": bool(stream),
        }
        if router is not None:
            meta["router"] = router
        return meta

    # -- non-streaming ----------------------------------------------------
    async def complete_chat(
        self,
        *,
        requested_model: str,
        messages: List[Dict[str, Any]],
        temperature: Optional[float],
        max_tokens: int,
        request_id: str,
        api_key_id: str,
        timeout: Optional[float] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> Dict[str, Any]:
        started = time.perf_counter()
        model = (requested_model or self.settings.default_model).strip() or self.settings.default_model
        candidates, _skipped, router_meta = await self.plan_for_request(
            model, messages=messages, tools=tools
        )
        if not candidates:
            raise self._no_candidates_error(tools=bool(tools))
        attempts: List[Dict[str, Any]] = []
        blocked: set = set()
        winner: Optional[CompletionResult] = None
        last_error = self._no_candidates_error(tools=bool(tools))
        for cand in candidates:
            provider_name = cand["provider"]
            model_id = cand["model"]
            provider = self.providers[provider_name]
            if provider_name in blocked:
                continue
            if await self.quota.exhausted_reason(provider_name):
                continue
            tried_keys: set = set()
            result: Optional[CompletionResult] = None
            while True:
                if not self.keyring.available(
                    provider_name, provider.key, bool(getattr(provider, "keyless", False))
                ):
                    result = CompletionResult(
                        provider_name,
                        model_id,
                        False,
                        429,
                        0,
                        usage=empty_usage(),
                        error="all API keys for this provider are rate limited",
                        error_class="keys_exhausted",
                    )
                    break
                result = await provider.complete(
                    model=model_id,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout=timeout or float(self.settings.request_timeout),
                    tools=tools,
                    tool_choice=tool_choice,
                )
                if result.key_id:
                    tried_keys.add(result.key_id)
                if result.ok:
                    break
                if result.error_class in KEY_LIMIT_CLASSES and result.key_id:
                    cooldown = float(
                        result.retry_after or self.settings.key_cooldown_seconds
                    )
                    await self.keyring.mark_exhausted(
                        provider_name, result.key_id, cooldown, result.error_class
                    )
                    next_id, _next_secret = await self.keyring.active_key(
                        provider_name, provider.key
                    )
                    if next_id and next_id not in tried_keys:
                        continue
                break
            assert result is not None
            attempts.append(result.to_attempt())
            await self.quota.record(
                provider_name,
                _int(clean_usage(result.usage).get("total_tokens")) if result.ok else 0,
            )
            if result.ok:
                await self.keyring.record_use(provider_name, result.key_id)
                await self.health.record_success(provider_name, model_id, result.elapsed_ms)
                winner = result
                break
            key_limit_failure = (
                result.error_class in KEY_LIMIT_CLASSES and bool(result.key_id)
            ) or result.error_class == "keys_exhausted"
            if result.error_class and result.error_class not in ("not_configured", "keys_exhausted"):
                await self.health.record_failure(
                    provider_name,
                    model_id,
                    result.error_class,
                    result.status,
                    result.error,
                    result.retry_after,
                )
            if key_limit_failure:
                last_error = await self._key_limit_error(result, provider_name, provider)
            else:
                last_error = self._error_from(result)
            if (
                result.error_class in PROVIDER_LEVEL_CLASSES
                or result.error_class == "keys_exhausted"
            ):
                blocked.add(provider_name)
            if result.error_class in REQUEST_CLASSES:
                break
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if winner is None:
            last_attempt = attempts[-1] if attempts else {}
            await self._record(
                request_id=request_id,
                api_key_id=api_key_id,
                requested_model=model,
                provider=str(last_attempt.get("provider") or ""),
                resolved_model=str(last_attempt.get("model") or ""),
                status_code=last_error.status_code,
                stream=False,
                success=False,
                usage=empty_usage(),
                cost_usd=0.0,
                elapsed_ms=elapsed_ms,
                error_class=str(last_attempt.get("error_class") or last_error.code),
                attempts=attempts,
            )
            raise last_error
        usage = clean_usage(winner.usage)
        cost = compute_cost(self.settings, winner.provider, usage)
        await self._record(
            request_id=request_id,
            api_key_id=api_key_id,
            requested_model=model,
            provider=winner.provider,
            resolved_model=winner.model,
            status_code=200,
            stream=False,
            success=True,
            usage=usage,
            cost_usd=cost,
            elapsed_ms=elapsed_ms,
            error_class="",
            attempts=attempts,
        )
        completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
        message: Dict[str, Any] = {"role": "assistant", "content": winner.content}
        if winner.reasoning_content:
            message["reasoning_content"] = winner.reasoning_content
        if winner.tool_calls:
            message["tool_calls"] = winner.tool_calls
        return {
            "id": completion_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": winner.model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": winner.finish_reason or ("tool_calls" if winner.tool_calls else "stop"),
                    "logprobs": None,
                }
            ],
            "usage": openai_usage(usage),
            "petros": self._meta(
                request_id=request_id,
                requested_model=model,
                provider=winner.provider,
                model=winner.model,
                attempts=attempts,
                cost_usd=cost,
                elapsed_ms=elapsed_ms,
                stream=False,
                router=router_meta,
            ),
        }

    # -- streaming --------------------------------------------------------
    async def stream_chat(
        self,
        *,
        requested_model: str,
        messages: List[Dict[str, Any]],
        temperature: Optional[float],
        max_tokens: int,
        request_id: str,
        api_key_id: str,
        timeout: Optional[float] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        started = time.perf_counter()
        model = (requested_model or self.settings.default_model).strip() or self.settings.default_model
        completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
        created = int(time.time())
        candidates, _skipped, router_meta = await self.plan_for_request(
            model, messages=messages, tools=tools
        )
        if not candidates:
            raise self._no_candidates_error(tools=bool(tools))
        attempts: List[Dict[str, Any]] = []
        blocked: set = set()
        last_error = self._no_candidates_error(tools=bool(tools))
        stop_all = False
        for cand in candidates:
            provider_name = cand["provider"]
            model_id = cand["model"]
            provider = self.providers[provider_name]
            if provider_name in blocked:
                continue
            if await self.quota.exhausted_reason(provider_name):
                continue
            tried_keys: set = set()
            while True:
                if not self.keyring.available(
                    provider_name, provider.key, bool(getattr(provider, "keyless", False))
                ):
                    attempts.append(
                        {
                            "provider": provider_name,
                            "model": model_id,
                            "ok": False,
                            "status": 429,
                            "error_class": "keys_exhausted",
                            "elapsed_ms": 0,
                        }
                    )
                    last_error = await self._key_limit_error(
                        CompletionResult(
                            provider_name,
                            model_id,
                            False,
                            429,
                            0,
                            error="all API keys for this provider are rate limited",
                            error_class="keys_exhausted",
                        ),
                        provider_name,
                        provider,
                    )
                    blocked.add(provider_name)
                    break
                emitted = False
                usage = empty_usage()
                usage_seen = False
                finish_reason = ""
                key_id = ""
                attempt_started = time.perf_counter()
                try:
                    async for event in provider.stream(
                        model=model_id,
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        timeout=timeout or float(self.settings.request_timeout),
                        tools=tools,
                        tool_choice=tool_choice,
                    ):
                        if event.kind == "usage" and event.usage:
                            usage = add_usage(usage, event.usage)
                            usage_seen = True
                            continue
                        if event.kind == "done":
                            finish_reason = event.finish_reason or finish_reason
                            if event.key_id:
                                key_id = event.key_id
                            continue
                        if event.kind != "delta":
                            continue
                        if not emitted:
                            emitted = True
                            meta = self._meta(
                                request_id=request_id,
                                requested_model=model,
                                provider=provider_name,
                                model=model_id,
                                attempts=attempts + [{"provider": provider_name, "model": model_id}],
                                cost_usd=0.0,
                                elapsed_ms=int((time.perf_counter() - started) * 1000),
                                stream=True,
                                router=router_meta,
                            )
                            yield {
                                "id": completion_id,
                                "object": "chat.completion.chunk",
                                "created": created,
                                "model": model_id,
                                "choices": [
                                    {"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}
                                ],
                                "petros": meta,
                            }
                        delta: Dict[str, Any] = {}
                        if event.content:
                            delta["content"] = event.content
                        if event.reasoning_content:
                            delta["reasoning_content"] = event.reasoning_content
                        if event.tool_calls:
                            delta["tool_calls"] = event.tool_calls
                        if delta:
                            yield {
                                "id": completion_id,
                                "object": "chat.completion.chunk",
                                "created": created,
                                "model": model_id,
                                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                            }
                    attempt_ms = int((time.perf_counter() - attempt_started) * 1000)
                    await self.quota.record(provider_name, _int(usage.get("total_tokens")))
                    await self.keyring.record_use(provider_name, key_id)
                    await self.health.record_success(provider_name, model_id, attempt_ms)
                    attempts.append(
                        {
                            "provider": provider_name,
                            "model": model_id,
                            "ok": True,
                            "status": 200,
                            "error_class": "",
                            "elapsed_ms": attempt_ms,
                        }
                    )
                    elapsed_ms = int((time.perf_counter() - started) * 1000)
                    cost = compute_cost(self.settings, provider_name, usage)
                    await self._record(
                        request_id=request_id,
                        api_key_id=api_key_id,
                        requested_model=model,
                        provider=provider_name,
                        resolved_model=model_id,
                        status_code=200,
                        stream=True,
                        success=True,
                        usage=usage,
                        cost_usd=cost,
                        elapsed_ms=elapsed_ms,
                        error_class="",
                        attempts=attempts,
                        usage_reported=usage_seen,
                    )
                    yield {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model_id,
                        "choices": [
                            {"index": 0, "delta": {}, "finish_reason": finish_reason or "stop"}
                        ],
                    }
                    if usage_seen and _int(usage.get("total_tokens")) > 0:
                        yield {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model_id,
                            "choices": [],
                            "usage": openai_usage(usage),
                        }
                    return
                except ProviderCallError as exc:
                    attempt_ms = int((time.perf_counter() - attempt_started) * 1000)
                    await self.quota.record(provider_name, _int(usage.get("total_tokens")))
                    if exc.key_id:
                        key_id = exc.key_id
                        tried_keys.add(exc.key_id)
                    if (
                        not emitted
                        and exc.error_class in KEY_LIMIT_CLASSES
                        and exc.key_id
                    ):
                        cooldown = float(
                            exc.retry_after or self.settings.key_cooldown_seconds
                        )
                        await self.keyring.mark_exhausted(
                            provider_name, exc.key_id, cooldown, exc.error_class
                        )
                        next_id, _next_secret = await self.keyring.active_key(
                            provider_name, provider.key
                        )
                        if next_id and next_id not in tried_keys:
                            continue
                    attempts.append(
                        {
                            "provider": provider_name,
                            "model": model_id,
                            "ok": False,
                            "status": exc.status,
                            "error_class": exc.error_class,
                            "elapsed_ms": attempt_ms,
                        }
                    )
                    key_limit_failure = (
                        exc.error_class in KEY_LIMIT_CLASSES and bool(exc.key_id)
                    ) or exc.error_class == "keys_exhausted"
                    if exc.error_class and exc.error_class not in ("not_configured", "keys_exhausted"):
                        await self.health.record_failure(
                            provider_name,
                            model_id,
                            exc.error_class,
                            exc.status,
                            exc.message,
                            exc.retry_after,
                        )
                    failure_result = CompletionResult(
                        provider_name,
                        model_id,
                        False,
                        exc.status,
                        attempt_ms,
                        error=exc.message,
                        error_class=exc.error_class,
                        retry_after=exc.retry_after,
                        key_id=exc.key_id,
                    )
                    if key_limit_failure:
                        last_error = await self._key_limit_error(
                            failure_result, provider_name, provider
                        )
                    else:
                        last_error = self._error_from(failure_result)
                    if exc.error_class in PROVIDER_LEVEL_CLASSES:
                        blocked.add(provider_name)
                    if emitted:
                        elapsed_ms = int((time.perf_counter() - started) * 1000)
                        cost = compute_cost(self.settings, provider_name, usage)
                        await self._record(
                            request_id=request_id,
                            api_key_id=api_key_id,
                            requested_model=model,
                            provider=provider_name,
                            resolved_model=model_id,
                            status_code=last_error.status_code,
                            stream=True,
                            success=False,
                            usage=usage,
                            cost_usd=cost,
                            elapsed_ms=elapsed_ms,
                            error_class=exc.error_class,
                            attempts=attempts,
                            usage_reported=usage_seen,
                        )
                        raise last_error from None
                    if exc.error_class in REQUEST_CLASSES:
                        stop_all = True
                    break
            if stop_all:
                break
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        last_attempt = attempts[-1] if attempts else {}
        await self._record(
            request_id=request_id,
            api_key_id=api_key_id,
            requested_model=model,
            provider=str(last_attempt.get("provider") or ""),
            resolved_model=str(last_attempt.get("model") or ""),
            status_code=last_error.status_code,
            stream=True,
            success=False,
            usage=empty_usage(),
            cost_usd=0.0,
            elapsed_ms=elapsed_ms,
            error_class=str(last_attempt.get("error_class") or last_error.code),
            attempts=attempts,
            usage_reported=False,
        )
        raise last_error

    # -- operator views ---------------------------------------------------
    async def admin_health(self) -> Dict[str, Any]:
        await self.keyring.refresh(force=True)
        state = await self.health.load()
        providers: List[Dict[str, Any]] = []
        for name in PROVIDER_NAMES:
            provider = self.providers[name]
            bucket = (state.get("providers") or {}).get(name) or {}
            models: List[Dict[str, Any]] = []
            for spec in provider.models():
                entry = self.health.peek(state, name, spec.model)
                models.append(
                    {
                        "model": spec.model,
                        "status": entry.get("status") or "unverified",
                        "failures": _int(entry.get("failures")),
                        "error_class": entry.get("error_class") or "",
                        "circuit_open_until": _float(entry.get("circuit_open_until")),
                        "latency_ms": _int(entry.get("latency_ms")),
                        "last_attempt_at": entry.get("last_attempt_at") or "",
                        "last_success_at": entry.get("last_success_at") or "",
                    }
                )
            has_managed = self.keyring.has_keys(name)
            if not provider.configured:
                key_source = "none"
            elif getattr(provider, "keyless", False):
                key_source = "keyless"
            elif provider.key and has_managed:
                key_source = "env+panel"
            elif has_managed:
                key_source = "panel"
            else:
                key_source = "env"
            providers.append(
                {
                    "provider": name,
                    "title": provider.title,
                    "configured": provider.configured,
                    "key_source": key_source,
                    "circuit_open_until": _float(bucket.get("circuit_open_until")),
                    "last_error_class": bucket.get("last_error_class") or "",
                    "last_error_at": bucket.get("last_error_at") or "",
                    "daily_quota": await self.quota.status(name),
                    "models": models,
                }
            )
        return {"ok": True, "providers": providers, "checked_at": now_iso()}

    async def admin_usage(self) -> Dict[str, Any]:
        snapshot = await self.ledger.load()
        pricing = {
            name: {
                "input_usd_per_1m": _float(getattr(self.settings, f"{name}_input_usd_per_1m", 0.0)),
                "output_usd_per_1m": _float(getattr(self.settings, f"{name}_output_usd_per_1m", 0.0)),
            }
            for name in PROVIDER_NAMES
        }
        return {"ok": True, **snapshot, "pricing": pricing}
