"""Local stub upstream used only by the offline tests.

It listens on 127.0.0.1 (real HTTP sockets, no external network) and answers
like every provider protocol the pool speaks: OpenAI-compatible chat
completions under a per-provider path prefix (nvidia, deepseek, gemini,
openrouter, pollinations, pollinations_gateway, freegateway), the DuckDuckGo
x-vqd handshake and chat stream, the AIFreeForever question endpoint and the
AI Horde async submit + status poll. Each
test queues the exact response it wants; nothing here is a live provider
claim — the live tests are scripts/live_acceptance.py.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

OPENAI_PROVIDERS = (
    "nvidia",
    "deepseek",
    "gemini",
    "openrouter",
    "pollinations",
    "pollinations_gateway",
    "freegateway",
    "freecode",
    "kilo",
)
KNOWN_PROVIDERS = OPENAI_PROVIDERS + ("duckduckgo", "aifreeforever", "aihorde", "router")


class StubState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: List[Dict[str, Any]] = []
        self.plans: Dict[str, List[Dict[str, Any]]] = {}
        self.default: Dict[str, Dict[str, Any]] = {}

    def queue(self, provider: str, *steps: Dict[str, Any]) -> None:
        with self.lock:
            self.plans.setdefault(provider, []).extend(dict(step) for step in steps)

    def next_step(self, provider: str) -> Dict[str, Any]:
        with self.lock:
            queue = self.plans.get(provider) or []
            if queue:
                return queue.pop(0)
            return dict(self.default.get(provider) or {"mode": "ok"})

    def record(
        self,
        provider: str,
        path: str,
        headers: Dict[str, str],
        body: Any,
        method: str = "POST",
    ) -> None:
        with self.lock:
            self.requests.append(
                {
                    "provider": provider,
                    "method": method,
                    "path": path,
                    "authorization": headers.get("authorization", ""),
                    "headers": dict(headers),
                    "body": body,
                }
            )

    def providers_requested(self) -> List[str]:
        with self.lock:
            return [item["provider"] for item in self.requests]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:  # keep test output clean
        return

    @property
    def state(self) -> StubState:
        return self.server.state  # type: ignore[attr-defined]

    def _send_json(
        self,
        status: int,
        body: Dict[str, Any],
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def _send_text(self, status: int, text: str, content_type: str) -> None:
        payload = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _provider_of(self, path: str) -> str:
        segment = path.strip("/").split("/")[0]
        return segment if segment in KNOWN_PROVIDERS else "unknown"

    def _headers(self) -> Dict[str, str]:
        return {k.lower(): v for k, v in self.headers.items()}

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        provider = self._provider_of(parsed.path)
        headers = self._headers()
        if provider == "duckduckgo":
            if parsed.path.rstrip("/").endswith("/duckchat/v1/status"):
                self.state.record("duckduckgo", parsed.path, headers, {}, method="GET")
                step = self.state.next_step("duckduckgo")
                mode = str(step.get("status_mode") or "header")
                if mode == "error":
                    self._send_json(500, {"error": {"message": "status failed"}})
                    return
                if mode == "json":
                    self._send_json(200, {"vqd": str(step.get("vqd") or "vqd-stub-json")})
                    return
                self._send_json(
                    200,
                    {},
                    headers={"x-vqd-4": str(step.get("vqd") or "vqd-stub-1")},
                )
                return
            # The HTML search page fallback token.
            self.state.record("duckduckgo", parsed.path, headers, parse_qs(parsed.query), method="GET")
            self._send_text(200, '<html><body><script>vqd="vqd-stub-html"</script></body></html>', "text/html")
            return
        if provider == "aihorde" and "/generate/text/status/" in parsed.path:
            self.state.record("aihorde", parsed.path, headers, {}, method="GET")
            step = self.state.next_step("aihorde")
            mode = str(step.get("mode") or "ok")
            if mode == "error":
                self._send_json(
                    int(step.get("status", 500)),
                    {"error": {"message": str(step.get("message") or "aihorde status failure")}},
                )
                return
            if step.get("faulted"):
                self._send_json(
                    200,
                    {
                        "done": True,
                        "faulted": True,
                        "message": str(step.get("message") or "aihorde generation faulted"),
                    },
                )
                return
            self._send_json(
                200,
                {
                    "done": True,
                    "faulted": False,
                    "generations": [
                        {"text": str(step.get("content") or "stub-aihorde answer")}
                    ],
                },
            )
            return
        self.state.record(provider, parsed.path, headers, {}, method="GET")
        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        provider = self._provider_of(parsed.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            body = {}
        headers = self._headers()
        self.state.record(provider, parsed.path, headers, body)
        step = self.state.next_step(provider)
        if provider == "duckduckgo" and parsed.path.rstrip("/").endswith("/duckchat/v1/chat"):
            self._duckduckgo_chat(step, headers)
            return
        if provider == "aifreeforever" and parsed.path.endswith("/api/generate-ai-answer-openrouter"):
            self._aifree_chat(step, body)
            return
        if provider == "aihorde" and parsed.path.endswith("/generate/text/async"):
            self._aihorde_async(step)
            return
        mode = str(step.get("mode") or "ok")
        if mode == "timeout":
            time.sleep(float(step.get("sleep", 2.0)))
            mode = "ok"
        if mode == "error":
            status = int(step.get("status", 500))
            error_body = step.get("body") or {
                "error": {"message": str(step.get("message") or "upstream failure")}
            }
            extra: Dict[str, str] = {}
            if step.get("retry_after") is not None:
                extra["Retry-After"] = str(step["retry_after"])
            self._send_json(status, error_body, headers=extra)
            return
        if mode == "stream" or body.get("stream"):
            self._send_stream(provider, body, step)
            return
        messages = body.get("messages") if isinstance(body.get("messages"), list) else []
        prompt = ""
        for item in reversed(messages):
            if isinstance(item, dict) and item.get("role") == "user":
                prompt = str(item.get("content") or "")
                break
        content = step.get("content")
        tool_calls = step.get("tool_calls")
        if content is None:
            content = "" if tool_calls else f"stub-{provider}: {prompt}"
        usage = step.get("usage") or {
            "prompt_tokens": 12,
            "completion_tokens": 5,
            "total_tokens": 17,
            "prompt_tokens_details": {"cached_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": 0},
        }
        message: Dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls is not None:
            message["tool_calls"] = tool_calls
        if step.get("reasoning_content"):
            message["reasoning_content"] = step["reasoning_content"]
        self._send_json(
            200,
            {
                "id": "chatcmpl-stub",
                "object": "chat.completion",
                "model": body.get("model"),
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": str(step.get("finish_reason") or "stop"),
                    }
                ],
                "usage": usage,
            },
        )

    def _aihorde_async(self, step: Dict[str, Any]) -> None:
        mode = str(step.get("mode") or "ok")
        if mode == "error":
            status = int(step.get("status", 500))
            self._send_json(
                status,
                {"error": {"message": str(step.get("message") or "aihorde failure")}},
            )
            return
        self._send_json(202, {"id": str(step.get("job_id") or "job-stub-1")})

    def _duckduckgo_chat(self, step: Dict[str, Any], headers: Dict[str, str]) -> None:
        mode = str(step.get("mode") or "ok")
        if mode == "error":
            status = int(step.get("status", 500))
            self._send_json(
                status,
                {"error": {"message": str(step.get("message") or "duckduckgo failure")}},
            )
            return
        if not headers.get("x-vqd-4"):
            self._send_json(400, {"error": {"message": "missing x-vqd-4"}})
            return
        pieces = step.get("pieces") or ["duck-", "answer"]
        lines = ["data: " + json.dumps({"message": piece}) + "\n\n" for piece in pieces]
        if step.get("action_error"):
            lines.append(
                "data: " + json.dumps({"action": "error", "type": str(step["action_error"])}) + "\n\n"
            )
        else:
            lines.append("data: [DONE]\n\n")
        self._send_text(200, "".join(lines), "text/event-stream")

    def _aifree_chat(self, step: Dict[str, Any], body: Dict[str, Any]) -> None:
        mode = str(step.get("mode") or "ok")
        if mode == "error":
            status = int(step.get("status", 500))
            self._send_json(status, {"error": str(step.get("message") or "aifree failure")})
            return
        content = step.get("content")
        if content is None:
            question = str((body.get("question") or "")).strip()
            content = f"stub-aifreeforever: {question}" if question else "stub-aifreeforever"
        if mode == "json":
            self._send_json(200, {"answer": content})
            return
        if mode == "answer_error":
            self._send_json(200, {"error": str(step.get("message") or "site refused")})
            return
        pieces = step.get("pieces") or [str(content)]
        lines = ["data: " + json.dumps({"token": piece}) + "\n\n" for piece in pieces]
        lines.append("data: [DONE]\n\n")
        self._send_text(200, "".join(lines), "text/event-stream")

    def _send_stream(self, provider: str, body: Dict[str, Any], step: Dict[str, Any]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def write(payload: Dict[str, Any]) -> None:
            self.wfile.write(("data: " + json.dumps(payload) + "\n\n").encode("utf-8"))
            self.wfile.flush()

        base = {
            "id": "chatcmpl-stub",
            "object": "chat.completion.chunk",
            "created": 1766000000,
            "model": body.get("model"),
        }
        pieces = step.get("pieces")
        if not isinstance(pieces, list):
            pieces = ["Hel", "lo"]
        for piece in pieces:
            write(
                {
                    **base,
                    "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
                }
            )
        for tool_call in step.get("tool_call_deltas") or []:
            write(
                {
                    **base,
                    "choices": [
                        {"index": 0, "delta": {"tool_calls": [tool_call]}, "finish_reason": None}
                    ],
                }
            )
        if step.get("stream_error"):
            write({"error": {"message": str(step["stream_error"])}})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        write(
            {
                **base,
                "choices": [
                    {
                        "index": 0,
                        "delta": {},
                        "finish_reason": str(step.get("finish_reason") or "stop"),
                    }
                ],
            }
        )
        include_usage = bool(
            (body.get("stream_options") or {}).get("include_usage") or step.get("usage")
        )
        if include_usage:
            usage = step.get("usage") or {
                "prompt_tokens": 8,
                "completion_tokens": 2,
                "total_tokens": 10,
            }
            write({**base, "choices": [], "usage": usage})
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class StubUpstream:
    def __init__(self) -> None:
        self.state = StubState()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.state = self.state  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[0], self.server.server_address[1]
        self.url = f"http://{host}:{port}"
        self.nvidia_base = self.url + "/nvidia"
        self.deepseek_base = self.url + "/deepseek"
        self.gemini_base = self.url + "/gemini"
        self.openrouter_base = self.url + "/openrouter"
        self.pollinations_base = self.url + "/pollinations"
        self.pollinations_gateway_base = self.url + "/pollinations_gateway"
        self.duckduckgo_base = self.url + "/duckduckgo"
        self.aifree_base = self.url + "/aifreeforever"
        self.aihorde_base = self.url + "/aihorde"
        self.router_base = self.url + "/router"
        self.freegateway_base = self.url + "/freegateway"
        self.freecode_base = self.url + "/freecode"
        self.kilo_base = self.url + "/kilo"

    @property
    def requests(self) -> List[Dict[str, Any]]:
        return self.state.requests

    def queue(self, provider: str, *steps: Dict[str, Any]) -> None:
        self.state.queue(provider, *steps)

    def providers_requested(self) -> List[str]:
        return self.state.providers_requested()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
