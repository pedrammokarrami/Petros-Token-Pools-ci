"""Local OpenAI-compatible upstream used only by the offline tests.

It listens on 127.0.0.1 (real HTTP sockets, no external network) and answers
like an OpenAI-compatible chat-completions provider for the ``nvidia`` and
``deepseek`` base paths. Each test queues the exact response it wants; nothing
here is a live provider claim — the live tests are tests/test_live_providers.py.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List


class StubState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: List[Dict[str, Any]] = []
        self.plans: Dict[str, List[Dict[str, Any]]] = {"nvidia": [], "deepseek": []}
        self.default: Dict[str, Dict[str, Any]] = {
            "nvidia": {"mode": "ok"},
            "deepseek": {"mode": "ok"},
        }

    def queue(self, provider: str, *steps: Dict[str, Any]) -> None:
        with self.lock:
            self.plans.setdefault(provider, []).extend(dict(step) for step in steps)

    def next_step(self, provider: str) -> Dict[str, Any]:
        with self.lock:
            queue = self.plans.get(provider) or []
            if queue:
                return queue.pop(0)
            return dict(self.default.get(provider) or {"mode": "ok"})

    def record(self, provider: str, path: str, headers: Dict[str, str], body: Any) -> None:
        with self.lock:
            self.requests.append(
                {
                    "provider": provider,
                    "path": path,
                    "authorization": headers.get("authorization", ""),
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

    def _send_json(self, status: int, body: Dict[str, Any]) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:  # noqa: N802
        provider = "nvidia" if self.path.startswith("/nvidia") else (
            "deepseek" if self.path.startswith("/deepseek") else "unknown"
        )
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            body = {}
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.state.record(provider, self.path, headers, body)
        step = self.state.next_step(provider)
        mode = str(step.get("mode") or "ok")
        if mode == "timeout":
            time.sleep(float(step.get("sleep", 2.0)))
            mode = "ok"
        if mode == "error":
            status = int(step.get("status", 500))
            error_body = step.get("body") or {
                "error": {"message": str(step.get("message") or "upstream failure")}
            }
            self._send_json(status, error_body)
            return
        if not isinstance(body, dict):
            body = {}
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
        if content is None:
            content = f"stub-{provider}: {prompt}"
        usage = step.get("usage") or {
            "prompt_tokens": 12,
            "completion_tokens": 5,
            "total_tokens": 17,
            "prompt_tokens_details": {"cached_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": 0},
        }
        message: Dict[str, Any] = {"role": "assistant", "content": content}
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
        pieces = step.get("pieces") or ["Hel", "lo"]
        for piece in pieces:
            write(
                {
                    **base,
                    "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
                }
            )
        if step.get("stream_error"):
            write({"error": {"message": str(step["stream_error"])}})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        write({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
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
