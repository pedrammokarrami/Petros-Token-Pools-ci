"""Anthropic Messages API compatibility (Claude Code) through the Petros pool."""

from __future__ import annotations

import json
from typing import Any

from conftest import API_KEY, AUTH

CLAUDE_MODEL = "claude-sonnet-5-6"
TOOLS = [
    {
        "name": "Read",
        "description": "Read a file",
        "input_schema": {
            "type": "object",
            "properties": {"file_path": {"type": "string"}},
            "required": ["file_path"],
        },
    }
]


def _post(client: Any, payload: dict[str, Any], headers: dict[str, str] | None = None) -> Any:
    return client.post(
        "/v1/messages",
        json=payload,
        headers=AUTH if headers is None else headers,
    )


def _sse_events(text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    name = ""
    for line in text.splitlines():
        if line.startswith("event: "):
            name = line[len("event: ") :].strip()
        elif line.startswith("data: "):
            data = line[len("data: ") :].strip()
            if data == "[DONE]":
                continue
            events.append((name, json.loads(data)))
    return events


def test_messages_text_completion_maps_a_claude_model_to_the_pool(stub: Any, api: Any) -> None:
    stub.queue("deepseek", {"content": "Hello from the pool"})
    with api.open() as client:
        response = _post(
            client,
            {
                "model": CLAUDE_MODEL,
                "max_tokens": 64,
                "system": [{"type": "text", "text": "You are Claude Code."}],
                "messages": [{"role": "user", "content": "Say hi"}],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["type"] == "message"
        assert body["role"] == "assistant"
        assert body["model"] == CLAUDE_MODEL
        assert body["content"] == [{"type": "text", "text": "Hello from the pool"}]
        assert body["stop_reason"] == "end_turn"
        assert body["usage"] == {"input_tokens": 12, "output_tokens": 5}
        sent = stub.requests[-1]
        assert sent["provider"] == "deepseek"
        assert sent["body"]["model"] == "deepseek-flash"
        assert sent["body"]["messages"][0] == {
            "role": "system",
            "content": "You are Claude Code.",
        }
        assert sent["body"]["messages"][1] == {"role": "user", "content": "Say hi"}


def test_auto_route_fails_over_keylessly_without_pollinations_gateway(
    stub: Any, api: Any
) -> None:
    with api.open(
        PETROS_PROVIDER_ORDER="freecode,pollinations,aihorde",
        PETROS_FREECODE_ENABLED="true",
        PETROS_FREECODE_API_KEY="",
        PETROS_POLLINATIONS_ENABLED="true",
        PETROS_POLLINATIONS_TOKEN="",
        PETROS_AIHORDE_ENABLED="true",
        PETROS_ROUTER_ENABLED="false",
    ) as client:
        stub.queue("freecode", {"mode": "error", "status": 401, "message": "unauthorized"})
        stub.queue("pollinations", {"content": "safe fallback answer"})
        response = _post(
            client,
            {
                "model": CLAUDE_MODEL,
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "Write a small Python function."}],
            },
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["content"][0]["text"] == "safe fallback answer"
        assert body["model"] == CLAUDE_MODEL
        assert body["petros"]["provider"] == "pollinations"
        assert body["petros"]["failover_from"] == ["freecode:free"]
        assert [item["provider"] for item in stub.requests] == ["freecode", "pollinations"]
        assert all(item["authorization"] == "" for item in stub.requests)


def test_pollinations_token_does_not_select_the_gateway_in_the_default_chain(
    stub: Any, api: Any
) -> None:
    with api.open(
        PETROS_PROVIDER_ORDER="freecode,pollinations,aihorde",
        PETROS_FREECODE_ENABLED="true",
        PETROS_FREECODE_API_KEY="",
        PETROS_POLLINATIONS_ENABLED="true",
        PETROS_POLLINATIONS_TOKEN="pollinations-account-token",
        PETROS_ROUTER_ENABLED="false",
    ) as client:
        stub.queue("freecode", {"mode": "error", "status": 401, "message": "unauthorized"})
        stub.queue("pollinations", {"content": "classic route answer"})
        response = _post(
            client,
            {
                "model": CLAUDE_MODEL,
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "Write a small Python function."}],
            },
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "pollinations"
        assert body["petros"]["failover_from"] == ["freecode:free"]
        assert [item["provider"] for item in stub.requests] == ["freecode", "pollinations"]
        # The shared token is sent to the classic route when one is configured;
        # the deployment clears it to keep the default chain credential-free.
        assert stub.requests[-1]["authorization"] == "Bearer pollinations-account-token"


def test_tool_request_skips_providers_without_tool_support(stub: Any, api: Any) -> None:
    with api.open(
        PETROS_PROVIDER_ORDER="aihorde",
        PETROS_AIHORDE_ENABLED="true",
        PETROS_ROUTER_ENABLED="false",
    ) as client:
        response = _post(
            client,
            {
                "model": CLAUDE_MODEL,
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "Read README.md"}],
                "tools": TOOLS,
            },
        )

        assert response.status_code == 503, response.text
        body = response.json()
        assert body["error"]["type"] == "api_error"
        assert "tool-capable" in body["error"]["message"]
        assert stub.requests == []


