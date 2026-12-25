"""OpenAI tool-calling passthrough: tools, tool_calls and tool result messages."""

from __future__ import annotations

import json
from typing import Any

from conftest import AUTH

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write a text file",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    }
]
TOOL_CALLS = [
    {
        "id": "call_1",
        "type": "function",
        "function": {
            "name": "write_file",
            "arguments": '{"path":"x.txt","content":"ok"}',
        },
    }
]


def _chat(client: Any, **overrides: Any) -> Any:
    payload: dict[str, Any] = {
        "model": "deepseek-flash",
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


def test_tool_definitions_tool_calls_and_tool_result_pass_through(stub: Any, api: Any) -> None:
    with api.open(PETROS_PROVIDER_ORDER="deepseek") as client:
        stub.queue("deepseek", {"tool_calls": TOOL_CALLS, "finish_reason": "tool_calls"})
        response = _chat(client, model="deepseek-flash", tools=TOOLS, tool_choice="auto")
        assert response.status_code == 200, response.text
        body = response.json()
        choice = body["choices"][0]
        assert choice["finish_reason"] == "tool_calls"
        assert choice["message"]["content"] == ""
        assert choice["message"]["tool_calls"] == TOOL_CALLS
        sent = stub.requests[-1]
        assert sent["body"]["tools"] == TOOLS
        assert sent["body"]["tool_choice"] == "auto"
        assert sent["body"]["messages"] == [{"role": "user", "content": "hi"}]

        stub.queue("deepseek", {"content": "File written", "finish_reason": "stop"})
        follow = _chat(
            client,
            model="deepseek-flash",
            tools=TOOLS,
            tool_choice="auto",
            messages=[
                {"role": "user", "content": "create the file"},
                {"role": "assistant", "content": "", "tool_calls": TOOL_CALLS},
                {"role": "tool", "tool_call_id": "call_1", "content": "written"},
            ],
        )
        assert follow.status_code == 200, follow.text
        assert follow.json()["choices"][0]["message"]["content"] == "File written"
        sent = stub.requests[-1]
        assert sent["body"]["messages"] == [
            {"role": "user", "content": "create the file"},
            {"role": "assistant", "content": "", "tool_calls": TOOL_CALLS},
            {"role": "tool", "content": "written", "tool_call_id": "call_1"},
        ]
        assert sent["body"]["tools"] == TOOLS


def test_tool_call_deltas_are_streamed(stub: Any, api: Any) -> None:
    deltas = [
        {
            "index": 0,
            "id": "call_1",
            "type": "function",
            "function": {"name": "write_file", "arguments": '{"path":'},
        },
        {"index": 0, "function": {"arguments": '"x.txt"}'}},
    ]
    with api.open(PETROS_PROVIDER_ORDER="deepseek") as client:
        stub.queue(
            "deepseek",
            {
                "pieces": [],
                "tool_call_deltas": deltas,
                "finish_reason": "tool_calls",
            },
        )
        response = _chat(
            client,
            model="deepseek-flash",
            stream=True,
            tools=TOOLS,
            tool_choice="auto",
        )
        assert response.status_code == 200, response.text
        events, done = _sse_events(response.text)
        assert done is True
        tool_events: list[Any] = []
        finish_reasons: list[str] = []
        for event in events:
            assert not event.get("error"), event
            choices = event.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            delta = choice.get("delta") or {}
            if "tool_calls" in delta:
                tool_events.append(delta["tool_calls"])
            if choice.get("finish_reason"):
                finish_reasons.append(str(choice["finish_reason"]))
        assert tool_events == [[delta] for delta in deltas]
        assert "tool_calls" in finish_reasons
        sent = stub.requests[-1]
        assert sent["body"]["tools"] == TOOLS
        assert sent["body"]["tool_choice"] == "auto"
        assert sent["body"]["stream"] is True


def test_tool_input_validation(stub: Any, api: Any) -> None:
    with api.open(PETROS_PROVIDER_ORDER="deepseek") as client:
        bad_tools = _chat(client, model="deepseek-flash", tools="not-a-list")
        assert bad_tools.status_code == 400, bad_tools.text
        assert bad_tools.json()["error"]["param"] == "tools"

        missing_id = _chat(
            client,
            model="deepseek-flash",
            messages=[{"role": "tool", "content": "result"}],
        )
        assert missing_id.status_code == 400, missing_id.text
        assert missing_id.json()["error"]["param"] == "messages[0].tool_call_id"
        assert not stub.requests
