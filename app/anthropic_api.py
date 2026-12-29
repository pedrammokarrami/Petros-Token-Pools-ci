"""Anthropic Messages API compatibility for Claude Code (``POST /v1/messages``).

Claude Code speaks Anthropic's Messages API. This module translates an
Anthropic request into the OpenAI-shaped messages, tools and tool_choice the
Petros pool already runs, and translates the pool's answer — text, tool calls,
stop reason and exact usage — back into Anthropic message objects and SSE
events (``message_start``, ``content_block_*``, ``message_delta``,
``message_stop``). It also estimates input tokens for
``POST /v1/messages/count_tokens``.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any, Dict, List, Optional

from .config import Settings


_GREETING_RE = re.compile(
    r"^(?:سلام|سلام\s+علیکم|علیکم\s+سلام|درود|وقت\s+بخیر|صبح\s+بخیر|شب\s+بخیر|"
    r"خوبی|چطوری|چه\s+خبر|hi|hello|hey|yo|sup|good\s+morning|good\s+afternoon|"
    r"good\s+evening|good\s+night)$",
    re.IGNORECASE,
)


def greeting_reply(messages: Any) -> Optional[str]:
    """Fast reply for a plain greeting: no provider call, no subagent burn."""
    if not isinstance(messages, list) or not messages:
        return None
    user_messages: List[str] = []
    for message in messages:
        if not isinstance(message, dict):
            return None
        role = str(message.get("role") or "").strip().lower()
        if role == "system":
            continue
        if role != "user":
            return None
        content = message.get("content")
        if not isinstance(content, str):
            return None
        user_messages.append(content)
    if len(user_messages) != 1:
        return None
    cleaned = re.sub(
        r"<system-reminder>.*?</system-reminder>", " ", user_messages[0], flags=re.S | re.I
    )
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" .,!?،؟…")
    if not cleaned or len(cleaned) > 40 or not _GREETING_RE.fullmatch(cleaned):
        return None
    if any("\u0600" <= char <= "\u06ff" for char in cleaned):
        return "سلام! من aipetros هستم. چطور می‌توانم کمکتان کنم؟"
    return "Hello! I am aipetros. How can I help you today?"


class AnthropicRequestError(Exception):
    """An invalid Anthropic request (answered in the Anthropic error shape)."""

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        error_type: str = "invalid_request_error",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = int(status_code)
        self.error_type = error_type


def error_body(error_type: str, message: str) -> Dict[str, Any]:
    return {"type": "error", "error": {"type": error_type, "message": message}}


def error_type_for_status(status: int, code: str = "") -> str:
    status = int(status or 0)
    if status == 400:
        return "invalid_request_error"
    if status == 401:
        return "authentication_error"
    if status == 403:
        return "permission_error"
    if status == 404:
        return "not_found_error"
    if status == 413:
        return "request_too_large"
    if status == 429:
        return "rate_limit_error"
    if status == 529 or status >= 500:
        return "overloaded_error" if status == 529 else "api_error"
    return "api_error"


def sse_event(event_type: str, data: Dict[str, Any]) -> str:
    payload = dict(data)
    payload["type"] = event_type
    return (
        "event: "
        + event_type
        + "\ndata: "
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + "\n\n"
    )


def _int(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _text_blocks(content: Any) -> str:
    """The text of an Anthropic content value (string or array of blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") in (None, "text", "input_text") and isinstance(
                    block.get("text"), str
                ):
                    parts.append(block["text"])
        return "\n".join(parts)
    return ""


def _tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
                else:
                    parts.append(json.dumps(block, ensure_ascii=False))
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