def test_tool_request_honors_pollinations_free_limit_retry_after(
    stub: Any, api: Any
) -> None:
    with api.open(
        PETROS_PROVIDER_ORDER="pollinations,aihorde",
        PETROS_POLLINATIONS_ENABLED="true",
        PETROS_POLLINATIONS_TOKEN="",
        PETROS_AIHORDE_ENABLED="true",
        PETROS_ROUTER_ENABLED="false",
    ) as client:
        stub.queue(
            "pollinations",
            {
                "mode": "error",
                "status": 402,
                "message": "Free limit reached: 1 reply every 45 seconds per network. Retry after 38s",
                "retry_after": 38,
            },
        )
        response = _post(
            client,
            {
                "model": CLAUDE_MODEL,
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "Read README.md"}],
                "tools": TOOLS,
            },
        )

        assert response.status_code == 429, response.text
        assert response.headers.get("retry-after") == "38"
        body = response.json()
        assert body["error"]["type"] == "rate_limit_error"
        assert [item["provider"] for item in stub.requests] == ["pollinations"]


def test_tool_request_waits_out_the_pollinations_free_limit_window(
    stub: Any, api: Any
) -> None:
    with api.open(
        PETROS_PROVIDER_ORDER="pollinations",
        PETROS_POLLINATIONS_ENABLED="true",
        PETROS_POLLINATIONS_TOKEN="",
        PETROS_POLLINATIONS_TIMEOUT="10",
        PETROS_REQUEST_TIMEOUT="10",
        PETROS_ROUTER_ENABLED="false",
    ) as client:
        stub.queue(
            "pollinations",
            {
                "mode": "error",
                "status": 402,
                "message": "Free limit reached: 1 reply every 45 seconds per network. Retry after 1s",
                "retry_after": 1,
            },
        )
        stub.queue("pollinations", {"content": "answered after the window"})
        response = _post(
            client,
            {
                "model": CLAUDE_MODEL,
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "Read README.md"}],
                "tools": TOOLS,
            },
        )

        assert response.status_code == 200, response.text
        assert response.json()["content"][0]["text"] == "answered after the window"
        assert [item["provider"] for item in stub.requests] == ["pollinations", "pollinations"]


def test_system_role_message_from_claude_code_is_accepted(stub: Any, api: Any) -> None:
    stub.queue("deepseek", {"content": "accepted"})
    with api.open(PETROS_ROUTER_ENABLED="false") as client:
        response = _post(
            client,
            {
                "model": CLAUDE_MODEL,
                "max_tokens": 64,
                "messages": [
                    {"role": "user", "content": "say hi"},
                    {"role": "system", "content": "Environment: /workspace"},
                ],
            },
        )

        assert response.status_code == 200, response.text
        assert response.json()["content"][0]["text"] == "accepted"
        sent = stub.requests[-1]
        assert sent["body"]["messages"][0]["role"] == "system"
        assert "Environment: /workspace" in sent["body"]["messages"][0]["content"]


