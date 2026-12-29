"""Runtime configuration: every setting comes from PETROS_* environment variables."""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Dict, List

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PETROS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    service_name: str = "petros-token-pools"
    version: str = "1.0.0"
    environment: str = "production"
    host: str = "0.0.0.0"
    port: int = Field(default_factory=lambda: int(os.environ.get("PORT", "8080") or 8080))
    log_level: str = "INFO"
    docs_enabled: bool = True
    # -- AI security guard: protected identity, prompt-injection resistance
    # and secrecy of internal details. On by default in production. ---------
    guard_enabled: bool = True
    hide_internal_details: bool = True

    # -- consumer authentication (standard Bearer API keys) --------------
    # The gateway is open by default: with allow_anonymous=true (the default)
    # any request is served without a key, and a key from PETROS_API_KEYS or
    # the operator panel is optional but still honoured and recorded. Set
    # PETROS_ALLOW_ANONYMOUS=false for strict mode: a valid key is required
    # and no keys at all answers 401 api_key_not_configured in production.
    api_keys: str = ""
    allow_anonymous: bool = True
    # Browser CORS for the public /v1 API: "*" allows every origin (auth is the
    # Bearer key, no cookies), or a comma separated origin list.
    cors_origins: str = "*"
    # Gates the operator-only /admin/* endpoints. Empty = fail closed (401).
    admin_token: str = ""

    # -- persistent state (usage, health/circuits, rate limits, idempotency)
    # Optional: empty uses in-process memory (no persistence across restart).
    redis_url: str = ""
    redis_prefix: str = "petros_pools:"

    # -- keyed providers (keys live here / in the server environment only) -
    nvidia_api_key: str = ""
    nvidia_base: str = "https://integrate.api.nvidia.com"
    nvidia_timeout: float = 60.0
    nvidia_send_stream_options: bool = False
    deepseek_api_key: str = ""
    deepseek_base: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-flash"
    deepseek_timeout: float = 120.0
    deepseek_send_stream_options: bool = True
    gemini_api_key: str = ""
    gemini_base: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    gemini_models: str = "gemini-3.5-flash-lite"
    gemini_timeout: float = 90.0
    openrouter_api_key: str = ""
    openrouter_base: str = "https://openrouter.ai/api/v1"
    openrouter_model: str = "openrouter/free"
    openrouter_timeout: float = 90.0
    # Optional free OpenAI-compatible gateway (for example the node's own
    # router on http://127.0.0.1:18900/v1). Empty base disables it.
    free_gateway_base: str = ""
    free_gateway_api_key: str = ""
    free_gateway_models: str = (
        "deepseek-v4.1-flash-free,kimi-k3,particle-ai/particle-1:free,"
        "nvidia/nemotron-3.5-super-vl:free,openrouter/free,kilo-auto/free,"
        "liquid/lfm-3-1.7b:free,nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free,"
        "recursive/flint-v1.0:free,nvidia/nemotron-3-ultra-550b-a55b:free,"
        "nvidia/nemotron-3.5-lightning:free,baidu/ernie-5.5-flash-preview:free"
    )
    free_gateway_timeout: float = 90.0

    # -- keyless free sites (no provider key; enabled by default) ---------
    # Kilo Gateway free models: OpenAI-compatible, public free models answer
    # without an Authorization header, with tools and large context windows.
    kilo_enabled: bool = True
    kilo_base: str = "https://ai-gateway.kilo.ai/api/v1"
    kilo_api_key: str = ""  # optional; free models work without a key
    kilo_models: str = (
        "upstage/solar-mini-4-5-free,recursive/flint-v1.1:free,kilo-auto/free"
    )
    kilo_timeout: float = 120.0
    # freecode.sh OpenAI-compatible API. Its endpoint returned 401 without an
    # account key in the last live probe; keep it first for coding, but rely on
    # the remaining keyless providers when it refuses the request.
    freecode_enabled: bool = True
    freecode_base: str = "https://freecode.sh/api/v1"
    freecode_api_key: str = ""
    freecode_models: str = "free,muse-ember,gpt-astra,ergo,gemini-neon"
    freecode_timeout: float = 90.0
    pollinations_enabled: bool = True
    pollinations_base: str = "https://text.pollinations.ai"
    pollinations_model: str = "openai-fast"
    pollinations_token: str = ""  # optional free token, not required
    pollinations_referrer: str = "petros-token-pools"
    pollinations_timeout: float = 90.0
    # Pollinations' anonymous window is one reply per 45 seconds; its provider
    # waits that window in place for tool-bearing requests (Claude Code)
    # instead of failing them on the first 402 FREE_LIMIT.
    # The Pollinations gateway serves its whole catalog and needs the token.
    pollinations_gateway_base: str = "https://gen.pollinations.ai/v1"
    pollinations_gateway_model: str = "openai/gpt-6.3-astra"
    pollinations_gateway_timeout: float = 90.0
    duckduckgo_enabled: bool = True
    duckduckgo_base: str = "https://duckduckgo.com"
    duckduckgo_model: str = "gpt-4o-mini"
    duckduckgo_timeout: float = 60.0
    # Off by default (its email gate and human check can hold a request).
    aifree_enabled: bool = False
    aifree_base: str = "https://aifreeforever.com"
    aifree_model: str = "gpt-6-3-astra"
    aifree_timeout: float = 90.0
    # AI Horde text generation: keyless anonymous router (documented anonymous
    # key "0000000000"), async submit then poll.
    aihorde_enabled: bool = True
    aihorde_base: str = "https://aihorde.net/api/v2"
    aihorde_api_key: str = "0000000000"
    aihorde_model: str = "aihorde-auto"
    aihorde_timeout: float = 120.0
    aihorde_poll_interval: float = 2.0
    aihorde_max_context: int = 4096

    # -- per-provider daily free-tier quotas (UTC day, 0 = unlimited) -----
    # Comma separated name=count pairs, for example:
    #   PETROS_PROVIDER_DAILY_REQUESTS=pollinations=50,duckduckgo=200,gemini=100
    #   PETROS_PROVIDER_DAILY_TOKENS=pollinations=100000
    # Counters are kept per provider per UTC day in the state store; an
    # exhausted provider is skipped and the next one in the order answers.
    provider_daily_requests: str = ""
    provider_daily_tokens: str = ""

    # -- provider key ring (panel-managed keys + automatic rotation) ------
    # Keys added from /ai-admin are encrypted at rest with a Fernet key derived
    # from PETROS_SECRET_KEY (or PETROS_ADMIN_TOKEN when this is empty).
    secret_key: str = ""
    # How long a key that hit a limit rests when upstream sent no Retry-After.
    key_cooldown_seconds: float = 3600.0

    # -- task router (first routing model used on petros-auto) -------------
    # If a router model fails for any reason (network, timeout, HTTP error,
    # rate limit, auth, balance, invalid choice) the next router model in the
    # chain is asked before the request falls back to the provider order.
    router_enabled: bool = True
    router_base: str = "https://www.grexlabs.in/api/v1"
    router_model: str = "deepseek/deepseek-v4:free"
    router_api_key: str = ""  # optional; :free models are keyless
    router_timeout: float = 15.0
    router_max_tokens: int = 256
    # Alternate router model ids on the same PETROS_ROUTER_BASE, tried in
    # order after PETROS_ROUTER_MODEL when it fails (comma separated).
    router_fallback_models: str = ""
    # Extra router sources: ";" separated entries of
    # "name=base|model" or "name=base|model|KEY_ENV_VAR" (the env var holds
    # the key, so no secret sits inside the list).
    router_chain: str = ""

    # -- routing ---------------------------------------------------------
    # Auto routing stays on unauthenticated providers by default. Tokened or
    # account-backed providers require an explicit provider-order opt-in.
    # Auto routing prefers the keyless Kilo Gateway free models (no key, tools,
    # large context) and keeps the other unauthenticated sites as fallback.
    provider_order: str = "kilo,pollinations,aihorde,freecode"
    default_model: str = "petros-auto"
    default_max_tokens: int = 1024
    max_tokens_cap: int = 8192
    max_messages: int = 100
    max_input_chars: int = 200_000
    # 12 MiB: media parts (image/audio/video frames) travel base64 in the body.
    max_request_bytes: int = 12_582_912
    request_timeout: float = 90.0
    max_attempts: int = 3
    failure_threshold: int = 2
    cooldown_seconds: float = 600.0
    unavailable_cooldown_seconds: float = 3600.0
    rate_limit_cooldown_seconds: float = 60.0
    rate_limit_per_minute: int = 120
    idempotency_ttl_s: int = 3600

    # -- pricing for the recorded cost of a request (USD per 1M tokens) --
    # Defaults are 0.0: these provider accounts are used on free tiers and no
    # cost is invented. Set the provider's real rate to record real cost.
    nvidia_input_usd_per_1m: float = 0.0
    nvidia_output_usd_per_1m: float = 0.0
    deepseek_input_usd_per_1m: float = 0.0
    deepseek_output_usd_per_1m: float = 0.0
    gemini_input_usd_per_1m: float = 0.0
    gemini_output_usd_per_1m: float = 0.0
    openrouter_input_usd_per_1m: float = 0.0
    openrouter_output_usd_per_1m: float = 0.0
    pollinations_input_usd_per_1m: float = 0.0
    pollinations_output_usd_per_1m: float = 0.0
    pollinations_gateway_input_usd_per_1m: float = 0.0
    pollinations_gateway_output_usd_per_1m: float = 0.0
    duckduckgo_input_usd_per_1m: float = 0.0
    duckduckgo_output_usd_per_1m: float = 0.0
    aifreeforever_input_usd_per_1m: float = 0.0
    aifreeforever_output_usd_per_1m: float = 0.0
    aihorde_input_usd_per_1m: float = 0.0
    aihorde_output_usd_per_1m: float = 0.0
    freegateway_input_usd_per_1m: float = 0.0
    freegateway_output_usd_per_1m: float = 0.0
    freecode_input_usd_per_1m: float = 0.0
    freecode_output_usd_per_1m: float = 0.0

    @property
    def api_key_list(self) -> List[str]:
        return [item.strip() for item in (self.api_keys or "").split(",") if item.strip()]

    @property
    def provider_order_list(self) -> List[str]:
        from .providers import PROVIDER_NAMES

        known = list(PROVIDER_NAMES)
        order = [
            item.strip().lower()
            for item in (self.provider_order or "").split(",")
            if item.strip().lower() in known
        ]
        return order or known

    def _quota_map(self, raw: str) -> Dict[str, int]:
        limits: Dict[str, int] = {}
        for item in (raw or "").split(","):
            name, sep, value = item.partition("=")
            if not sep:
                continue
            key = name.strip().lower()
            try:
                count = int(str(value).strip())
            except (TypeError, ValueError):
                continue
            if key and count > 0:
                limits[key] = count
        return limits

    @property
    def daily_request_limits(self) -> Dict[str, int]:
        return self._quota_map(self.provider_daily_requests)

    @property
    def daily_token_limits(self) -> Dict[str, int]:
        return self._quota_map(self.provider_daily_tokens)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
