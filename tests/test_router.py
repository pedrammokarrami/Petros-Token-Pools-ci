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
