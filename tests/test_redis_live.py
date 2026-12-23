"""Persistence tests against a real Redis service (persistent state across an app restart).

Skipped when PETROS_TEST_REDIS_URL is not set. The CI `redis` job runs it with
a redis:7-alpine service. Every value in Redis is inspected only to assert that
no raw API key or provider key is stored there.
"""

from __future__ import annotations

import hashlib
import os
import time
from typing import Any

import pytest
import redis

from conftest import ADMIN, ADMIN_TOKEN, API_KEY, AUTH, DEEPSEEK_KEY, NVIDIA_KEY

REDIS_URL = os.environ.get("PETROS_TEST_REDIS_URL", "").strip()
pytestmark = pytest.mark.skipif(
    not REDIS_URL, reason="PETROS_TEST_REDIS_URL is not set; real Redis tests skipped"
)


def _redis() -> Any:
    return redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=5)


def _flush(client: Any, prefix: str) -> None:
    for key in client.scan_iter(match=prefix + "*"):
        client.delete(key)


def test_usage_health_and_idempotency_survive_app_restart(stub: Any, api: Any) -> None:
    store = _redis()
    prefix = "petros_test:usage:"
    _flush(store, prefix)
    stub.queue(
        "nvidia",
        {
            "mode": "ok",
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        },
    )
    env = {
        "PETROS_REDIS_URL": REDIS_URL,
        "PETROS_REDIS_PREFIX": prefix,
        "PETROS_DEEPSEEK_API_KEY": "",
    }
    payload = {
        "model": "petros-auto",
        "messages": [{"role": "user", "content": "persist me"}],
        "max_tokens": 32,
    }
    headers = {**AUTH, "Idempotency-Key": "redis-idem-0001"}
    try:
        with api.open(**env) as first_client:
            first = first_client.post("/v1/chat/completions", json=payload, headers=headers)
            assert first.status_code == 200, first.text
            completion_id = first.json()["id"]
            assert len(stub.requests) == 1
            assert store.exists(prefix + "usage") == 1
            assert store.ttl(prefix + "usage") == -1
            assert store.exists(prefix + "health") == 1
            health_a = first_client.get("/admin/health", headers=ADMIN).json()
            assert health_a["redis"] == "ok"
            nvidia_a = next(item for item in health_a["providers"] if item["provider"] == "nvidia")
            ultra_a = next(
                item
                for item in nvidia_a["models"]
                if item["model"] == "nvidia/nemotron-3-ultra-550b-a55b"
            )
            assert ultra_a["status"] == "healthy"
        # A brand-new app instance (new process state) with the same Redis.
        with api.open(**env) as second_client:
            assert second_client.get("/admin/health", headers=ADMIN).json()["redis"] == "ok"
            usage = second_client.get("/admin/usage", headers=ADMIN).json()
            assert usage["totals"]["requests"] == 1
            assert usage["totals"]["total_tokens"] == 30
            assert usage["recent"][-1]["resolved_model"] == "nvidia/nemotron-3-ultra-550b-a55b"
            health_b = second_client.get("/admin/health", headers=ADMIN).json()
            nvidia_b = next(item for item in health_b["providers"] if item["provider"] == "nvidia")
            ultra_b = next(
                item
                for item in nvidia_b["models"]
                if item["model"] == "nvidia/nemotron-3-ultra-550b-a55b"
            )
            assert ultra_b["status"] == "healthy"
            replay = second_client.post("/v1/chat/completions", json=payload, headers=headers)
            assert replay.status_code == 200, replay.text
            assert replay.headers.get("idempotency-replayed") == "true"
            assert replay.json()["id"] == completion_id
            assert len(stub.requests) == 1  # no second upstream call after the restart
        raw_values = "".join(
            str(store.get(key)) for key in store.scan_iter(match=prefix + "*")
        )
        for secret in (API_KEY, ADMIN_TOKEN, NVIDIA_KEY, DEEPSEEK_KEY):
            assert secret not in raw_values
    finally:
        _flush(store, prefix)


def test_open_circuit_and_rate_limit_state_survive_app_restart(stub: Any, api: Any) -> None:
    store = _redis()
    prefix = "petros_test:circuit:"
    _flush(store, prefix)
    stub.queue("nvidia", {"mode": "error", "status": 503, "message": "nvidia down"})
    env = {
        "PETROS_REDIS_URL": REDIS_URL,
        "PETROS_REDIS_PREFIX": prefix,
        "PETROS_DEEPSEEK_API_KEY": "",
        "PETROS_RATE_LIMIT_PER_MINUTE": "5",
        "PETROS_MAX_ATTEMPTS": "1",
        "PETROS_FAILURE_THRESHOLD": "1",
        "PETROS_COOLDOWN_SECONDS": "600",
        "PETROS_UNAVAILABLE_COOLDOWN_SECONDS": "600",
    }
    payload = {
        "model": "petros-auto",
        "messages": [{"role": "user", "content": "circuit test"}],
        "max_tokens": 32,
    }
    key_id = hashlib.sha256(API_KEY.encode("utf-8")).hexdigest()[:12]
    try:
        with api.open(**env) as first_client:
            first = first_client.post("/v1/chat/completions", json=payload, headers=AUTH)
            assert first.status_code == 502, first.text
            assert stub.providers_requested() == ["nvidia"]
            health_a = first_client.get("/admin/health", headers=ADMIN).json()
            nvidia_a = next(item for item in health_a["providers"] if item["provider"] == "nvidia")
            ultra_a = next(
                item
                for item in nvidia_a["models"]
                if item["model"] == "nvidia/nemotron-3-ultra-550b-a55b"
            )
            assert ultra_a["status"] == "unavailable"
            assert ultra_a["circuit_open_until"] > time.time()
            rate_keys = list(store.scan_iter(match=f"{prefix}ratelimit:{key_id}:*"))
            assert rate_keys and int(store.get(rate_keys[0])) >= 1
            assert store.ttl(rate_keys[0]) > 0
        # Restart: the open circuit must still skip that model in the new instance.
        with api.open(**env) as second_client:
            health_b = second_client.get("/admin/health", headers=ADMIN).json()
            nvidia_b = next(item for item in health_b["providers"] if item["provider"] == "nvidia")
            ultra_b = next(
                item
                for item in nvidia_b["models"]
                if item["model"] == "nvidia/nemotron-3-ultra-550b-a55b"
            )
            assert ultra_b["status"] == "unavailable"
            assert ultra_b["circuit_open_until"] > time.time()
            before = len(stub.requests)
            second = second_client.post("/v1/chat/completions", json=payload, headers=AUTH)
            assert second.status_code == 200, second.text
            assert len(stub.requests) == before + 1
            sent_model = stub.requests[-1]["body"]["model"]
            assert sent_model == "nvidia/poolside/laguna-xs-2.1"
            assert sent_model != "nvidia/nemotron-3-ultra-550b-a55b"
    finally:
        _flush(store, prefix)