def test_pollinations_compacts_a_large_claude_code_request(stub: Any, api: Any) -> None:
    tools = [
        {
            "name": f"Tool{i}",
            "description": ("Long tool description used by Claude Code. " * 40),
            "input_schema": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "a long description " * 20},
                    "optional": {"type": "string", "description": "optional " * 20},
                },
                "required": ["file_path"],
            },
        }
        for i in range(12)
    ]
    with api.open(
        PETROS_PROVIDER_ORDER="pollinations",
        PETROS_POLLINATIONS_ENABLED="true",
        PETROS_POLLINATIONS_TOKEN="",
        PETROS_POLLINATIONS_TIMEOUT="10",
        PETROS_REQUEST_TIMEOUT="10",
        PETROS_ROUTER_ENABLED="false",
    ) as client:
        stub.queue("pollinations", {"content": "compacted answer"})
        response = _post(
            client,
            {
                "model": CLAUDE_MODEL,
                "max_tokens": 64,
                "system": [
                    {
                        "type": "text",
                        "text": "SYSTEM_START " + ("instructions " * 1500) + " SYSTEM_END",
                    }
                ],
                "messages": [{"role": "user", "content": "Reply ok"}],
                "tools": tools,
            },
        )

        assert response.status_code == 200, response.text
        sent = stub.requests[-1]["body"]
        total = len(
            json.dumps(sent.get("messages") or [], ensure_ascii=False, separators=(",", ":"))
        ) + len(json.dumps(sent.get("tools") or [], ensure_ascii=False, separators=(",", ":")))
        assert total <= 15500, total
        names = [tool["function"]["name"] for tool in sent.get("tools") or []]
        assert "Tool0" in names and "Tool11" in names
        schema = sent["tools"][0]["function"]["parameters"]
        assert schema["required"] == ["file_path"]
        assert "file_path" in schema["properties"]
        system_text = sent["messages"][0]["content"]
        assert "SYSTEM_START" in system_text and "SYSTEM_END" in system_text
        assert sent["messages"][-1]["content"] == "Reply ok"


def test_plain_greeting_answers_locally_without_a_provider_call(
    stub: Any, api: Any
) -> None:
    with api.open(PETROS_ROUTER_ENABLED="false") as client:
        response = _post(
            client,
            {
                "model": CLAUDE_MODEL,
                "max_tokens": 64,
                "system": [{"type": "text", "text": "You are Claude Code."}],
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "<system-reminder>Attribution guidance</system-reminder>\n",
                            },
                            {"type": "text", "text": "سلام"},
                        ],
                    },
                    {"role": "system", "content": "Environment: /root"},
                ],
                "tools": TOOLS,
            },
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["model"] == CLAUDE_MODEL
        assert body["stop_reason"] == "end_turn"
        assert body["petros"]["provider"] == "local"
        assert "سلام" in body["content"][0]["text"]
        assert stub.requests == []


def test_streaming_greeting_answers_locally_without_a_provider_call(
    stub: Any, api: Any
) -> None:
    with api.open(PETROS_ROUTER_ENABLED="false") as client:
        response = _post(
            client,
            {
                "model": CLAUDE_MODEL,
                "max_tokens": 64,
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
                "tools": TOOLS,
            },
        )

        assert response.status_code == 200, response.text
        events = _sse_events(response.text)
        names = [name for name, _ in events]
        assert "message_start" in names
        assert "content_block_delta" in names
        assert "message_stop" in names
        text = "".join(
            str(event["delta"].get("text") or "")
            for name, event in events
            if name == "content_block_delta"
        )
        assert "Hello" in text
        assert stub.requests == []


def test_messages_tools_round_trip(stub: Any, api: Any) -> None:
    tool_call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "Read", "arguments": '{"file_path":"README.md"}'},
    }
    stub.queue("deepseek", {"tool_calls": [tool_call], "finish_reason": "tool_calls"})
    with api.open() as client:
        response = _post(
            client,
            {
                "model": CLAUDE_MODEL,
                "max_tokens": 128,
                "tools": TOOLS,
                "tool_choice": {"type": "auto"},
                "messages": [{"role": "user", "content": "Read README.md"}],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["stop_reason"] == "tool_use"
        assert body["content"][-1] == {
            "type": "tool_use",
            "id": "call_1",
            "name": "Read",
            "input": {"file_path": "README.md"},
        }
        sent = stub.requests[-1]["body"]
        function = sent["tools"][0]["function"]
        assert function["name"] == "Read"
        assert function["parameters"]["properties"]["file_path"] == {"type": "string"}
        assert sent["tool_choice"] == "auto"

        stub.queue("deepseek", {"content": "The file is short."})
        follow = _post(
            client,
            {
                "model": CLAUDE_MODEL,
                "max_tokens": 128,
                "tools": TOOLS,
                "messages": [
                    {"role": "user", "content": "Read README.md"},
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "Reading"},
                            {
                                "type": "tool_use",
                                "id": "call_1",
                                "name": "Read",
                                "input": {"file_path": "README.md"},
                            },
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "call_1", "content": "Petros Token Pools"}
                        ],
                    },
                ],
            },
        )
        assert follow.status_code == 200, follow.text
        assert follow.json()["content"][0]["text"] == "The file is short."
        sent2 = stub.requests[-1]["body"]
        assert [message["role"] for message in sent2["messages"]] == [
            "user",
            "assistant",
            "tool",
        ]
        assistant = sent2["messages"][1]
        assert assistant["content"] == "Reading"
        assert assistant["tool_calls"][0]["id"] == "call_1"
        assert assistant["tool_calls"][0]["function"]["name"] == "Read"
        assert sent2["messages"][2] == {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": "Petros Token Pools",
        }


