"""Core OpenAI-compatible API tests over real HTTP through the app.

The upstream provider is the local stub in tests/stub_upstream.py (real HTTP
sockets on 127.0.0.1, no external network). These tests prove the product's
request handling, routing, failover, streaming, usage, cost, circuits and
OpenAI-compatible response/error shapes. Live provider calls are in
tests/test_live_providers.py and are reported separately.
"""

from __future__ import annotations

import json
import time
from typing import Any

from conftest import ADMIN, API_KEY, AUTH, DEEPSEEK_KEY, NVIDIA_KEY

PROMO_USAGE = {
    "prompt_tokens": 10,
    "completion_tokens": 4,
    "total_tokens": 14,
    "prompt_tokens_details": {"cached_tokens": 3},
    "completion_tokens_details": {"reasoning_tokens": 2},
}


def _chat(client: Any, **overrides: Any) -> Any:
    payload: dict[str, Any] = {
        "model": "petros-auto",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 32,
    }
    payload.update(overrides)
    return client.post("/v1/chat/completions", json=payload, headers=AUTH)


def _sse_events(text: str) -> tuple[list[dict[str, Any]], bool]:
    events: list[dict[str, Any]] = []
    done = False
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        payload = line[len("data: ") :].strip()
        if payload == "[DONE]":
            done = True
            continue
        events.append(json.loads(payload))
    return events, done


def test_models_endpoint_lists_auto_and_configured_models(stub: Any, api: Any) -> None:
    with api.open() as client:
        response = client.get("/v1/models", headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["object"] == "list"
        ids = [item["id"] for item in body["data"]]
        assert ids[0] == "petros-auto"
        assert "deepseek-flash" in ids
        assert "nvidia/nemotron-3-ultra-550b-a55b" in ids
        assert len(ids) == 9  # auto + DeepSeek model + the 7 verified NVIDIA models
        for item in body["data"]:
            assert item["object"] == "model"
            assert item["owned_by"] == "petros-token-pools"
        assert "nvapi-" not in response.text
        assert "sk-deepseek" not in response.text


def test_non_stream_chat_returns_openai_shape_and_exact_usage(stub: Any, api: Any) -> None:
    stub.queue("deepseek", {"mode": "ok", "content": "Hello from DeepSeek", "usage": PROMO_USAGE})
    with api.open() as client:
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "petros-auto",
                "temperature": 0.2,
                "max_tokens": 64,
                "messages": [
                    {"role": "system", "content": "You are helpful"},
                    {"role": "user", "content": "hello petros"},
                    {"role": "assistant", "content": "previous answer"},
                    {"role": "user", "content": "again"},
                ],
            },
            headers=AUTH,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["id"].startswith("chatcmpl-")
        assert body["object"] == "chat.completion"
        assert isinstance(body["created"], int)
        assert body["model"] == "deepseek-flash"
        assert body["choices"][0]["message"] == {"role": "assistant", "content": "Hello from DeepSeek"}
        assert body["choices"][0]["finish_reason"] == "stop"
        assert body["usage"]["prompt_tokens"] == 10
        assert body["usage"]["completion_tokens"] == 4
        assert body["usage"]["total_tokens"] == 14
        assert body["usage"]["prompt_tokens_details"] == {"cached_tokens": 3}
        assert body["usage"]["completion_tokens_details"] == {"reasoning_tokens": 2}
        assert body["petros"]["provider"] == "deepseek"
        assert body["petros"]["requested_model"] == "petros-auto"
        assert body["petros"]["failover_from"] == []
        assert body["petros"]["attempts"] == 1
        assert body["petros"]["cost_usd"] == 0.0
        assert response.headers.get("x-request-id", "").startswith("req_")
        # The upstream got the normalized messages and the key only in its header.
        sent = stub.requests[-1]
        assert sent["provider"] == "deepseek"
        assert sent["authorization"] == f"Bearer {DEEPSEEK_KEY}"
        assert sent["body"]["model"] == "deepseek-flash"
        assert sent["body"]["temperature"] == 0.2
        assert sent["body"]["max_tokens"] == 64
        assert [m["role"] for m in sent["body"]["messages"]] == [
            "system",
            "user",
            "assistant",
            "user",
        ]
        # Operator usage ledger recorded the exact tokens and zero cost.
        admin = client.get("/admin/usage", headers=ADMIN)
        assert admin.status_code == 200
        usage = admin.json()
        assert usage["totals"]["requests"] == 1
        assert usage["totals"]["errors"] == 0
        assert usage["totals"]["prompt_tokens"] == 10
        assert usage["totals"]["completion_tokens"] == 4
        assert usage["totals"]["total_tokens"] == 14
        assert usage["providers"]["deepseek"]["requests"] == 1
        assert usage["models"]["deepseek-flash"]["total_tokens"] == 14
        assert usage["recent"][-1]["provider"] == "deepseek"
        assert usage["recent"][-1]["success"] is True
        assert usage["recent"][-1]["cost_usd"] == 0.0
        assert usage["recent"][-1]["api_key_id"] != API_KEY
        assert DEEPSEEK_KEY not in admin.text
        assert NVIDIA_KEY not in admin.text