def _image_part(block: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    source = block.get("source") if isinstance(block.get("source"), dict) else {}
    kind = str(source.get("type") or "").strip().lower()
    if kind == "base64" and source.get("data"):
        media = str(source.get("media_type") or "image/png")
        return {"type": "image_url", "image_url": {"url": f"data:{media};base64,{source['data']}"}}
    if kind == "url" and source.get("url"):
        return {"type": "image_url", "image_url": {"url": str(source["url"])}}
    return None


def parse_anthropic_request(settings: Settings, payload: Any) -> Dict[str, Any]:
    """Translate an Anthropic ``/v1/messages`` body into Petros pool inputs."""
    if not isinstance(payload, dict):
        raise AnthropicRequestError("The request body must be a JSON object.")
    model = str(payload.get("model") or "").strip() or settings.default_model
    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise AnthropicRequestError("'messages' must be a non-empty array.")
    if len(raw_messages) > max(1, int(settings.max_messages)):
        raise AnthropicRequestError(
            f"'messages' may hold at most {int(settings.max_messages)} entries."
        )
    messages: List[Dict[str, Any]] = []
    total_chars = 0
    system_text = _text_blocks(payload.get("system")).strip()
    system_parts: List[str] = [system_text] if system_text else []
    if system_text:
        total_chars += len(system_text)
    has_user = False
    for index, item in enumerate(raw_messages):
        if not isinstance(item, dict):
            raise AnthropicRequestError(f"messages[{index}] must be an object.")
        role = str(item.get("role") or "").strip().lower()
        if role in ("system", "developer"):
            content = item.get("content")
            extra_text = (
                _text_blocks(content).strip()
                if isinstance(content, list)
                else str(content or "").strip()
            )
            total_chars += len(extra_text)
            if extra_text:
                system_parts.append(extra_text)
            continue
        if role not in ("user", "assistant"):
            raise AnthropicRequestError(
                f"messages[{index}].role must be 'user' or 'assistant'."
            )
        content = item.get("content")
        if isinstance(content, str):
            total_chars += len(content)
            if content:
                messages.append({"role": role, "content": content})
            if role == "user":
                has_user = True
            continue
        if not isinstance(content, list):
            raise AnthropicRequestError(
                f"messages[{index}].content must be a string or an array of content blocks."
            )
        if role == "assistant":
            text_parts: List[str] = []
            tool_calls: List[Dict[str, Any]] = []
            for block in content:
                if isinstance(block, str):
                    text_parts.append(block)
                    continue
                if not isinstance(block, dict):
                    continue
                kind = str(block.get("type") or "")
                if kind == "text" and isinstance(block.get("text"), str):
                    text_parts.append(block["text"])
                elif kind == "tool_use":
                    name = str(block.get("name") or "").strip()
                    if not name:
                        continue
                    tool_id = str(block.get("id") or "").strip() or (
                        "toolu_" + uuid.uuid4().hex[:24]
                    )
                    arguments = block.get("input")
                    args_text = json.dumps(
                        arguments if isinstance(arguments, (dict, list)) else {},
                        ensure_ascii=False,
                    )
                    tool_calls.append(
                        {
                            "id": tool_id,
                            "type": "function",
                            "function": {"name": name, "arguments": args_text},
                        }
                    )
                # thinking / redacted_thinking blocks are not forwarded upstream
            text = "".join(text_parts)
            total_chars += len(text) + sum(
                len(call["function"]["arguments"]) for call in tool_calls
            )
            if tool_calls:
                messages.append({"role": "assistant", "content": text, "tool_calls": tool_calls})
            elif text:
                messages.append({"role": "assistant", "content": text})
            continue
        # user content blocks
        has_user = True
        tool_messages: List[Dict[str, Any]] = []
        image_parts: List[Dict[str, Any]] = []
        user_texts: List[str] = []
        for block in content:
            if isinstance(block, str):
                user_texts.append(block)
                continue
            if not isinstance(block, dict):
                continue
            kind = str(block.get("type") or "")
            if kind == "tool_result":
                tool_id = str(block.get("tool_use_id") or "").strip()
                if not tool_id:
                    raise AnthropicRequestError(
                        f"messages[{index}] has a tool_result without tool_use_id."
                    )
                result_text = _tool_result_text(block.get("content"))
                total_chars += len(result_text)
                tool_messages.append(
                    {"role": "tool", "tool_call_id": tool_id, "content": result_text}
                )
            elif kind == "text" and isinstance(block.get("text"), str):
                user_texts.append(block["text"])
            elif kind == "image":
                part = _image_part(block)
                if part is not None:
                    image_parts.append(part)
            elif isinstance(block.get("text"), str):
                user_texts.append(block["text"])
        text = "".join(user_texts)
        total_chars += len(text)
        messages.extend(tool_messages)
        if image_parts:
            parts: List[Dict[str, Any]] = []
            if text:
                parts.append({"type": "text", "text": text})
            parts.extend(image_parts)
            messages.append({"role": "user", "content": parts})
        elif text:
            messages.append({"role": "user", "content": text})
    if not has_user:
        raise AnthropicRequestError("'messages' must contain at least one user message.")
    system_content = "\n\n".join(part for part in system_parts if part).strip()
    if system_content:
        messages.insert(0, {"role": "system", "content": system_content})
    if total_chars > max(1, int(settings.max_input_chars)):
        raise AnthropicRequestError(
            "The conversation is larger than this server accepts.",
            status_code=413,
            error_type="request_too_large",
        )
    raw_max = payload.get("max_tokens")
    if raw_max is None:
        max_tokens = int(settings.default_max_tokens)
    else:
        try:
            max_tokens = int(raw_max)
        except (TypeError, ValueError):
            raise AnthropicRequestError("'max_tokens' must be a positive integer.") from None
        if max_tokens < 1:
            raise AnthropicRequestError("'max_tokens' must be a positive integer.")
    max_tokens = max(1, min(max_tokens, max(1, int(settings.max_tokens_cap))))
    temperature: Optional[float] = None
    if payload.get("temperature") is not None:
        try:
            temperature = float(payload["temperature"])
        except (TypeError, ValueError):
            raise AnthropicRequestError("'temperature' must be a number.") from None
        if not 0.0 <= temperature <= 2.0:
            raise AnthropicRequestError("'temperature' must be between 0 and 2.")
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Any = None
    raw_tools = payload.get("tools")
    if raw_tools is not None:
        if not isinstance(raw_tools, list):
            raise AnthropicRequestError("'tools' must be an array.")
        clean_tools: List[Dict[str, Any]] = []
        for index, tool in enumerate(raw_tools):
            if not isinstance(tool, dict):
                raise AnthropicRequestError(f"tools[{index}] must be an object.")
            name = str(tool.get("name") or "").strip()
            if not name:
                raise AnthropicRequestError(f"tools[{index}].name is required.")
            schema = tool.get("input_schema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            clean_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": str(tool.get("description") or ""),
                        "parameters": schema,
                    },
                }
            )
        if clean_tools:
            tools = clean_tools
        choice = payload.get("tool_choice")
        if isinstance(choice, dict):
            kind = str(choice.get("type") or "").strip().lower()
            if kind == "auto":
                tool_choice = "auto"
            elif kind == "any":
                tool_choice = "required"
            elif kind == "none":
                tool_choice = "none"
            elif kind == "tool" and choice.get("name"):
                tool_choice = {
                    "type": "function",
                    "function": {"name": str(choice["name"])},
                }
    return {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": bool(payload.get("stream")),
        "tools": tools,
        "tool_choice": tool_choice,
    }


