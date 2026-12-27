"""Free-site providers, daily per-provider quotas and the one-key daily scenario.

Every test runs over real HTTP through the FastAPI app against the local stub
upstream (no external network). A single customer API key (AUTH) answers from
several free sites in one day; each site's daily request/token quota is kept
per UTC day and an exhausted site is skipped for the next one.
"""

from __future__ import annotations

import json
import time
from typing import Any

import app.pool as pool_module
from conftest import ADMIN, AUTH

KEYLESS_ENV = {
    "PETROS_DEEPSEEK_API_KEY": "",
    "PETROS_NVIDIA_API_KEY": "",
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


def _health(client: Any) -> dict[str, Any]:
    body = client.get("/admin/health", headers=ADMIN).json()
    return {item["provider"]: item for item in body["providers"]}


def test_pollinations_keyless_answers_with_only_the_customer_key(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="pollinations",
        PETROS_POLLINATIONS_ENABLED="true",
    ) as client:
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "pollinations"
        assert body["model"] == "openai-fast"
        assert body["choices"][0]["message"]["content"] == "stub-pollinations: hi"
        sent = stub.requests[-1]
        assert sent["provider"] == "pollinations"
        assert sent["path"] == "/pollinations/openai"
        # Keyless: no provider Authorization header was sent.
        assert sent["authorization"] == ""
        assert sent["body"]["model"] == "openai-fast"
        assert sent["body"]["private"] is True
        assert sent["body"]["referrer"] == "petros-token-pools"
        ids = [item["id"] for item in client.get("/v1/models", headers=AUTH).json()["data"]]
        assert "openai-fast" in ids


def test_duckduckgo_vqd_handshake_and_buffered_stream(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="duckduckgo",
        PETROS_DUCKDUCKGO_ENABLED="true",
    ) as client:
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "duckduckgo"
        assert body["model"] == "gpt-4o-mini"
        assert body["choices"][0]["message"]["content"] == "duck-answer"
        assert [item["method"] for item in stub.requests] == ["GET", "POST"]
        status, chat = stub.requests
        assert status["path"] == "/duckduckgo/duckchat/v1/status"
        assert status["headers"]["x-vqd-accept"] == "1"
        assert chat["path"] == "/duckduckgo/duckchat/v1/chat"
        assert chat["headers"]["x-vqd-4"] == "vqd-stub-1"
        assert chat["body"]["canFetchMetadata"] is False
        assert chat["body"]["model"] == "gpt-4o-mini"

        stream = _chat(client, stream=True)
        assert stream.status_code == 200, stream.text
        events, done = _sse_events(stream.text)
        assert done is True
        contents = "".join(
            event["choices"][0]["delta"].get("content", "")
            for event in events
            if event.get("choices") and isinstance(event["choices"][0].get("delta"), dict)
        )
        assert contents == "duck-answer"
        admin = client.get("/admin/usage", headers=ADMIN).json()
        recent = admin["recent"][-1]
        assert recent["provider"] == "duckduckgo"
        assert recent["stream"] is True
        assert recent["usage_reported"] is False
        assert recent["usage"]["total_tokens"] == 0


def test_duckduckgo_json_token_and_html_page_fallback(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="duckduckgo",
        PETROS_DUCKDUCKGO_ENABLED="true",
    ) as client:
        stub.queue("duckduckgo", {"status_mode": "json", "vqd": "vqd-stub-json"})
        response = _chat(client)
        assert response.status_code == 200, response.text
        chat = [item for item in stub.requests if item["path"].endswith("/chat")][-1]
        assert chat["headers"]["x-vqd-4"] == "vqd-stub-json"

        before = len(stub.requests)
        stub.queue("duckduckgo", {"status_mode": "error"})
        second = _chat(client)
        assert second.status_code == 200, second.text
        requests = stub.requests[before:]
        assert requests[0]["path"].endswith("/duckchat/v1/status")
        assert requests[1]["method"] == "GET" and requests[1]["path"] == "/duckduckgo/"
        chat = [item for item in requests if item["path"].endswith("/chat")][-1]
        assert chat["headers"]["x-vqd-4"] == "vqd-stub-html"


def test_aifreeforever_question_payload_sse_tokens_and_json_answer(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="aifreeforever",
        PETROS_AIFREE_ENABLED="true",
    ) as client:
        stub.queue("aifreeforever", {"mode": "ok", "pieces": ["Ai", "Free"]})
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "aifreeforever"
        assert body["model"] == "gpt-6-3-astra"
        assert body["choices"][0]["message"]["content"] == "AiFree"
        sent = stub.requests[-1]
        assert sent["path"] == "/aifreeforever/api/generate-ai-answer-openrouter"
        assert sent["body"]["question"] == "hi"
        assert sent["body"]["model"] == "gpt-6-3-astra"
        assert sent["headers"]["x-email-gate"] == "own"
        assert sent["headers"]["x-chat-id"].startswith("petros-")

        stub.queue("aifreeforever", {"mode": "json", "content": "json answer"})
        second = _chat(client)
        assert second.status_code == 200, second.text
        assert second.json()["choices"][0]["message"]["content"] == "json answer"

        stub.queue("aifreeforever", {"mode": "answer_error", "message": "site refused"})
        third = _chat(client)
        assert third.status_code == 502, third.text
        assert third.json()["error"]["code"] == "upstream_error"


def test_kilo_gateway_free_models_work_without_a_key(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="kilo",
        PETROS_KILO_ENABLED="true",
        PETROS_KILO_MODELS="upstage/solar-mini-4-5-free,kilo-auto/free",
        PETROS_ROUTER_ENABLED="false",
    ) as client:
        stub.queue("kilo", {"content": "kilo answer"})
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "kilo"
        assert body["model"] == "upstage/solar-mini-4-5-free"
        assert body["choices"][0]["message"]["content"] == "kilo answer"
        sent = stub.requests[-1]
        assert sent["path"] == "/kilo/chat/completions"
        assert sent["authorization"] == ""
        assert sent["body"]["model"] == "upstage/solar-mini-4-5-free"
        ids = [item["id"] for item in client.get("/v1/models", headers=AUTH).json()["data"]]
        assert "upstage/solar-mini-4-5-free" in ids
        assert "kilo-auto/free" in ids


def test_pollinations_gateway_uses_the_free_token(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="pollinations_gateway",
        PETROS_POLLINATIONS_ENABLED="false",
        PETROS_POLLINATIONS_TOKEN="pln-test-token-0001",
    ) as client:
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "pollinations_gateway"
        assert body["model"] == "openai/gpt-6.3-astra"
        sent = stub.requests[-1]
        assert sent["path"] == "/pollinations_gateway/chat/completions"
        assert sent["authorization"] == "Bearer pln-test-token-0001"
        ids = [item["id"] for item in client.get("/v1/models", headers=AUTH).json()["data"]]
        assert "openai/gpt-6.3-astra" in ids


def test_gemini_and_openrouter_are_keyed_openai_compatible(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="gemini,openrouter",
        PETROS_GEMINI_API_KEY="gemini-test-key-0001",
        PETROS_GEMINI_MODELS="gemini-2.5-flash",
        PETROS_OPENROUTER_API_KEY="sk-or-test-key-0001",
    ) as client:
        gemini = _chat(client, model="gemini-2.5-flash")
        assert gemini.status_code == 200, gemini.text
        assert gemini.json()["petros"]["provider"] == "gemini"
        sent = stub.requests[-1]
        assert sent["path"] == "/gemini/chat/completions"
        assert sent["authorization"] == "Bearer gemini-test-key-0001"

        openrouter = _chat(client, model="openrouter/free")
        assert openrouter.status_code == 200, openrouter.text
        assert openrouter.json()["petros"]["provider"] == "openrouter"
        sent = stub.requests[-1]
        assert sent["path"] == "/openrouter/chat/completions"
        assert sent["authorization"] == "Bearer sk-or-test-key-0001"

        stub.queue("gemini", {"mode": "error", "status": 500, "message": "gemini down"})
        failover = _chat(client)
        assert failover.status_code == 200, failover.text
        body = failover.json()
        assert body["petros"]["provider"] == "openrouter"
        assert body["petros"]["failover_from"] == ["gemini:gemini-2.5-flash"]
        assert stub.providers_requested()[-2:] == ["gemini", "openrouter"]


def test_free_gateway_uses_configured_base_key_and_model_list(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="freegateway",
        PETROS_FREE_GATEWAY_BASE=stub.freegateway_base,
        PETROS_FREE_GATEWAY_API_KEY="free-gateway-key-0001",
        PETROS_FREE_GATEWAY_MODELS="kimi-k3,deepseek-v4.1-flash-free",
    ) as client:
        ids = [item["id"] for item in client.get("/v1/models", headers=AUTH).json()["data"]]
        assert "kimi-k3" in ids and "deepseek-v4.1-flash-free" in ids
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "freegateway"
        assert body["model"] == "kimi-k3"
        sent = stub.requests[-1]
        assert sent["path"] == "/freegateway/chat/completions"
        assert sent["authorization"] == "Bearer free-gateway-key-0001"


def test_daily_request_quota_skips_provider_and_next_free_site_answers(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="pollinations,duckduckgo",
        PETROS_POLLINATIONS_ENABLED="true",
        PETROS_DUCKDUCKGO_ENABLED="true",
        PETROS_PROVIDER_DAILY_REQUESTS="pollinations=2",
    ) as client:
        providers = []
        for _ in range(4):
            response = _chat(client)
            assert response.status_code == 200, response.text
            providers.append(response.json()["petros"]["provider"])
        assert providers == ["pollinations", "pollinations", "duckduckgo", "duckduckgo"]
        assert [item["provider"] for item in stub.requests if item["method"] == "POST"] == [
            "pollinations",
            "pollinations",
            "duckduckgo",
            "duckduckgo",
        ]
        health = _health(client)
        quota = health["pollinations"]["daily_quota"]
        assert quota["requests"] == 2
        assert quota["requests_limit"] == 2
        assert quota["tokens_limit"] == 0
        assert quota["day"] == time.strftime("%Y-%m-%d", time.gmtime())
        usage = client.get("/admin/usage", headers=ADMIN).json()
        assert usage["providers"]["pollinations"]["requests"] == 2
        assert usage["providers"]["duckduckgo"]["requests"] == 2


def test_daily_token_quota_skips_provider(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="pollinations,duckduckgo",
        PETROS_POLLINATIONS_ENABLED="true",
        PETROS_DUCKDUCKGO_ENABLED="true",
        PETROS_PROVIDER_DAILY_TOKENS="pollinations=30",
    ) as client:
        first = _chat(client)
        assert first.status_code == 200 and first.json()["petros"]["provider"] == "pollinations"
        assert first.json()["usage"]["total_tokens"] == 17
        second = _chat(client)
        assert second.status_code == 200 and second.json()["petros"]["provider"] == "pollinations"
        third = _chat(client)
        assert third.status_code == 200 and third.json()["petros"]["provider"] == "duckduckgo"
        quota = _health(client)["pollinations"]["daily_quota"]
        assert quota["tokens"] == 34
        assert quota["tokens_limit"] == 30


def test_daily_quota_resets_on_the_next_utc_day(stub: Any, api: Any, monkeypatch: Any) -> None:
    day = ["2026-01-01"]
    monkeypatch.setattr(pool_module, "utc_day", lambda now=None: day[0])
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="pollinations,duckduckgo",
        PETROS_POLLINATIONS_ENABLED="true",
        PETROS_DUCKDUCKGO_ENABLED="true",
        PETROS_PROVIDER_DAILY_REQUESTS="pollinations=1",
    ) as client:
        first = _chat(client)
        assert first.json()["petros"]["provider"] == "pollinations"
        second = _chat(client)
        assert second.json()["petros"]["provider"] == "duckduckgo"
        assert _health(client)["pollinations"]["daily_quota"]["requests"] == 1

        day[0] = "2026-01-06"
        third = _chat(client)
        assert third.status_code == 200, third.text
        assert third.json()["petros"]["provider"] == "pollinations"
        quota = _health(client)["pollinations"]["daily_quota"]
        assert quota["day"] == "2026-01-06"
        assert quota["requests"] == 1
        assert [item["provider"] for item in stub.requests if item["method"] == "POST"] == [
            "pollinations",
            "duckduckgo",
            "pollinations",
        ]