def test_auto_routes_to_nvidia_when_deepseek_is_not_configured(stub: Any, api: Any) -> None:
    with api.open(PETROS_DEEPSEEK_API_KEY="") as client:
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "nvidia"
        # visible-text models come first in the NVIDIA route order
        assert body["model"] == "nvidia/nemotron-3-ultra-550b-a55b"
        sent = stub.requests[-1]
        assert sent["provider"] == "nvidia"
        assert sent["authorization"] == f"Bearer {NVIDIA_KEY}"
        assert sent["body"]["model"] == "nvidia/nemotron-3-ultra-550b-a55b"
        assert sent["path"] == "/nvidia/v1/chat/completions"


def test_explicit_model_selection_uses_that_model_only(stub: Any, api: Any) -> None:
    with api.open(PETROS_DEEPSEEK_API_KEY="") as client:
        response = _chat(client, model="nvidia/nemotron-3-nano-omni-30b-a3b-reasoning")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["model"] == "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"
        assert [item["provider"] for item in stub.requests] == ["nvidia"]
        assert stub.requests[-1]["body"]["model"] == "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"


def test_reasoning_only_answer_is_returned_truthfully(stub: Any, api: Any) -> None:
    stub.queue(
        "deepseek",
        {
            "mode": "ok",
            "content": "",
            "reasoning_content": "silent reasoning",
            "finish_reason": "length",
        },
    )
    with api.open() as client:
        response = _chat(client, model="deepseek-flash")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["choices"][0]["message"]["content"] == ""
        assert body["choices"][0]["message"]["reasoning_content"] == "silent reasoning"
        assert body["choices"][0]["finish_reason"] == "length"


def test_streaming_returns_sse_chunks_finish_usage_and_done(stub: Any, api: Any) -> None:
    stub.queue(
        "deepseek",
        {
            "mode": "stream",
            "pieces": ["Hel", "lo"],
            "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
        },
    )
    with api.open() as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "petros-auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            headers=AUTH,
        )
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        events, done = _sse_events(response.text)
        assert done is True
        assert events[0]["choices"][0]["delta"]["role"] == "assistant"
        assert events[0]["petros"]["provider"] == "deepseek"
        contents = "".join(
            event["choices"][0]["delta"].get("content", "")
            for event in events
            if event.get("choices") and isinstance(event["choices"][0].get("delta"), dict)
        )
        assert contents == "Hello"
        finish_events = [
            event for event in events if event.get("choices") and event["choices"][0].get("finish_reason")
        ]
        assert finish_events[-1]["choices"][0]["finish_reason"] == "stop"
        usage_events = [event for event in events if event.get("usage")]
        assert usage_events and usage_events[-1]["usage"]["total_tokens"] == 10
        sent = stub.requests[-1]
        assert sent["body"]["stream"] is True
        assert sent["body"]["stream_options"] == {"include_usage": True}
        admin = client.get("/admin/usage", headers=ADMIN).json()
        assert admin["recent"][-1]["stream"] is True
        assert admin["recent"][-1]["provider"] == "deepseek"
        assert admin["recent"][-1]["usage"]["total_tokens"] == 10
        assert admin["recent"][-1]["usage_reported"] is True