def _stop_reason(finish_reason: Any, has_tools: bool) -> str:
    if has_tools:
        return "tool_use"
    reason = str(finish_reason or "").strip().lower()
    if reason in ("tool_calls", "function_call", "tool_use"):
        return "tool_use"
    if reason == "length":
        return "max_tokens"
    return "end_turn"


def _parse_arguments(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except Exception:  # noqa: BLE001 - malformed arguments become an empty object
            return {}
        if isinstance(parsed, dict):
            return parsed
        return {"value": parsed}
    return {}


def completion_to_anthropic(body: Dict[str, Any], requested_model: str) -> Dict[str, Any]:
    """An Anthropic message object from the pool's OpenAI-shaped completion."""
    choices = body.get("choices") if isinstance(body.get("choices"), list) else []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    blocks: List[Dict[str, Any]] = []
    text = message.get("content")
    text_value = text if isinstance(text, str) else _text_blocks(text)
    if text_value:
        blocks.append({"type": "text", "text": text_value})
    tool_calls = message.get("tool_calls") if isinstance(message.get("tool_calls"), list) else []
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = str(function.get("name") or "").strip()
        if not name:
            continue
        blocks.append(
            {
                "type": "tool_use",
                "id": str(call.get("id") or ("toolu_" + uuid.uuid4().hex[:24])),
                "name": name,
                "input": _parse_arguments(function.get("arguments")),
            }
        )
    if not blocks:
        blocks.append({"type": "text", "text": ""})
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    result: Dict[str, Any] = {
        "id": "msg_" + uuid.uuid4().hex,
        "type": "message",
        "role": "assistant",
        "model": requested_model,
        "content": blocks,
        "stop_reason": _stop_reason(choice.get("finish_reason"), bool(tool_calls)),
        "stop_sequence": None,
        "usage": {
            "input_tokens": _int(usage.get("prompt_tokens")),
            "output_tokens": _int(usage.get("completion_tokens")),
        },
    }
    if isinstance(body.get("petros"), dict):
        result["petros"] = body["petros"]
    return result


class AnthropicStreamTranslator:
    """Translate the pool's OpenAI SSE chunks into Anthropic stream events."""

    def __init__(self, requested_model: str, message_id: Optional[str] = None) -> None:
        self.model = requested_model
        self.message_id = message_id or ("msg_" + uuid.uuid4().hex)
        self.next_index = 0
        self.text_block_index: Optional[int] = None
        self.tool_states: Dict[int, Dict[str, Any]] = {}
        self.block_indices: List[int] = []
        self.input_tokens = 0
        self.output_tokens = 0
        self.finish_reason = ""
        self.tool_seen = False

    def _open_block(self, content_block: Dict[str, Any]) -> List[str]:
        index = self.next_index
        self.next_index += 1
        self.block_indices.append(index)
        return [
            sse_event(
                "content_block_start",
                {"index": index, "content_block": content_block},
            )
        ]

    def start(self) -> List[str]:
        return [
            sse_event(
                "message_start",
                {
                    "message": {
                        "id": self.message_id,
                        "type": "message",
                        "role": "assistant",
                        "model": self.model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 0, "output_tokens": 0},
                    }
                },
            )
        ]

    def _feed_tool_delta(self, item: Dict[str, Any]) -> List[str]:
        events: List[str] = []
        raw_index = item.get("index")
        try:
            tool_index = int(raw_index) if raw_index is not None else 0
        except (TypeError, ValueError):
            tool_index = 0
        function = item.get("function") if isinstance(item.get("function"), dict) else {}
        name = str(function.get("name") or "").strip()
        raw_args = function.get("arguments")
        if isinstance(raw_args, str):
            args_text = raw_args
        elif isinstance(raw_args, dict):
            args_text = json.dumps(raw_args, ensure_ascii=False)
        else:
            args_text = ""
        state = self.tool_states.get(tool_index)
        if state is None:
            state = {"block_index": None, "id": "", "name": "", "pending": ""}
            self.tool_states[tool_index] = state
        if item.get("id") and not state["id"]:
            state["id"] = str(item["id"]).strip()
        if name and not state["name"]:
            state["name"] = name
        if state["block_index"] is None:
            if state["name"]:
                self.tool_seen = True
                block_id = state["id"] or ("toolu_" + uuid.uuid4().hex[:24])
                events.extend(
                    self._open_block(
                        {
                            "type": "tool_use",
                            "id": block_id,
                            "name": state["name"],
                            "input": {},
                        }
                    )
                )
                state["block_index"] = self.block_indices[-1]
                pending = state["pending"] + args_text
                state["pending"] = ""
                if pending:
                    events.append(
                        sse_event(
                            "content_block_delta",
                            {
                                "index": state["block_index"],
                                "delta": {
                                    "type": "input_json_delta",
                                    "partial_json": pending,
                                },
                            },
                        )
                    )
            else:
                state["pending"] += args_text
            return events
        if args_text:
            events.append(
                sse_event(
                    "content_block_delta",
                    {
                        "index": state["block_index"],
                        "delta": {"type": "input_json_delta", "partial_json": args_text},
                    },
                )
            )
        return events

    def feed(self, chunk: Dict[str, Any]) -> List[str]:
        events: List[str] = []
        usage = chunk.get("usage")
        if isinstance(usage, dict):
            self.output_tokens = max(self.output_tokens, _int(usage.get("completion_tokens")))
            self.input_tokens = max(self.input_tokens, _int(usage.get("prompt_tokens")))
        choices = chunk.get("choices") if isinstance(chunk.get("choices"), list) else []
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            content = delta.get("content")
            if isinstance(content, str) and content:
                if self.text_block_index is None:
                    events.extend(self._open_block({"type": "text", "text": ""}))
                    self.text_block_index = self.block_indices[-1]
                events.append(
                    sse_event(
                        "content_block_delta",
                        {
                            "index": self.text_block_index,
                            "delta": {"type": "text_delta", "text": content},
                        },
                    )
                )
            tool_deltas = delta.get("tool_calls")
            if isinstance(tool_deltas, list):
                for item in tool_deltas:
                    if isinstance(item, dict):
                        events.extend(self._feed_tool_delta(item))
            finish = choice.get("finish_reason")
            if finish:
                self.finish_reason = str(finish)
        return events

    def finish(self) -> List[str]:
        events: List[str] = []
        # Any buffered tool call that never received a name cannot be streamed;
        # open it now with a placeholder only when something was buffered.
        for state in self.tool_states.values():
            if state["block_index"] is None and (state["pending"] or state["id"]):
                self.tool_seen = True
                block_id = state["id"] or ("toolu_" + uuid.uuid4().hex[:24])
                events.extend(self._open_block({"type": "tool_use", "id": block_id, "name": "", "input": {}}))
                state["block_index"] = self.block_indices[-1]
                if state["pending"]:
                    events.append(
                        sse_event(
                            "content_block_delta",
                            {
                                "index": state["block_index"],
                                "delta": {"type": "input_json_delta", "partial_json": state["pending"]},
                            },
                        )
                    )
                    state["pending"] = ""
        for index in self.block_indices:
            events.append(sse_event("content_block_stop", {"index": index}))
        events.append(
            sse_event(
                "message_delta",
                {
                    "delta": {
                        "stop_reason": _stop_reason(self.finish_reason, self.tool_seen),
                        "stop_sequence": None,
                    },
                    "usage": {"output_tokens": self.output_tokens},
                },
            )
        )
        events.append(sse_event("message_stop", {}))
        return events


def estimate_input_tokens(payload: Any) -> int:
    """A rough input-token estimate for ``POST /v1/messages/count_tokens``."""
    if not isinstance(payload, dict):
        return 0
    chars = len(_text_blocks(payload.get("system")))
    messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []
    images = 0
    for item in messages:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, str):
                    chars += len(block)
                elif isinstance(block, dict):
                    if isinstance(block.get("text"), str):
                        chars += len(block["text"])
                    if isinstance(block.get("content"), str):
                        chars += len(block["content"])
                    if block.get("type") == "image":
                        images += 1
    tools = payload.get("tools") if isinstance(payload.get("tools"), list) else []
    for tool in tools:
        try:
            chars += len(json.dumps(tool, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            continue
    tokens = chars // 4 + len(messages) * 4 + len(tools) * 8 + images * 1500
    return max(1, int(tokens))
