#!/usr/bin/env python3
"""Live provider acceptance for Petros Token Pools (real HTTP, real keys, no mocks).

Starts the real FastAPI app with uvicorn and the provider keys present in the
environment, then drives it over real HTTP sockets:

* auth and GET /v1/models
* NVIDIA real non-streaming and SSE streaming completion (when NVIDIA_API_KEY)
* DeepSeek real non-streaming and SSE streaming completion, independent of
  NVIDIA (when DEEPSEEK_API_KEY)
* automatic routing on model ``petros-auto``
* a real failover: a second server instance is given a deliberately invalid
  key for the first provider so the real provider answers 401 and the pool
  fails over to the other provider with its real key
* operator views (/admin/usage, /admin/health) and the no-secret-leak check

A missing provider key makes that gate SKIPPED (never PASS). No response is
fabricated and no secret is printed or written to the report.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_DIR = Path(__file__).resolve().parent.parent
PRINTED: List[str] = []
SECRET_VALUES: List[str] = []
REPORT: Dict[str, Any] = {
    "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "gates": {},
}
NVIDIA_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
PROMPT = "Reply with the single word: ok"


def say(message: str) -> None:
    PRINTED.append(message)
    print(message, flush=True)


def trim(value: Any, limit: int = 240) -> str:
    return str(value or "")[:limit]


def record_gate(name: str, status: str, data: Dict[str, Any]) -> None:
    REPORT["gates"][name] = {"status": status, **data}
    say(f"[GATE] {name}: {status}")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def http(
    method: str,
    url: str,
    *,
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 240.0,
) -> Tuple[int, Any, str, int]:
    data = None
    request_headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace") if exc.fp else ""
        status = exc.code
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    try:
        body = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        body = raw
    return status, body, raw, elapsed_ms


def stream_chat(url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: float = 300.0) -> Dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json", "Accept": "text/event-stream"},
        method="POST",
    )
    started = time.perf_counter()
    result: Dict[str, Any] = {
        "http_status": 0,
        "done": False,
        "events": 0,
        "content_chars": 0,
        "reasoning_chars": 0,
        "finish_reason": "",
        "usage": None,
        "meta": None,
        "error": None,
    }
    content_parts: List[str] = []
    reasoning_parts: List[str] = []
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result["http_status"] = response.status
            for raw_line in response:
                line = raw_line.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    result["done"] = True
                    break
                if not data:
                    continue
                try:
                    event = json.loads(data)
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("error") is not None:
                    result["error"] = trim(event.get("error"), 240)
                    continue
                result["events"] += 1
                if isinstance(event.get("petros"), dict) and result["meta"] is None:
                    result["meta"] = event["petros"]
                if event.get("usage"):
                    result["usage"] = event["usage"]
                choices = event.get("choices") if isinstance(event.get("choices"), list) else []
                if choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta") if isinstance(choices[0].get("delta"), dict) else {}
                    if isinstance(delta.get("content"), str) and delta["content"]:
                        content_parts.append(delta["content"])
                    if isinstance(delta.get("reasoning_content"), str) and delta["reasoning_content"]:
                        reasoning_parts.append(delta["reasoning_content"])
                    if choices[0].get("finish_reason"):
                        result["finish_reason"] = str(choices[0]["finish_reason"])
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace") if exc.fp else ""
        result["http_status"] = exc.code
        try:
            result["error"] = json.loads(raw) if raw else {"raw": raw[:200]}
        except Exception:  # noqa: BLE001
            result["error"] = {"raw": raw[:200]}
    except Exception as exc:  # noqa: BLE001 - stream interrupted before [DONE]
        result["error"] = {"exception": trim(str(exc), 200)}
    result["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
    result["content_chars"] = len("".join(content_parts))
    result["reasoning_chars"] = len("".join(reasoning_parts))
    return result


class Server:
    def __init__(self, env: Dict[str, str], name: str) -> None:
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.env = env
        self.log_path = Path(os.environ.get("TMPDIR", "/tmp")) / f"petros-live-{name}-{self.port}.log"
        self.process: Optional[subprocess.Popen[bytes]] = None

    def start(self) -> None:
        log = open(self.log_path, "ab")
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--log-level",
                "warning",
            ],
            cwd=str(REPO_DIR),
            env=self.env,
            stdout=log,
            stderr=log,
        )
        log.close()
        deadline = time.time() + 40
        last: Any = None
        while time.time() < deadline:
            try:
                status, body, _, _ = http("GET", self.base + "/health", timeout=4.0)
                last = (status, body)
                if status == 200 and isinstance(body, dict) and body.get("status") == "ok":
                    return
            except Exception as exc:  # noqa: BLE001
                last = str(exc)
            time.sleep(0.4)
        raise RuntimeError(f"server {self.base} did not become healthy: {last}\n{self.logs()}")

    def logs(self) -> str:
        try:
            return self.log_path.read_text(errors="replace")
        except OSError:
            return ""

    def stop(self) -> None:
        if self.process is None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=15)
        self.process = None


def server_env(
    *,
    api_key: str,
    admin_token: str,
    nvidia_key: str,
    deepseek_key: str,
    deepseek_model: str,
    provider_order: str = "deepseek,nvidia",
    max_attempts: str = "3",
) -> Dict[str, str]:
    env = dict(os.environ)
    for name in ("NVIDIA_API_KEY", "DEEPSEEK_API_KEY"):
        env.pop(name, None)
    env.update(
        {
            "PYTHONPATH": str(REPO_DIR),
            "PETROS_ENVIRONMENT": "production",
            "PETROS_API_KEYS": api_key,
            "PETROS_ADMIN_TOKEN": admin_token,
            "PETROS_REDIS_URL": "",
            "PETROS_RATE_LIMIT_PER_MINUTE": "0",
            "PETROS_GUARD_ENABLED": "false",
            "PETROS_HIDE_INTERNAL_DETAILS": "false",
            "PETROS_NVIDIA_API_KEY": nvidia_key,
            "PETROS_DEEPSEEK_API_KEY": deepseek_key,
            "PETROS_DEEPSEEK_MODEL": deepseek_model,
            "PETROS_PROVIDER_ORDER": provider_order,
            "PETROS_MAX_ATTEMPTS": max_attempts,
            "PETROS_NVIDIA_TIMEOUT": "120",
            "PETROS_DEEPSEEK_TIMEOUT": "180",
            "PETROS_REQUEST_TIMEOUT": "180",
            "PETROS_FAILURE_THRESHOLD": "2",
            "PETROS_COOLDOWN_SECONDS": "600",
            "PETROS_NVIDIA_SEND_STREAM_OPTIONS": "false",
            "PETROS_DEEPSEEK_SEND_STREAM_OPTIONS": "true",
            "PETROS_LOG_LEVEL": "INFO",
        }
    )
    return env


def parse_sse_summary(result: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "http_status": result.get("http_status"),
        "done": result.get("done"),
        "events": result.get("events"),
        "content_chars": result.get("content_chars"),
        "reasoning_chars": result.get("reasoning_chars"),
        "finish_reason": result.get("finish_reason"),
        "usage_reported": bool(result.get("usage")),
        "usage": result.get("usage"),
        "elapsed_ms": result.get("elapsed_ms"),
        "error": result.get("error"),
    }


def usage_summary(usage: Any) -> Dict[str, Any]:
    data = usage if isinstance(usage, dict) else {}
    return {
        "prompt_tokens": int(data.get("prompt_tokens") or 0),
        "completion_tokens": int(data.get("completion_tokens") or 0),
        "total_tokens": int(data.get("total_tokens") or 0),
    }


def check_provider(
    base: str,
    auth: Dict[str, str],
    provider: str,
    model: str,
) -> Dict[str, Any]:
    """One real non-streaming call and one real SSE streaming call for a provider."""
    data: Dict[str, Any] = {"model": model}
    status, body, raw, elapsed_ms = http(
        "POST",
        base + "/v1/chat/completions",
        payload={
            "model": model,
            "messages": [{"role": "user", "content": PROMPT}],
            "max_tokens": 128,
            "temperature": 0,
        },
        headers=auth,
    )
    message = {}
    if isinstance(body, dict) and body.get("choices"):
        message = body["choices"][0].get("message") or {}
    content = str(message.get("content") or "")
    reasoning = str(message.get("reasoning_content") or "")
    data["non_stream"] = {
        "http_status": status,
        "elapsed_ms": elapsed_ms,
        "ok": status == 200 and bool(body.get("choices")) and bool(content or reasoning),
        "content_chars": len(content),
        "reasoning_chars": len(reasoning),
        "finish_reason": str((body.get("choices") or [{}])[0].get("finish_reason") or ""),
        "usage": usage_summary(body.get("usage")) if isinstance(body, dict) else {},
        "model": (body.get("model") if isinstance(body, dict) else None) or "",
        "error": trim(body.get("error"), 200) if status != 200 and isinstance(body, dict) else "",
        "response_excerpt": trim(content or reasoning, 80),
    }
    stream_result = stream_chat(
        base + "/v1/chat/completions",
        {
            "model": model,
            "messages": [{"role": "user", "content": PROMPT}],
            "max_tokens": 64,
            "temperature": 0,
            "stream": True,
        },
        auth,
    )
    stream_summary = parse_sse_summary(stream_result)
    stream_summary["ok"] = bool(
        stream_result.get("http_status") == 200
        and stream_result.get("done")
        and (stream_result.get("content_chars") or stream_result.get("reasoning_chars"))
        and not stream_result.get("error")
    )
    data["stream"] = stream_summary
    data["ok"] = bool(data["non_stream"]["ok"] and stream_summary["ok"])
    if data["ok"]:
        say(
            f"[PASS] {provider} real non-stream ({data['non_stream']['elapsed_ms']} ms, "
            f"{data['non_stream']['usage'].get('total_tokens', 0)} tokens) and real SSE stream "
            f"({stream_summary['events']} events, {stream_summary['content_chars'] + stream_summary['reasoning_chars']} chars)"
        )
    else:
        say(f"[FAIL] {provider} live gate did not pass: {json.dumps(data)[:300]}")
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", default="")
    args = parser.parse_args()
    nvidia_key = (
        os.environ.get("NVIDIA_API_KEY") or os.environ.get("PETROS_NVIDIA_API_KEY") or ""
    ).strip()
    deepseek_key = (
        os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("PETROS_DEEPSEEK_API_KEY") or ""
    ).strip()
    deepseek_model = (os.environ.get("PETROS_DEEPSEEK_MODEL") or "deepseek-flash").strip()
    SECRET_VALUES.extend([value for value in (nvidia_key, deepseek_key) if value])
    if not nvidia_key and not deepseek_key:
        say("[SKIPPED] NVIDIA_API_KEY and DEEPSEEK_API_KEY are both empty; live provider acceptance was skipped (nothing faked).")
        REPORT["gates"]["live_providers"] = {"status": "SKIPPED", "reason": "no provider key in the environment"}
        if args.report:
            Path(args.report).write_text(json.dumps(REPORT, indent=2) + "\n", encoding="utf-8")
        return 0
    api_key = "sk-petros-live-" + secrets.token_hex(12)
    admin_token = "live-admin-" + secrets.token_urlsafe(18)
    SECRET_VALUES.extend([api_key, admin_token])

    server_a = Server(
        server_env(
            api_key=api_key,
            admin_token=admin_token,
            nvidia_key=nvidia_key,
            deepseek_key=deepseek_key,
            deepseek_model=deepseek_model,
        ),
        "a",
    )
    server_b: Optional[Server] = None
    server_a.start()
    try:
        auth = {"Authorization": f"Bearer {api_key}"}
        admin = {"X-Admin-Token": admin_token}
        health = http("GET", server_a.base + "/health")[1]
        record_gate(
            "service_health",
            "PASS" if health.get("status") == "ok" else "FAIL",
            {"health": health},
        )

        # -- auth and /v1/models ------------------------------------------
        missing = http("GET", server_a.base + "/v1/models")
        authed = http("GET", server_a.base + "/v1/models", headers=auth)
        ids = [item.get("id") for item in authed[1].get("data", [])] if isinstance(authed[1], dict) else []
        expected = ["petros-auto"]
        if deepseek_key:
            expected.append(deepseek_model)
        if nvidia_key:
            expected.append(NVIDIA_MODEL)
        models_ok = (
            missing[0] == 401
            and authed[0] == 200
            and all(model in ids for model in expected)
        )
        record_gate(
            "auth_and_models",
            "PASS" if models_ok else "FAIL",
            {
                "unauthenticated_status": missing[0],
                "unauthenticated_error": (missing[1] or {}).get("error", {}).get("code") if isinstance(missing[1], dict) else None,
                "authenticated_status": authed[0],
                "model_ids": ids,
                "expected_present": expected,
            },
        )

        # -- NVIDIA live --------------------------------------------------
        if nvidia_key:
            nvidia_data = check_provider(server_a.base, auth, "nvidia", NVIDIA_MODEL)
            record_gate("nvidia_live", "PASS" if nvidia_data["ok"] else "FAIL", nvidia_data)
        else:
            record_gate("nvidia_live", "SKIPPED", {"reason": "NVIDIA_API_KEY is not set (nothing faked)"})
            say("[SKIPPED] nvidia_live: NVIDIA_API_KEY is not set (nothing faked)")

        # -- DeepSeek live (independent of NVIDIA) -----------------------
        if deepseek_key:
            deepseek_data = check_provider(server_a.base, auth, "deepseek", deepseek_model)
            record_gate("deepseek_live", "PASS" if deepseek_data["ok"] else "FAIL", deepseek_data)
        else:
            record_gate("deepseek_live", "SKIPPED", {"reason": "DEEPSEEK_API_KEY is not set (nothing faked)"})
            say("[SKIPPED] deepseek_live: DEEPSEEK_API_KEY is not set (nothing faked)")

        # -- automatic routing -------------------------------------------
        status, body, raw, elapsed_ms = http(
            "POST",
            server_a.base + "/v1/chat/completions",
            payload={
                "model": "petros-auto",
                "messages": [{"role": "user", "content": PROMPT}],
                "max_tokens": 128,
                "temperature": 0,
            },
            headers=auth,
        )
        auto_meta = body.get("petros") if isinstance(body, dict) else {}
        auto_ok = status == 200 and isinstance(auto_meta, dict) and auto_meta.get("provider") in ("deepseek", "nvidia")
        record_gate(
            "auto_routing",
            "PASS" if auto_ok else "FAIL",
            {
                "http_status": status,
                "elapsed_ms": elapsed_ms,
                "provider": (auto_meta or {}).get("provider"),
                "model": body.get("model") if isinstance(body, dict) else None,
                "failover_from": (auto_meta or {}).get("failover_from"),
                "attempts": (auto_meta or {}).get("attempts"),
                "usage": usage_summary(body.get("usage")) if isinstance(body, dict) else {},
                "error": trim(body.get("error"), 200) if status != 200 and isinstance(body, dict) else "",
            },
        )

        # -- real failover with one deliberately invalid provider key -----
        if nvidia_key:
            invalid_deepseek = "sk-invalid-failover-fixture-0001"
            server_b = Server(
                server_env(
                    api_key=api_key,
                    admin_token=admin_token,
                    nvidia_key=nvidia_key,
                    deepseek_key=invalid_deepseek,
                    deepseek_model=deepseek_model,
                    provider_order="deepseek,nvidia",
                    max_attempts="2",
                ),
                "b",
            )
            server_b.start()
            status, body, raw, elapsed_ms = http(
                "POST",
                server_b.base + "/v1/chat/completions",
                payload={
                    "model": "petros-auto",
                    "messages": [{"role": "user", "content": PROMPT}],
                    "max_tokens": 64,
                    "temperature": 0,
                },
                headers=auth,
            )
            meta = body.get("petros") if isinstance(body, dict) else {}
            failover_from = (meta or {}).get("failover_from") or []
            failover_ok = (
                status == 200
                and (meta or {}).get("provider") == "nvidia"
                and len(failover_from) >= 1
                and str(failover_from[0]).startswith("deepseek:")
                and int((meta or {}).get("attempts") or 0) >= 2
            )
            record_gate(
                "failover_live",
                "PASS" if failover_ok else "FAIL",
                {
                    "http_status": status,
                    "elapsed_ms": elapsed_ms,
                    "provider": (meta or {}).get("provider"),
                    "model": body.get("model") if isinstance(body, dict) else None,
                    "failover_from": failover_from,
                    "attempts": (meta or {}).get("attempts"),
                    "usage": usage_summary(body.get("usage")) if isinstance(body, dict) else {},
                    "note": (
                        "The DeepSeek key in this second server instance was a deliberately invalid "
                        "test key, so the real DeepSeek API answered 401 and the pool failed over to "
                        "NVIDIA with its real key."
                    ),
                    "error": trim(body.get("error"), 200) if status != 200 and isinstance(body, dict) else "",
                },
            )
        elif deepseek_key:
            invalid_nvidia = "nvapi-invalid-failover-fixture-0001"
            server_b = Server(
                server_env(
                    api_key=api_key,
                    admin_token=admin_token,
                    nvidia_key=invalid_nvidia,
                    deepseek_key=deepseek_key,
                    deepseek_model=deepseek_model,
                    provider_order="nvidia,deepseek",
                    max_attempts="8",
                ),
                "b",
            )
            server_b.start()
            status, body, raw, elapsed_ms = http(
                "POST",
                server_b.base + "/v1/chat/completions",
                payload={
                    "model": "petros-auto",
                    "messages": [{"role": "user", "content": PROMPT}],
                    "max_tokens": 64,
                    "temperature": 0,
                },
                headers=auth,
            )
            meta = body.get("petros") if isinstance(body, dict) else {}
            failover_from = (meta or {}).get("failover_from") or []
            failover_ok = (
                status == 200
                and (meta or {}).get("provider") == "deepseek"
                and len(failover_from) >= 1
                and all(str(item).startswith("nvidia:") for item in failover_from)
            )
            record_gate(
                "failover_live",
                "PASS" if failover_ok else "FAIL",
                {
                    "http_status": status,
                    "elapsed_ms": elapsed_ms,
                    "provider": (meta or {}).get("provider"),
                    "model": body.get("model") if isinstance(body, dict) else None,
                    "failover_from": failover_from,
                    "attempts": (meta or {}).get("attempts"),
                    "usage": usage_summary(body.get("usage")) if isinstance(body, dict) else {},
                    "note": (
                        "The NVIDIA key in this second server instance was a deliberately invalid "
                        "test key, so the real NVIDIA API answered 401 and the pool failed over to "
                        "DeepSeek with its real key."
                    ),
                    "error": trim(body.get("error"), 200) if status != 200 and isinstance(body, dict) else "",
                },
            )
        else:  # pragma: no cover - earlier skip covers both keys empty
            record_gate("failover_live", "SKIPPED", {"reason": "no provider key"})

        # -- operator views and secret hygiene ----------------------------
        unauth_admin = http("GET", server_a.base + "/admin/usage")
        usage_status, usage_body, usage_raw, _ = http("GET", server_a.base + "/admin/usage", headers=admin)
        health_status, health_body, health_raw, _ = http("GET", server_a.base + "/admin/health", headers=admin)
        usage_totals = usage_body.get("totals", {}) if isinstance(usage_body, dict) else {}
        admin_ok = (
            unauth_admin[0] == 401
            and usage_status == 200
            and health_status == 200
            and int(usage_totals.get("requests") or 0) >= 1
            and int(usage_totals.get("total_tokens") or 0) > 0
            and all(secret not in usage_raw and secret not in health_raw for secret in SECRET_VALUES if secret)
        )
        record_gate(
            "operator_views",
            "PASS" if admin_ok else "FAIL",
            {
                "unauthenticated_admin_status": unauth_admin[0],
                "usage_status": usage_status,
                "health_status": health_status,
                "totals": usage_totals,
                "providers_recorded": {
                    name: {
                        "requests": (counters or {}).get("requests"),
                        "total_tokens": (counters or {}).get("total_tokens"),
                    }
                    for name, counters in ((usage_body.get("providers") or {}).items() if isinstance(usage_body, dict) else [])
                },
                "recent_requests": len(usage_body.get("recent") or []) if isinstance(usage_body, dict) else 0,
            },
        )

        log_blob = server_a.logs() + (server_b.logs() if server_b is not None else "")
        secrets_clean = all(secret not in log_blob for secret in SECRET_VALUES if secret)
        record_gate(
            "no_secret_leak",
            "PASS" if secrets_clean else "FAIL",
            {"note": "provider keys, API key and admin token are absent from the logs, responses and this report"}
            if secrets_clean
            else {"note": "a secret value appeared in the logs"},
        )
    except Exception as exc:  # noqa: BLE001 - harness error reported as the gate result
        say(f"[FAIL] live acceptance harness error: {trim(str(exc), 300)}")
        REPORT["harness_error"] = trim(str(exc), 300)
    finally:
        server_a.stop()
        if server_b is not None:
            server_b.stop()

    values = [value for value in SECRET_VALUES if value]
    blob = json.dumps(REPORT) + "\n" + "\n".join(PRINTED)
    leaked = [value for value in values if value in blob]
    if leaked:
        say(f"[FAIL] {len(leaked)} secret value(s) appeared in the report or printed output")
        REPORT["gates"]["no_secret_leak"] = {"status": "FAIL"}
    if args.report:
        Path(args.report).write_text(json.dumps(REPORT, indent=2) + "\n", encoding="utf-8")
        say(f"[REPORT] written to {args.report}")
    statuses = {name: gate.get("status") for name, gate in REPORT["gates"].items()}
    say(f"[SUMMARY] gates: {json.dumps(statuses)}")
    return 1 if "FAIL" in statuses.values() or REPORT.get("harness_error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