def test_streaming_failover_before_first_byte(stub: Any, api: Any) -> None:
    stub.queue("deepseek", {"mode": "error", "status": 500, "message": "upstream failed"})
    with api.open() as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "petros-auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            headers=AUTH,
        )
        assert response.status_code == 200, response.text
        events, done = _sse_events(response.text)
        assert done is True
        first = events[0]
        assert first["petros"]["provider"] == "nvidia"
        assert first["petros"]["failover_from"] == ["deepseek:deepseek-flash"]
        assert first["petros"]["attempts"] == 2
        contents = "".join(
            event["choices"][0]["delta"].get("content", "")
            for event in events
            if event.get("choices") and isinstance(event["choices"][0].get("delta"), dict)
        )
        assert contents == "Hello"
        assert stub.providers_requested() == ["deepseek", "nvidia"]
        admin = client.get("/admin/usage", headers=ADMIN).json()
        recent = admin["recent"][-1]
        assert recent["provider"] == "nvidia"
        assert recent["success"] is True
        assert len(recent["attempts"]) == 2
        assert recent["attempts"][0]["provider"] == "deepseek"
        assert recent["attempts"][0]["error_class"] == "server_error"
        # NVIDIA did not report streaming usage in this stub, so none is invented.
        assert recent["usage_reported"] is False
        assert recent["usage"]["total_tokens"] == 0


def test_non_stream_failover_records_attempts_and_health(stub: Any, api: Any) -> None:
    stub.queue("deepseek", {"mode": "error", "status": 500, "message": "boom"})
    with api.open() as client:
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "nvidia"
        assert body["petros"]["failover_from"] == ["deepseek:deepseek-flash"]
        assert body["petros"]["attempts"] == 2
        assert stub.providers_requested() == ["deepseek", "nvidia"]
        health = client.get("/admin/health", headers=ADMIN).json()
        providers = {item["provider"]: item for item in health["providers"]}
        deepseek_models = {item["model"]: item for item in providers["deepseek"]["models"]}
        assert deepseek_models["deepseek-flash"]["error_class"] == "server_error"
        assert deepseek_models["deepseek-flash"]["failures"] == 1
        assert deepseek_models["deepseek-flash"]["circuit_open_until"] > time.time()


def test_all_providers_failing_returns_sanitized_openai_error(stub: Any, api: Any) -> None:
    stub.queue(
        "deepseek",
        {
            "mode": "error",
            "status": 500,
            "message": "internal failure nvapi-leak-key-123456 at 10.1.2.3",
        },
    )
    stub.queue("nvidia", {"mode": "error", "status": 503, "message": "nvidia is down"})
    with api.open(PETROS_MAX_ATTEMPTS="2") as client:
        response = _chat(client)
        assert response.status_code == 502, response.text
        body = response.json()
        assert body["error"]["type"] == "api_error"
        assert body["error"]["code"] == "upstream_error"
        assert body["error"]["message"] == "The model request failed."
        low = response.text.lower()
        assert "nvapi-leak-key" not in low
        assert "10.1.2.3" not in low
        assert "deepseek" not in low
        assert "nvidia" not in low
        assert stub.providers_requested() == ["deepseek", "nvidia"]
        admin = client.get("/admin/usage", headers=ADMIN).json()
        assert admin["totals"]["requests"] == 1
        assert admin["totals"]["errors"] == 1
        assert admin["recent"][-1]["success"] is False


def test_explicit_model_auth_failure_is_sanitized_opens_circuit_and_fails_over(
    stub: Any, api: Any
) -> None:
    stub.queue(
        "deepseek",
        {
            "mode": "error",
            "status": 401,
            "body": {"error": {"message": "Authentication Fails, Your api key: ****0001 is invalid"}},
        },
    )
    with api.open() as client:
        response = _chat(client, model="deepseek-flash")
        assert response.status_code == 200, response.text
        assert "****0001" not in response.text
        assert DEEPSEEK_KEY not in response.text
        body = response.json()
        assert body["petros"]["requested_model"] == "deepseek-flash"
        assert body["petros"]["provider"] == "nvidia"
        assert body["petros"]["failover_from"] == ["deepseek:deepseek-flash"]
        assert stub.providers_requested() == ["deepseek", "nvidia"]
        health = client.get("/admin/health", headers=ADMIN).json()
        providers = {item["provider"]: item for item in health["providers"]}
        assert providers["deepseek"]["circuit_open_until"] > time.time()
        assert providers["deepseek"]["last_error_class"] == "auth"
        models = {item["model"]: item for item in providers["deepseek"]["models"]}
        assert models["deepseek-flash"]["status"] == "unavailable"


def test_explicit_model_switches_model_when_the_named_one_fails(stub: Any, api: Any) -> None:
    stub.queue("deepseek", {"mode": "error", "status": 402, "message": "balance too low"})
    with api.open(PETROS_PROVIDER_ORDER="deepseek,nvidia") as client:
        response = _chat(client, model="deepseek-flash")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["requested_model"] == "deepseek-flash"
        assert body["petros"]["provider"] == "nvidia"
        assert body["petros"]["failover_from"] == ["deepseek:deepseek-flash"]
        assert [item["provider"] for item in stub.requests] == ["deepseek", "nvidia"]


