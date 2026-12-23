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
            "PETROS_ADMIN_TOKEN": ADMIN_TOKEN,
            "PETROS_NVIDIA_API_KEY": NVIDIA_KEY,
            "PETROS_DEEPSEEK_API_KEY": DEEPSEEK_KEY,
            "PETROS_NVIDIA_BASE": self.stub.nvidia_base,
            "PETROS_DEEPSEEK_BASE": self.stub.deepseek_base,
            "PETROS_DEEPSEEK_MODEL": "deepseek-flash",
            "PETROS_REDIS_URL": "",
            "PETROS_REDIS_PREFIX": "petros_pytest:",
            "PETROS_RATE_LIMIT_PER_MINUTE": "0",
            "PETROS_PROVIDER_ORDER": "deepseek,nvidia",
            "PETROS_DEFAULT_MODEL": "petros-auto",
            "PETROS_NVIDIA_TIMEOUT": "5",
            "PETROS_DEEPSEEK_TIMEOUT": "5",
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
            "PETROS_MAX_REQUEST_BYTES": "1048576",
            "PETROS_IDEMPOTENCY_TTL_S": "3600",
            "PETROS_NVIDIA_INPUT_USD_PER_1M": "0",
            "PETROS_NVIDIA_OUTPUT_USD_PER_1M": "0",
            "PETROS_DEEPSEEK_INPUT_USD_PER_1M": "0",
            "PETROS_DEEPSEEK_OUTPUT_USD_PER_1M": "0",
            "PETROS_NVIDIA_SEND_STREAM_OPTIONS": "false",
            "PETROS_DEEPSEEK_SEND_STREAM_OPTIONS": "true",
            "PETROS_LOG_LEVEL": "INFO",
            "PETROS_DOCS_ENABLED": "true",
        }

    @contextmanager
    def open(self, **env: Any) -> Iterator[TestClient]:
        values = self.defaults()
        values.update({key: str(value) for key, value in env.items()})
        for name, value in values.items():
            self.monkeypatch.setenv(name, value)
        self.monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
        self.monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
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
