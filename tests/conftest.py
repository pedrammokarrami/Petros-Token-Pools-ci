from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.config import get_settings  # noqa: E402
from stub_upstream import StubUpstream  # noqa: E402

API_KEY = "sk-petros-test-key-0001"
ADMIN_TOKEN = "admin-test-token-0001"
NVIDIA_KEY = "nvapi-test-fixture-0001"
DEEPSEEK_KEY = "sk-deepseek-fixture-0001"
AUTH = {"Authorization": f"Bearer {API_KEY}"}
ADMIN = {"X-Admin-Token": ADMIN_TOKEN}


@pytest.fixture()
def stub() -> Iterator[StubUpstream]:
    upstream = StubUpstream()
    try:
        yield upstream
    finally:
        upstream.close()


class ApiFactory:
    def __init__(self, monkeypatch: Any, stub: StubUpstream) -> None:
        self.monkeypatch = monkeypatch
        self.stub = stub

    def defaults(self) -> Dict[str, str]:
        return {
            "PETROS_ENVIRONMENT": "production",
            "PETROS_API_KEYS": API_KEY,
            "PETROS_ALLOW_ANONYMOUS": "false",
            "PETROS_CORS_ORIGINS": "*",
            "PETROS_ADMIN_TOKEN": ADMIN_TOKEN,
            "PETROS_NVIDIA_API_KEY": NVIDIA_KEY,
            "PETROS_DEEPSEEK_API_KEY": DEEPSEEK_KEY,
            "PETROS_NVIDIA_BASE": self.stub.nvidia_base,
            "PETROS_DEEPSEEK_BASE": self.stub.deepseek_base,
            "PETROS_DEEPSEEK_MODEL": "deepseek-flash",
            "PETROS_GEMINI_API_KEY": "",
            "PETROS_GEMINI_BASE": self.stub.gemini_base,
            "PETROS_GEMINI_MODELS": "gemini-2.5-flash,gemini-3-flash-preview,gemini-flash-latest",
            "PETROS_OPENROUTER_API_KEY": "",
            "PETROS_OPENROUTER_BASE": self.stub.openrouter_base,
            "PETROS_OPENROUTER_MODEL": "openrouter/free",
            "PETROS_FREE_GATEWAY_BASE": "",
            "PETROS_FREE_GATEWAY_API_KEY": "",
            "PETROS_FREECODE_ENABLED": "false",
            "PETROS_FREECODE_BASE": self.stub.freecode_base,
            "PETROS_FREECODE_API_KEY": "",
            "PETROS_FREECODE_MODELS": "free,muse-ember",
            "PETROS_FREECODE_TIMEOUT": "5",
            "PETROS_KILO_ENABLED": "false",
            "PETROS_KILO_BASE": self.stub.kilo_base,
            "PETROS_KILO_API_KEY": "",
            "PETROS_KILO_MODELS": "upstage/solar-mini-4-5-free,kilo-auto/free",
            "PETROS_KILO_TIMEOUT": "5",
            "PETROS_POLLINATIONS_ENABLED": "false",
            "PETROS_POLLINATIONS_BASE": self.stub.pollinations_base,
            "PETROS_POLLINATIONS_MODEL": "openai-fast",
            "PETROS_POLLINATIONS_TOKEN": "",
            "PETROS_POLLINATIONS_GATEWAY_BASE": self.stub.pollinations_gateway_base,
            "PETROS_POLLINATIONS_GATEWAY_MODEL": "openai/gpt-6.3-astra",
            "PETROS_DUCKDUCKGO_ENABLED": "false",
            "PETROS_DUCKDUCKGO_BASE": self.stub.duckduckgo_base,
            "PETROS_DUCKDUCKGO_MODEL": "gpt-4o-mini",
            "PETROS_AIFREE_ENABLED": "false",
            "PETROS_AIFREE_BASE": self.stub.aifree_base,
            "PETROS_AIFREE_MODEL": "gpt-6-3-astra",
            "PETROS_AIHORDE_ENABLED": "false",
            "PETROS_AIHORDE_BASE": self.stub.aihorde_base,
            "PETROS_AIHORDE_API_KEY": "0000000000",
            "PETROS_AIHORDE_MODEL": "aihorde-auto",
            "PETROS_AIHORDE_POLL_INTERVAL": "0.01",
            "PETROS_ROUTER_ENABLED": "false",
            "PETROS_ROUTER_BASE": self.stub.router_base,
            "PETROS_ROUTER_MODEL": "deepseek/deepseek-v4:free",
            "PETROS_ROUTER_API_KEY": "",
            "PETROS_ROUTER_TIMEOUT": "5",
            "PETROS_ROUTER_MAX_TOKENS": "256",
            "PETROS_ROUTER_FALLBACK_MODELS": "",
            "PETROS_ROUTER_CHAIN": "",
            "PETROS_PROVIDER_DAILY_REQUESTS": "",
            "PETROS_PROVIDER_DAILY_TOKENS": "",
            "PETROS_SECRET_KEY": "",
            "PETROS_KEY_COOLDOWN_SECONDS": "3600",
            "PETROS_REDIS_URL": "",
            "PETROS_REDIS_PREFIX": "petros_pytest:",
            "PETROS_RATE_LIMIT_PER_MINUTE": "0",
            "PETROS_PROVIDER_ORDER": "deepseek,nvidia",
            "PETROS_DEFAULT_MODEL": "petros-auto",
            "PETROS_NVIDIA_TIMEOUT": "5",
            "PETROS_DEEPSEEK_TIMEOUT": "5",
            "PETROS_GEMINI_TIMEOUT": "5",
            "PETROS_OPENROUTER_TIMEOUT": "5",
            "PETROS_POLLINATIONS_TIMEOUT": "5",
            "PETROS_POLLINATIONS_GATEWAY_TIMEOUT": "5",
            "PETROS_DUCKDUCKGO_TIMEOUT": "5",
            "PETROS_AIFREE_TIMEOUT": "5",
            "PETROS_AIHORDE_TIMEOUT": "5",
            "PETROS_FREE_GATEWAY_TIMEOUT": "5",
            "PETROS_REQUEST_TIMEOUT": "5",
            "PETROS_MAX_ATTEMPTS": "3",
            "PETROS_FAILURE_THRESHOLD": "2",
            "PETROS_COOLDOWN_SECONDS": "600",
            "PETROS_UNAVAILABLE_COOLDOWN_SECONDS": "600",
            "PETROS_RATE_LIMIT_COOLDOWN_SECONDS": "60",
            "PETROS_MAX_TOKENS_CAP": "8192",
            "PETROS_DEFAULT_MAX_TOKENS": "1024",
            "PETROS_MAX_MESSAGES": "100",
            "PETROS_MAX_INPUT_CHARS": "200000",
            "PETROS_MAX_REQUEST_BYTES": "12582912",
            "PETROS_IDEMPOTENCY_TTL_S": "3600",
            "PETROS_NVIDIA_INPUT_USD_PER_1M": "0",
            "PETROS_NVIDIA_OUTPUT_USD_PER_1M": "0",
            "PETROS_DEEPSEEK_INPUT_USD_PER_1M": "0",
            "PETROS_DEEPSEEK_OUTPUT_USD_PER_1M": "0",
            "PETROS_NVIDIA_SEND_STREAM_OPTIONS": "false",
            "PETROS_DEEPSEEK_SEND_STREAM_OPTIONS": "true",
            "PETROS_LOG_LEVEL": "INFO",
            "PETROS_DOCS_ENABLED": "true",
            "PETROS_GUARD_ENABLED": "false",
            "PETROS_HIDE_INTERNAL_DETAILS": "false",
        }

    @contextmanager
    def open(self, **env: Any) -> Iterator[TestClient]:
        values = self.defaults()
        values.update({key: str(value) for key, value in env.items()})
        for name, value in values.items():
            self.monkeypatch.setenv(name, value)
        for fallback in (
            "NVIDIA_API_KEY",
            "DEEPSEEK_API_KEY",
            "GEMINI_API_KEY",
            "OPENROUTER_API_KEY",
            "FREE_LLM_BASE_URL",
            "FREE_LLM_API_KEY",
            "FREECODE_API_KEY",
            "FREECODE_TOKEN",
            "KILO_API_KEY",
            "POLLINATIONS_TOKEN",
            "AIGAMERIA_POLLINATIONS_TOKEN",
        ):
            self.monkeypatch.delenv(fallback, raising=False)
        get_settings.cache_clear()
        import app.main as main_module

        application = main_module.create_app()
        try:
            with TestClient(application) as client:
                yield client
        finally:
            get_settings.cache_clear()


@pytest.fixture()
def api(monkeypatch: Any, stub: StubUpstream) -> ApiFactory:
    return ApiFactory(monkeypatch, stub)