def test_explicit_model_all_models_failing_is_a_sanitized_502(stub: Any, api: Any) -> None:
    stub.queue(
        "deepseek",
        {
            "mode": "error",
            "status": 401,
            "body": {"error": {"message": "Authentication Fails, Your api key: ****0001 is invalid"}},
        },
    )
    stub.queue("nvidia", {"mode": "error", "status": 503, "message": "nvidia is down"})
    with api.open(PETROS_MAX_ATTEMPTS="2") as client:
        response = _chat(client, model="deepseek-flash")
        assert response.status_code == 502, response.text
        assert "****0001" not in response.text
        assert DEEPSEEK_KEY not in response.text
        assert response.json()["error"]["code"] == "upstream_error"
        assert stub.providers_requested() == ["deepseek", "nvidia"]


def test_upstream_invalid_request_maps_to_400_without_failover(stub: Any, api: Any) -> None:
    stub.queue(
        "deepseek",
        {"mode": "error", "status": 400, "message": "the prompt violates a model rule"},
    )
    with api.open() as client:
        response = _chat(client)
        assert response.status_code == 400, response.text
        body = response.json()
        assert body["error"]["type"] == "invalid_request_error"
        assert body["error"]["code"] == "invalid_request"
        assert "violates" not in response.text
        assert stub.providers_requested() == ["deepseek"]


def test_unknown_model_is_404_model_not_found(stub: Any, api: Any) -> None:
    with api.open() as client:
        response = _chat(client, model="no-such-model")
        assert response.status_code == 404
        error = response.json()["error"]
        assert error["code"] == "model_not_found"
        assert error["type"] == "invalid_request_error"
        assert error["param"] == "model"
        assert stub.requests == []


def test_request_validation_returns_openai_400_errors(stub: Any, api: Any) -> None:
    with api.open() as client:
        cases = [
            ({"messages": []}, "messages"),
            ({"messages": [{"role": "wizard", "content": "hi"}]}, "messages[0].role"),
            ({"messages": [{"role": "user", "content": "  "}]}, "messages[0].content"),
            ({"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]}, "messages[0].content"),
            ({"messages": [{"role": "user", "content": "hi"}], "temperature": 2.5}, "temperature"),
            ({"messages": [{"role": "user", "content": "hi"}], "max_tokens": 0}, "max_tokens"),
            ({"messages": [{"role": "user", "content": "hi"}], "max_tokens": 999999}, "max_tokens"),
            ({"messages": [{"role": "user", "content": "hi"}], "stream": "yes"}, "stream"),
            ({"messages": [{"role": "user", "content": "hi"}], "n": 2}, "n"),
        ]
        for payload, param in cases:
            response = client.post("/v1/chat/completions", json=payload, headers=AUTH)
            assert response.status_code == 400, (payload, response.text)
            error = response.json()["error"]
            assert error["type"] == "invalid_request_error"
            assert error["code"] == "invalid_request"
            assert error["param"] == param, (payload, error)
        malformed = client.post(
            "/v1/chat/completions",
            content=b"{not json",
            headers={**AUTH, "Content-Type": "application/json"},
        )
        assert malformed.status_code == 400
        assert malformed.json()["error"]["code"] == "invalid_request"
        assert stub.requests == []


def test_request_size_limit_returns_413_openai_error(stub: Any, api: Any) -> None:
    with api.open(PETROS_MAX_REQUEST_BYTES="400") as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "petros-auto", "messages": [{"role": "user", "content": "x" * 600}]},
            headers=AUTH,
        )
        assert response.status_code == 413, response.text
        error = response.json()["error"]
        assert error["type"] == "invalid_request_error"
        assert error["code"] == "request_too_large"
        assert stub.requests == []


def test_rate_limit_is_enforced_per_api_key(stub: Any, api: Any) -> None:
    with api.open(PETROS_RATE_LIMIT_PER_MINUTE="2") as client:
        assert _chat(client, model="deepseek-flash").status_code == 200
        assert _chat(client, model="deepseek-flash").status_code == 200
        third = _chat(client, model="deepseek-flash")
        assert third.status_code == 429, third.text
        error = third.json()["error"]
        assert error["type"] == "rate_limit_error"
        assert error["code"] == "rate_limit_exceeded"
        assert third.headers.get("retry-after")
        fourth = _chat(client, model="deepseek-flash")
        assert fourth.status_code == 429
        assert len(stub.requests) == 2