def test_explicit_model_on_an_exhausted_provider_is_429_with_retry_after(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="pollinations",
        PETROS_POLLINATIONS_ENABLED="true",
        PETROS_PROVIDER_DAILY_REQUESTS="pollinations=1",
    ) as client:
        assert _chat(client, model="openai-fast").status_code == 200
        exhausted = _chat(client, model="openai-fast")
        assert exhausted.status_code == 429, exhausted.text
        error = exhausted.json()["error"]
        assert error["code"] == "daily_quota_exceeded"
        assert error["type"] == "rate_limit_error"
        assert int(exhausted.headers["retry-after"]) >= 1
        assert len(stub.requests) == 1


def test_upstream_retry_after_sets_the_rate_limit_cooldown(stub: Any, api: Any) -> None:
    stub.queue(
        "deepseek",
        {"mode": "error", "status": 429, "message": "slow down", "retry_after": 300},
    )
    with api.open() as client:
        response = _chat(client)
        assert response.status_code == 200, response.text
        assert response.json()["petros"]["provider"] == "nvidia"
        health = _health(client)
        model = next(
            item for item in health["deepseek"]["models"] if item["model"] == "deepseek-flash"
        )
        assert model["error_class"] == "rate_limited"
        # Honored Retry-After: 300s instead of the 60s default cooldown.
        assert model["circuit_open_until"] > time.time() + 250


