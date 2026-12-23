"""Runtime configuration: every setting comes from PETROS_* environment variables."""

from __future__ import annotations

import os
from functools import lru_cache
from typing import List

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

    # -- consumer authentication (standard Bearer API keys) --------------
    # Comma separated API keys. Empty = fail closed (401) in production;
    # only environment=development AND allow_anonymous=true opens without one.
    api_keys: str = ""
    allow_anonymous: bool = False
    # Gates the operator-only /admin/* endpoints. Empty = fail closed (401).
    admin_token: str = ""

    # -- persistent state (usage, health/circuits, rate limits, idempotency)
    # Optional: empty uses in-process memory (no persistence across restart).
    redis_url: str = ""
    redis_prefix: str = "petros_pools:"

    # -- providers (keys live here / in the server environment only) -----
    nvidia_api_key: str = ""
    nvidia_base: str = "https://integrate.api.nvidia.com"
    nvidia_timeout: float = 60.0
    nvidia_send_stream_options: bool = False
    deepseek_api_key: str = ""
    deepseek_base: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-flash"
    deepseek_timeout: float = 120.0
    deepseek_send_stream_options: bool = True

    # -- routing ---------------------------------------------------------
    provider_order: str = "deepseek,nvidia"
    default_model: str = "petros-auto"
    default_max_tokens: int = 1024
    max_tokens_cap: int = 8192
    max_messages: int = 100
    max_input_chars: int = 200_000
    max_request_bytes: int = 1_048_576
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

    @property
    def api_key_list(self) -> List[str]:
        return [item.strip() for item in (self.api_keys or "").split(",") if item.strip()]

    @property
    def provider_order_list(self) -> List[str]:
        known = ["deepseek", "nvidia"]
        order = [
            item.strip().lower()
            for item in (self.provider_order or "").split(",")
            if item.strip().lower() in known
        ]
        return order or known


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