def test_messages_stream_text_events(stub: Any, api: Any) -> None:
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
            "/v1/messages",
            json={
                "model": CLAUDE_MODEL,
                "max_tokens": 64,
                "stream": True,
                "messages": [{"role": "user", "content": "say hi"}],
            },
            headers=AUTH,
        )
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        events = _sse_events(response.text)
        names = [name for name, _ in events]
        assert names[0] == "message_start"
        assert names[-1] == "message_stop"
        assert "content_block_start" in names and "content_block_stop" in names
        assert "message_delta" in names
        text = "".join(
            data["delta"]["text"]
            for name, data in events
            if name == "content_block_delta" and data["delta"]["type"] == "text_delta"
        )
        assert text == "Hello"
        delta_event = next(data for name, data in events if name == "message_delta")
        assert delta_event["delta"]["stop_reason"] == "end_turn"
        assert delta_event["usage"]["output_tokens"] == 2
        start = events[0][1]
        assert start["message"]["model"] == CLAUDE_MODEL
        assert start["message"]["role"] == "assistant"


def test_messages_stream_tool_use_events(stub: Any, api: Any) -> None:
    stub.queue(
        "deepseek",
        {
            "mode": "stream",
            "pieces": [],
            "finish_reason": "tool_calls",
            "tool_call_deltas": [
                {
                    "index": 0,
                    "id": "call_9",
                    "type": "function",
                    "function": {"name": "Bash", "arguments": ""},
                },
                {"index": 0, "function": {"arguments": '{"command":'}},
                {"index": 0, "function": {"arguments": '"ls"}'}},
            ],
        },
    )
    with api.open() as client:
        response = client.post(
            "/v1/messages",
            json={
                "model": CLAUDE_MODEL,
                "max_tokens": 64,
                "stream": True,
                "tools": TOOLS,
                "messages": [{"role": "user", "content": "list files"}],
            },
            headers=AUTH,
        )
        assert response.status_code == 200, response.text
        events = _sse_events(response.text)
        start = next(
            data
            for name, data in events
            if name == "content_block_start"
            and data["content_block"]["type"] == "tool_use"
        )
        assert start["content_block"]["id"] == "call_9"
        assert start["content_block"]["name"] == "Bash"
        partial = "".join(
            data["delta"]["partial_json"]
            for name, data in events
            if name == "content_block_delta"
            and data["delta"]["type"] == "input_json_delta"
        )
        assert json.loads(partial) == {"command": "ls"}
        delta_event = next(data for name, data in events if name == "message_delta")
        assert delta_event["delta"]["stop_reason"] == "tool_use"


def test_messages_accepts_x_api_key_in_strict_mode(stub: Any, api: Any) -> None:
    with api.open(PETROS_ALLOW_ANONYMOUS="false") as client:
        missing = client.post(
            "/v1/messages",
            json={
                "model": CLAUDE_MODEL,
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "say hi"}],
            },
        )
        assert missing.status_code == 401
        error = missing.json()
        assert error["type"] == "error"
        assert error["error"]["type"] == "authentication_error"
        stub.queue("deepseek", {"content": "ok"})
        allowed = client.post(
            "/v1/messages",
            json={
                "model": CLAUDE_MODEL,
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "say hi"}],
            },
            headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01"},
        )
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["content"][0]["text"] == "ok"


def test_messages_validation_and_count_tokens(stub: Any, api: Any) -> None:
    with api.open() as client:
        bad = _post(client, {"model": CLAUDE_MODEL, "max_tokens": 16, "messages": []})
        assert bad.status_code == 400
        error = bad.json()
        assert error["type"] == "error"
        assert error["error"]["type"] == "invalid_request_error"
        counted = client.post(
            "/v1/messages/count_tokens",
            json={
                "model": CLAUDE_MODEL,
                "messages": [{"role": "user", "content": "hello world"}],
            },
            headers=AUTH,
        )
        assert counted.status_code == 200
        body = counted.json()
        assert isinstance(body["input_tokens"], int) and body["input_tokens"] > 0