def test_aihorde_keyless_async_poll_and_buffered_stream(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="aihorde",
        PETROS_AIHORDE_ENABLED="true",
    ) as client:
        stub.queue("aihorde", {"job_id": "job-stub-1"}, {"content": "horde answer"})
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "aihorde"
        assert body["model"] == "aihorde-auto"
        assert body["choices"][0]["message"]["content"] == "horde answer"
        assert [item["method"] for item in stub.requests] == ["POST", "GET"]
        submit, poll = stub.requests
        assert submit["path"] == "/aihorde/generate/text/async"
        assert submit["authorization"] == ""
        assert submit["headers"]["apikey"] == "0000000000"
        assert submit["headers"]["client-agent"].startswith("aigameria-petros")
        assert "hi" in submit["body"]["prompt"]
        assert submit["body"]["prompt"].endswith("Assistant:")
        assert submit["body"]["params"]["max_length"] == 32
        assert "models" not in submit["body"]
        assert poll["path"] == "/aihorde/generate/text/status/job-stub-1"
        ids = [item["id"] for item in client.get("/v1/models", headers=AUTH).json()["data"]]
        assert "aihorde-auto" in ids

        stub.queue("aihorde", {"job_id": "job-stub-2"}, {"content": "horde stream"})
        stream = _chat(client, stream=True)
        assert stream.status_code == 200, stream.text
        events, done = _sse_events(stream.text)
        assert done is True
        contents = "".join(
            event["choices"][0]["delta"].get("content", "")
            for event in events
            if event.get("choices") and isinstance(event["choices"][0].get("delta"), dict)
        )
        assert contents == "horde stream"
        admin = client.get("/admin/usage", headers=ADMIN).json()
        recent = admin["recent"][-1]
        assert recent["provider"] == "aihorde"
        assert recent["usage_reported"] is False


