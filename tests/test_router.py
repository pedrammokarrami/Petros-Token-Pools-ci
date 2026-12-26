"""GrexLabs first-model router: ordering, fallback, streaming and prompt data."""

from __future__ import annotations

import json
from typing import Any

from conftest import AUTH

from app.router import parse_router_choice

CHOSEN = "nvidia/nemotron-3-ultra-550b-a55b"
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write a text file",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]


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


def test_petros_auto_uses_grexlabs_router_first_and_selects_best_model(
    stub: Any, api: Any
) -> None:
    with api.open(PETROS_ROUTER_ENABLED="true", PETROS_PROVIDER_ORDER="deepseek,nvidia") as client:
        stub.queue(
            "router",
            {
                "content": '```json\n{"model":"nvidia/nemotron-3-ultra-550b-a55b","reason":"coding needs strongest model"}\n```'
            },
        )
        stub.queue("nvidia", {"content": "router chose me"})
        response = _chat(
            client,
            tools=TOOLS,
            messages=[
                {
                    "role": "user",
                    "content": "Write a Python function to parse JSON and debug it.",
                }
            ],
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "nvidia"
        assert body["model"] == CHOSEN
        router = body["petros"]["router"]
        assert router["provider"] == "grexlabs"
        assert router["model"] == "deepseek/deepseek-v4:free"
        assert router["selected_model"] == CHOSEN
        assert router["selected_provider"] == "nvidia"
        assert router["fallback"] is False
        assert router["error_class"] == ""
        assert "coding" in router["reason"]
        assert [item["provider"] for item in stub.requests] == ["router", "nvidia"]
        router_req = stub.requests[0]
        assert router_req["path"] == "/router/chat/completions"
        assert router_req["authorization"] == ""
        sent = router_req["body"]
        assert sent["model"] == "deepseek/deepseek-v4:free"
        assert sent["temperature"] == 0
        assert sent["max_tokens"] == 256
        assert sent["stream"] is False
        assert sent["messages"][0]["role"] == "system"
        assert "router" in sent["messages"][0]["content"].lower()
        prompt = sent["messages"][1]["content"]
        assert "ALLOWED_MODELS" in prompt
        assert CHOSEN in prompt and "deepseek-flash" in prompt
        assert '"has_tools": true' in prompt
        assert "write_file" in prompt
        assert "Write a Python function to parse JSON and debug it." in prompt
        assert stub.requests[1]["body"]["model"] == CHOSEN


def test_petros_auto_router_selects_model_for_streaming(stub: Any, api: Any) -> None:
    with api.open(PETROS_ROUTER_ENABLED="true", PETROS_PROVIDER_ORDER="deepseek,nvidia") as client:
        stub.queue("router", {"content": json.dumps({"model": CHOSEN, "reason": "best for code"})})
        stub.queue("nvidia", {"pieces": ["Hi"]})
        response = _chat(
            client,
            stream=True,
            messages=[{"role": "user", "content": "Explain this code"}],
        )
        assert response.status_code == 200, response.text
        events, done = _sse_events(response.text)
        assert done is True
        first_meta = next(event["petros"] for event in events if isinstance(event.get("petros"), dict))
        assert first_meta["provider"] == "nvidia"
        assert first_meta["router"]["selected_model"] == CHOSEN
        assert first_meta["router"]["fallback"] is False
        content = "".join(
            event["choices"][0]["delta"].get("content", "")
            for event in events
            if event.get("choices") and isinstance(event["choices"][0].get("delta"), dict)
        )
        assert content == "Hi"
        assert [item["provider"] for item in stub.requests] == ["router", "nvidia"]
        assert stub.requests[1]["body"]["stream"] is True


def test_router_failure_falls_back_to_existing_provider_order(stub: Any, api: Any) -> None:
    with api.open(PETROS_ROUTER_ENABLED="true", PETROS_PROVIDER_ORDER="deepseek,nvidia") as client:
        stub.queue("router", {"mode": "error", "status": 503, "message": "rate limited"})
        stub.queue("deepseek", {"content": "fallback answer"})
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "deepseek"
        router = body["petros"]["router"]
        assert router["fallback"] is True
        assert router["error_class"] == "server_error"
        assert router["selected_model"] == ""
        assert [item["provider"] for item in stub.requests] == ["router", "deepseek"]


def test_router_invalid_choice_falls_back_to_existing_provider_order(stub: Any, api: Any) -> None:
    with api.open(PETROS_ROUTER_ENABLED="true", PETROS_PROVIDER_ORDER="deepseek,nvidia") as client:
        stub.queue("router", {"content": '{"model":"not/allowed","reason":"wrong"}'})
        stub.queue("deepseek", {"content": "fallback answer"})
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "deepseek"
        router = body["petros"]["router"]
        assert router["fallback"] is True
        assert router["error_class"] == "invalid_choice"
        assert router["selected_model"] == ""


def test_router_switches_to_the_next_router_model_when_one_fails(
    stub: Any, api: Any
) -> None:
    with api.open(
        PETROS_ROUTER_ENABLED="true",
        PETROS_PROVIDER_ORDER="deepseek,nvidia",
        PETROS_ROUTER_FALLBACK_MODELS="backup/model:free",
    ) as client:
        stub.queue("router", {"mode": "error", "status": 429, "message": "rate limited"})
        stub.queue("router", {"content": json.dumps({"model": CHOSEN, "reason": "best for code"})})
        stub.queue("nvidia", {"content": "answered by nvidia"})
        response = _chat(
            client, messages=[{"role": "user", "content": "Write a Python function and debug it."}]
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "nvidia"
        router = body["petros"]["router"]
        assert router["fallback"] is False
        assert router["provider"] == "grexlabs"
        assert router["model"] == "backup/model:free"
        assert router["attempts"] == 2
        assert router["tried"][0]["model"] == "deepseek/deepseek-v4:free"
        assert router["tried"][0]["error_class"] == "rate_limited"
        router_requests = [item for item in stub.requests if item["provider"] == "router"]
        assert [item["body"]["model"] for item in router_requests] == [
            "deepseek/deepseek-v4:free",
            "backup/model:free",
        ]


def test_router_falls_back_to_provider_order_when_every_router_model_fails(
    stub: Any, api: Any
) -> None:
    with api.open(
        PETROS_ROUTER_ENABLED="true",
        PETROS_PROVIDER_ORDER="deepseek,nvidia",
        PETROS_ROUTER_FALLBACK_MODELS="backup/model:free",
    ) as client:
        stub.queue("router", {"mode": "error", "status": 503, "message": "down"})
        stub.queue("router", {"mode": "error", "status": 500, "message": "still down"})
        stub.queue("deepseek", {"content": "fallback answer"})
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "deepseek"
        router = body["petros"]["router"]
        assert router["fallback"] is True
        assert router["attempts"] == 2
        assert [item["error_class"] for item in router["tried"]] == [
            "server_error",
            "server_error",
        ]
        assert [item["provider"] for item in stub.requests] == ["router", "router", "deepseek"]


def test_coding_uses_freecode_router_first_and_switches_when_it_fails(
    stub: Any, api: Any
) -> None:
    with api.open(
        PETROS_ROUTER_ENABLED="true",
        PETROS_PROVIDER_ORDER="deepseek,nvidia",
        PETROS_FREECODE_ENABLED="true",
        PETROS_FREECODE_API_KEY="fc-test-key-0001",
    ) as client:
        stub.queue("freecode", {"mode": "error", "status": 503, "message": "freecode down"})
        stub.queue("router", {"content": json.dumps({"model": CHOSEN, "reason": "best for code"})})
        stub.queue("nvidia", {"content": "answered"})
        response = _chat(
            client,
            messages=[{"role": "user", "content": "Refactor this Python function and fix the bug."}],
        )
        assert response.status_code == 200, response.text
        router = response.json()["petros"]["router"]
        assert router["fallback"] is False
        assert router["attempts"] == 2
        assert router["tried"][0] == {
            "provider": "freecode",
            "model": "free",
            "error_class": "server_error",
            "status": 503,
        }
        assert router["provider"] == "grexlabs"
        assert [item["provider"] for item in stub.requests] == ["freecode", "router", "nvidia"]
        first = stub.requests[0]
        assert first["path"] == "/freecode/chat/completions"
        assert first["authorization"] == "Bearer fc-test-key-0001"
        assert first["body"]["model"] == "free"


def test_freecode_works_keyless_and_rests_after_an_auth_refusal(
    stub: Any, api: Any
) -> None:
    with api.open(
        PETROS_ROUTER_ENABLED="true",
        PETROS_PROVIDER_ORDER="freecode,deepseek,nvidia",
        PETROS_FREECODE_ENABLED="true",
        PETROS_FREECODE_API_KEY="",
    ) as client:
        # The deployed freecode.sh API answers 401 without an account key.
        stub.queue("freecode", {"mode": "error", "status": 401, "message": "unauthorized"})
        stub.queue("router", {"content": json.dumps({"model": CHOSEN, "reason": "best for code"})})
        stub.queue("nvidia", {"content": "answered"})
        first = _chat(
            client,
            messages=[{"role": "user", "content": "Write a Python function and debug it."}],
        )
        assert first.status_code == 200, first.text
        body = first.json()
        assert body["petros"]["provider"] == "nvidia"
        router = body["petros"]["router"]
        assert router["tried"][0]["provider"] == "freecode"
        assert router["tried"][0]["error_class"] == "auth"
        assert router["provider"] == "grexlabs"
        keyless_call = stub.requests[0]
        assert keyless_call["path"] == "/freecode/chat/completions"
        assert keyless_call["authorization"] == ""

        # The refused source rests, so the next coding request starts at GrexLabs.
        stub.queue("router", {"content": json.dumps({"model": CHOSEN, "reason": "best for code"})})
        stub.queue("nvidia", {"content": "answered again"})
        before = len(stub.requests)
        second = _chat(
            client,
            messages=[{"role": "user", "content": "Refactor this function."}],
        )
        assert second.status_code == 200, second.text
        assert second.json()["petros"]["provider"] == "nvidia"
        second_router = second.json()["petros"]["router"]
        assert second_router["attempts"] == 1
        assert second_router["tried"] == []
        assert [item["provider"] for item in stub.requests[before:]] == ["router", "nvidia"]


def test_freecode_model_is_offered_and_chosen_for_coding(stub: Any, api: Any) -> None:
    with api.open(
        PETROS_ROUTER_ENABLED="true",
        PETROS_PROVIDER_ORDER="freecode,deepseek,nvidia",
        PETROS_FREECODE_ENABLED="true",
    ) as client:
        stub.queue("freecode", {"content": json.dumps({"model": "free", "reason": "coding model"})})
        stub.queue("freecode", {"content": "the code answer"})
        response = _chat(
            client,
            messages=[{"role": "user", "content": "Write a JavaScript function for this component."}],
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "freecode"
        assert body["model"] == "free"
        assert body["choices"][0]["message"]["content"] == "the code answer"
        router_request = stub.requests[0]
        assert router_request["provider"] == "freecode"
        system_prompt = router_request["body"]["messages"][0]["content"]
        assert "freecode.sh" in system_prompt
        prompt = router_request["body"]["messages"][1]["content"]
        assert "provider: freecode" in prompt
        provider_call = stub.requests[1]
        assert provider_call["path"] == "/freecode/chat/completions"
        assert provider_call["authorization"] == ""
        assert provider_call["body"]["model"] == "free"


def test_router_chain_entry_adds_a_named_router_source(stub: Any, api: Any) -> None:
    with api.open(
        PETROS_ROUTER_ENABLED="true",
        PETROS_PROVIDER_ORDER="deepseek,nvidia",
        PETROS_ROUTER_CHAIN="router=" + stub.router_base + "|alt-router-model",
    ) as client:
        stub.queue("router", {"mode": "error", "status": 500, "message": "primary router down"})
        stub.queue("router", {"content": json.dumps({"model": CHOSEN, "reason": "coding"})})
        stub.queue("nvidia", {"content": "answered"})
        response = _chat(client)
        assert response.status_code == 200, response.text
        router = response.json()["petros"]["router"]
        assert router["fallback"] is False
        assert router["attempts"] == 2
        assert router["model"] == "alt-router-model"
        assert [item["body"]["model"] for item in stub.requests if item["provider"] == "router"] == [
            "deepseek/deepseek-v4:free",
            "alt-router-model",
        ]


def test_explicit_model_bypasses_router(stub: Any, api: Any) -> None:
    with api.open(PETROS_ROUTER_ENABLED="true", PETROS_PROVIDER_ORDER="deepseek,nvidia") as client:
        stub.queue("deepseek", {"content": "direct answer"})
        response = _chat(client, model="deepseek-flash")
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "direct answer"
        assert "router" not in response.json()["petros"]
        assert [item["provider"] for item in stub.requests] == ["deepseek"]


def test_models_catalog_reports_router(api: Any) -> None:
    with api.open(PETROS_ROUTER_ENABLED="true") as client:
        body = client.get("/v1/models", headers=AUTH).json()
        auto = body["data"][0]
        assert auto["id"] == "petros-auto"
        assert auto["petros"]["router"] == {
            "provider": "grexlabs",
            "model": "deepseek/deepseek-v4:free",
            "mode": "first",
        }


def test_parse_router_choice_variants() -> None:
    allowed = ["a/b", "c-d", "e"]
    assert parse_router_choice('{"model":"a/b","reason":"x"}', allowed) == ("a/b", "x")
    assert parse_router_choice('```json\n{"model":"c-d","reason":"y"}\n```', allowed)[0] == "c-d"
    assert parse_router_choice('{"model":"A/B","reason":"z"}', allowed)[0] == "a/b"
    assert parse_router_choice("I choose a/b because it fits", allowed)[0] == "a/b"
    assert parse_router_choice('{"model":"bad"}', allowed) == ("", "")
    assert parse_router_choice("", allowed) == ("", "")
    assert parse_router_choice("anything", []) == ("", "")