def test_idempotency_replays_without_second_upstream_call(stub: Any, api: Any) -> None:
    with api.open() as client:
        headers = {**AUTH, "Idempotency-Key": "idem-key-0001"}
        payload = {"model": "deepseek-flash", "messages": [{"role": "user", "content": "once"}]}
        first = client.post("/v1/chat/completions", json=payload, headers=headers)
        assert first.status_code == 200, first.text
        assert len(stub.requests) == 1
        second = client.post("/v1/chat/completions", json=payload, headers=headers)
        assert second.status_code == 200
        assert second.json() == first.json()
        assert second.headers.get("idempotency-replayed") == "true"
        assert len(stub.requests) == 1
        conflict = client.post(
            "/v1/chat/completions",
            json={**payload, "messages": [{"role": "user", "content": "different"}]},
            headers=headers,
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "idempotency_conflict"
        bad = client.post(
            "/v1/chat/completions",
            json=payload,
            headers={**AUTH, "Idempotency-Key": "short"},
        )
        assert bad.status_code == 400
        assert bad.json()["error"]["param"] == "Idempotency-Key"


def test_cost_is_recorded_from_configured_rates(stub: Any, api: Any) -> None:
    stub.queue(
        "nvidia",
        {
            "mode": "ok",
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200},
        },
    )
    expected_cost = round((1000 * 2.5 + 200 * 10.0) / 1_000_000.0, 8)
    with api.open(
        PETROS_DEEPSEEK_API_KEY="",
        PETROS_NVIDIA_INPUT_USD_PER_1M="2.5",
        PETROS_NVIDIA_OUTPUT_USD_PER_1M="10.0",
    ) as client:
        response = _chat(client)
        assert response.status_code == 200, response.text
        assert response.json()["petros"]["cost_usd"] == expected_cost
        usage = client.get("/admin/usage", headers=ADMIN).json()
        assert usage["recent"][-1]["cost_usd"] == expected_cost
        assert usage["totals"]["cost_usd"] == expected_cost
        assert usage["providers"]["nvidia"]["cost_usd"] == expected_cost
        assert usage["pricing"]["nvidia"] == {
            "input_usd_per_1m": 2.5,
            "output_usd_per_1m": 10.0,
        }


def test_open_circuit_is_skipped_and_recovers_after_cooldown(stub: Any, api: Any) -> None:
    stub.queue("deepseek", {"mode": "error", "status": 503, "message": "down"})
    with api.open(
        PETROS_FAILURE_THRESHOLD="1",
        PETROS_COOLDOWN_SECONDS="1",
        PETROS_UNAVAILABLE_COOLDOWN_SECONDS="1",
    ) as client:
        first = _chat(client)
        assert first.status_code == 200 and first.json()["petros"]["provider"] == "nvidia"
        assert stub.providers_requested() == ["deepseek", "nvidia"]
        second = _chat(client)
        assert second.status_code == 200 and second.json()["petros"]["provider"] == "nvidia"
        # DeepSeek's circuit is open, so the second request went straight to NVIDIA.
        assert stub.providers_requested() == ["deepseek", "nvidia", "nvidia"]
        time.sleep(1.2)
        third = _chat(client)
        assert third.status_code == 200 and third.json()["petros"]["provider"] == "deepseek"
        assert stub.providers_requested()[-1] == "deepseek"


def test_health_root_and_openai_not_found(stub: Any, api: Any) -> None:
    with api.open() as client:
        health = client.get("/health")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["service"] == "petros-token-pools"
        assert body["redis"] == "unavailable"
        # 11 providers in the registry; with the test environment only the two
        # keyed providers (deepseek, nvidia) are configured.
        assert body["providers"] == {"configured": 2, "total": 11}
        assert body["models"]["registered"] == 13
        assert "nvidia" not in health.text.lower()
        assert "deepseek" not in health.text.lower()
        assert "nvapi-" not in health.text
        root = client.get("/")
        assert root.status_code == 200 and root.json()["api_base"] == "/v1"
        suffix = client.get("/v1/does-not-exist", headers=AUTH)
        assert suffix.status_code == 404
        assert suffix.json()["error"]["code"] == "not_found"
        assert suffix.json()["error"]["type"] == "invalid_request_error"