def test_aihorde_model_selection_faulted_and_failure(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="aihorde",
        PETROS_AIHORDE_ENABLED="true",
        PETROS_AIHORDE_MODEL="some/open-model",
    ) as client:
        stub.queue("aihorde", {"job_id": "job-stub-1"}, {"content": "selected answer"})
        response = _chat(client, model="some/open-model")
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "selected answer"
        submit = [item for item in stub.requests if item["method"] == "POST"][-1]
        assert submit["body"]["models"] == ["some/open-model"]

        stub.queue("aihorde", {"job_id": "job-stub-2"}, {"faulted": True, "message": "worker faulted"})
        faulted = _chat(client)
        assert faulted.status_code == 502, faulted.text
        assert faulted.json()["error"]["code"] == "upstream_error"

    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="aihorde",
        PETROS_AIHORDE_ENABLED="true",
    ) as client:
        stub.queue("aihorde", {"mode": "error", "status": 500, "message": "horde down"})
        down = _chat(client)
        assert down.status_code == 502, down.text
        assert down.json()["error"]["code"] == "upstream_error"


def test_one_petros_key_daily_free_scenario_across_sites(stub: Any, api: Any) -> None:
    """One valid customer key, one day, several free sites with per-site quotas."""
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="pollinations,duckduckgo,aifreeforever",
        PETROS_POLLINATIONS_ENABLED="true",
        PETROS_DUCKDUCKGO_ENABLED="true",
        PETROS_AIFREE_ENABLED="true",
        PETROS_PROVIDER_DAILY_REQUESTS="pollinations=2,duckduckgo=1",
    ) as client:
        answers = []
        for index in range(4):
            response = _chat(client)
            assert response.status_code == 200, (index, response.text)
            body = response.json()
            assert body["petros"]["requested_model"] == "petros-auto"
            answers.append((body["petros"]["provider"], body["model"]))
        assert answers == [
            ("pollinations", "openai-fast"),
            ("pollinations", "openai-fast"),
            ("duckduckgo", "gpt-4o-mini"),
            ("aifreeforever", "gpt-6-3-astra"),
        ]
        # Only the customer's Petros key ever authenticated a request; the free
        # sites were reached with no provider key at all.
        assert all(
            item["authorization"] == "" for item in stub.requests if item["method"] == "POST"
        )
        usage = client.get("/admin/usage", headers=ADMIN).json()
        assert usage["totals"]["requests"] == 4
        assert usage["totals"]["errors"] == 0
        assert usage["providers"]["pollinations"]["requests"] == 2
        assert usage["providers"]["duckduckgo"]["requests"] == 1
        assert usage["providers"]["aifreeforever"]["requests"] == 1
        health = _health(client)
        assert health["pollinations"]["daily_quota"]["requests"] == 2
        assert health["duckduckgo"]["daily_quota"]["requests"] == 1
        assert health["aifreeforever"]["daily_quota"]["requests"] == 1
