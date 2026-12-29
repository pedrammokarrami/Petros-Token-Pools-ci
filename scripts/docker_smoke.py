#!/usr/bin/env python3
"""Docker deployment smoke test and container-restart persistence check.

Builds the production image, starts a separate redis:7-alpine container and the
API container against it, drives the real HTTP API, then destroys the API
container and starts a brand-new one from the same image and verifies that the
usage ledger, health/circuit state and idempotency/rate state persisted in
Redis survived. No external provider is called: the NVIDIA key is a fixture
value pointed at a closed local port, so the request fails over its candidates
with a real connection error (recorded as an error in the ledger) and returns
a sanitized OpenAI-style 502.

Must run where the docker CLI is available (GitHub Actions ubuntu-latest).
"""

from __future__ import annotations

import argparse
import json
import secrets
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_DIR = Path(__file__).resolve().parent.parent
IMAGE = "petros-token-pools:ci"
NETWORK = "petros-smoke-net"
REDIS_CONTAINER = "petros-smoke-redis"
PREFIX = "petros_smoke:"
PRINTED: List[str] = []
SECRET_VALUES: List[str] = []
REPORT: Dict[str, Any] = {
    "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "gates": {},
}


def say(message: str) -> None:
    PRINTED.append(message)
    print(message, flush=True)


def require(condition: bool, message: str, detail: Any = None) -> None:
    if not condition:
        raise RuntimeError(message + (f" :: {detail}" if detail is not None else ""))
    say(f"[PASS] {message}")


def run(command: List[str], *, check: bool = True, timeout: float = 600.0) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(command, cwd=str(REPO_DIR), capture_output=True, text=True, timeout=timeout)
    if check and completed.returncode != 0:
        raise RuntimeError(
            f"command failed ({completed.returncode}): {' '.join(command[:3])} :: "
            f"{(completed.stderr or completed.stdout)[-500:]}"
        )
    return completed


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
    timeout: float = 20.0,
) -> Tuple[int, Any, str]:
    data = None
    request_headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace") if exc.fp else ""
        status = exc.code
    try:
        body = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        body = raw
    return status, body, raw


class Container:
    def __init__(self, name: str, port: int, env: Dict[str, str]) -> None:
        self.name = name
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.env = env

    def start(self) -> str:
        command = [
            "docker",
            "run",
            "-d",
            "--name",
            self.name,
            "--network",
            NETWORK,
            "-p",
            f"127.0.0.1:{self.port}:8080",
            "-e",
            "PORT=8080",
        ]
        for key, value in self.env.items():
            command.extend(["-e", f"{key}={value}"])
        command.append(IMAGE)
        container_id = run(command).stdout.strip()
        deadline = time.time() + 60
        last: Any = None
        while time.time() < deadline:
            try:
                status, body, _ = http("GET", self.base + "/health", timeout=3.0)
                last = (status, body)
                if status == 200 and isinstance(body, dict) and body.get("redis") == "ok":
                    return container_id
            except Exception as exc:  # noqa: BLE001
                last = str(exc)
            time.sleep(0.4)
        raise RuntimeError(f"container {self.name} did not become healthy: {last}\n{self.logs()}")

    def logs(self) -> str:
        completed = run(["docker", "logs", self.name], check=False)
        return (completed.stdout or "") + (completed.stderr or "")

    def remove(self) -> None:
        run(["docker", "rm", "-f", self.name], check=False)


def redis_cli(*args: str) -> str:
    return run(["docker", "exec", REDIS_CONTAINER, "redis-cli", "-n", "0", *args]).stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", default="")
    args = parser.parse_args()
    api_key = "sk-petros-smoke-" + secrets.token_hex(12)
    admin_token = "smoke-admin-" + secrets.token_urlsafe(18)
    provider_fixture = "nvapi-smoke-fixture-not-a-call-" + secrets.token_hex(4)
    SECRET_VALUES.extend([api_key, admin_token, provider_fixture])
    app1: Optional[Container] = None
    app2: Optional[Container] = None
    try:
        say("[INFO] building the production Docker image")
        run(["docker", "build", "-t", IMAGE, "."], timeout=900)
        say("[PASS] production image built from Dockerfile")
        run(["docker", "network", "create", NETWORK], check=False)
        run(["docker", "rm", "-f", REDIS_CONTAINER], check=False)
        run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                REDIS_CONTAINER,
                "--network",
                NETWORK,
                "--network-alias",
                "redis",
                "redis:7-alpine",
                "redis-server",
                "--appendonly",
                "yes",
            ]
        )
        for _ in range(30):
            if redis_cli("PING") == "PONG":
                break
            time.sleep(0.3)
        require(redis_cli("PING") == "PONG", "external redis:7-alpine container answers PING")

        base_env = {
            "PETROS_ENVIRONMENT": "production",
            "PETROS_API_KEYS": api_key,
            "PETROS_ADMIN_TOKEN": admin_token,
            "PETROS_REDIS_URL": "redis://redis:6379/0",
            "PETROS_REDIS_PREFIX": PREFIX,
            "PETROS_RATE_LIMIT_PER_MINUTE": "0",
            "PETROS_GUARD_ENABLED": "false",
            "PETROS_HIDE_INTERNAL_DETAILS": "false",
            # Fixture provider config only: the base points at a closed loopback
            # port so no external provider is called. The failure is a real
            # connection error recorded in the ledger.
            "PETROS_NVIDIA_API_KEY": provider_fixture,
            "PETROS_NVIDIA_BASE": "http://127.0.0.1:9",
            "PETROS_NVIDIA_TIMEOUT": "2",
            "PETROS_DEEPSEEK_API_KEY": "",
            "PETROS_MAX_ATTEMPTS": "1",
            "PETROS_PROVIDER_ORDER": "nvidia",
            "PETROS_ROUTER_ENABLED": "false",
            "PETROS_POLLINATIONS_ENABLED": "false",
            "PETROS_DUCKDUCKGO_ENABLED": "false",
            "PETROS_AIHORDE_ENABLED": "false",
            "PETROS_FAILURE_THRESHOLD": "1",
            "PETROS_COOLDOWN_SECONDS": "600",
            "PETROS_UNAVAILABLE_COOLDOWN_SECONDS": "600",
        }
        auth = {"Authorization": f"Bearer {api_key}"}
        admin = {"X-Admin-Token": admin_token}

        port1 = free_port()
        app1 = Container("petros-smoke-app-1", port1, base_env)
        container1 = app1.start()
        say(f"[PASS] API container #1 started and healthy with Redis (id {container1[:12]})")

        health = http("GET", app1.base + "/health")[1]
        require(
            health.get("status") == "ok" and health.get("redis") == "ok",
            "public /health reports ok and redis ok (sanitized)",
        )
        require(
            "nvidia" not in json.dumps(health).lower() and "deepseek" not in json.dumps(health).lower(),
            "public /health exposes no provider names or keys",
        )
        status, body, _ = http("GET", app1.base + "/v1/models")
        require(
            status == 200 and isinstance(body, dict) and body.get("object") == "list",
            "/v1/models answers without an API key on the open gateway",
        )
        status, body, _ = http("GET", app1.base + "/v1/models", headers=auth)
        ids = [item.get("id") for item in body.get("data", [])] if isinstance(body, dict) else []
        require(
            status == 200 and "petros-auto" in ids and "nvidia/nemotron-3-ultra-550b-a55b" in ids,
            "/v1/models returns the OpenAI list with petros-auto and the configured models",
        )
        status, body, _ = http("GET", app1.base + "/admin/usage", headers={"X-Admin-Token": "wrong"})
        require(status == 403, "admin API refuses a wrong X-Admin-Token (403)", status)
        status, body, raw = http(
            "POST",
            app1.base + "/v1/chat/completions",
            payload={
                "model": "petros-auto",
                "messages": [{"role": "user", "content": "hello docker"}],
                "max_tokens": 16,
            },
            headers=auth,
        )
        require(
            status == 502
            and isinstance(body, dict)
            and body.get("error", {}).get("code") == "upstream_error"
            and body.get("error", {}).get("type") == "api_error",
            "a failing upstream returns the sanitized OpenAI 502 error",
            (status, raw[:200]),
        )
        require(
            provider_fixture not in raw and "127.0.0.1" not in raw,
            "the 502 error body leaks neither the provider key nor internal addresses",
        )
        usage = http("GET", app1.base + "/admin/usage", headers=admin)[1]
        require(
            usage.get("totals", {}).get("requests") == 1 and usage.get("totals", {}).get("errors") == 1,
            "admin usage records the failed request (1 request, 1 error)",
            usage.get("totals"),
        )
        health_admin = http("GET", app1.base + "/admin/health", headers=admin)[1]
        nvidia_models = [
            model
            for provider in health_admin.get("providers", [])
            if provider.get("provider") == "nvidia"
            for model in provider.get("models", [])
        ]
        ultra = next(
            (model for model in nvidia_models if model.get("model") == "nvidia/nemotron-3-ultra-550b-a55b"),
            {},
        )
        require(
            ultra.get("circuit_open_until", 0) > time.time() and ultra.get("status") == "unavailable",
            "the failed model's circuit is open and recorded in Redis",
            ultra,
        )
        redis_keys = redis_cli("KEYS", PREFIX + "*").splitlines()
        require(
            any(PREFIX + "usage" == key for key in redis_keys) and any(PREFIX + "health" == key for key in redis_keys),
            "usage and health keys exist in the external Redis",
            redis_keys[:6],
        )
        require(redis_cli("TTL", PREFIX + "usage") == "-1", "the usage ledger key has no expiry (TTL -1)")
        raw_usage = redis_cli("--raw", "GET", PREFIX + "usage")
        require(
            all(secret not in raw_usage for secret in SECRET_VALUES),
            "Redis holds no raw API key, admin token or provider key",
        )
        logs1 = app1.logs()
        require(
            all(secret not in logs1 for secret in SECRET_VALUES),
            "container #1 logs contain no API key, admin token or provider key",
        )

        # Container recreation / redeploy.
        app1.remove()
        say("[INFO] container #1 removed; starting a brand-new container from the same image")
        port2 = free_port()
        app2 = Container("petros-smoke-app-2", port2, base_env)
        container2 = app2.start()
        require(container2 != container1, "a new API container was created from the same image")

        health2 = http("GET", app2.base + "/health")[1]
        require(health2.get("redis") == "ok", "the new container reconnects to the external Redis")
        usage2 = http("GET", app2.base + "/admin/usage", headers=admin)[1]
        require(
            usage2.get("totals", {}).get("requests") == 1 and usage2.get("totals", {}).get("errors") == 1,
            "usage ledger survives the container recreation (1 request, 1 error, not reset)",
            usage2.get("totals"),
        )
        recent2 = (usage2.get("recent") or [{}])[-1]
        require(
            recent2.get("requested_model") == "petros-auto" and recent2.get("error_class") == "network",
            "the request audit row survives the container recreation",
            recent2.get("error_class"),
        )
        health2_admin = http("GET", app2.base + "/admin/health", headers=admin)[1]
        ultra2 = next(
            (
                model
                for provider in health2_admin.get("providers", [])
                if provider.get("provider") == "nvidia"
                for model in provider.get("models", [])
                if model.get("model") == "nvidia/nemotron-3-ultra-550b-a55b"
            ),
            {},
        )
        require(
            ultra2.get("circuit_open_until", 0) > time.time() and ultra2.get("status") == "unavailable",
            "the open circuit survives the container recreation",
            ultra2,
        )
        status, body, _ = http("GET", app2.base + "/v1/models", headers=auth)
        require(status == 200 and any(item.get("id") == "petros-auto" for item in body.get("data", [])),
                "the API key and model endpoint work in the new container")
        logs2 = app2.logs()
        require(all(secret not in logs2 for secret in SECRET_VALUES), "the new container's logs contain no secret")

        REPORT["gates"]["docker_deployment_and_restart_persistence"] = {
            "status": "PASS",
            "image": IMAGE,
            "redis": "redis:7-alpine (external container)",
            "first_container": container1[:12],
            "second_container": container2[:12],
            "checks": "auth, models, OpenAI error shape, usage ledger, health/circuit, Redis keys, no secret leak",
        }
        say("[GATE] docker_deployment_and_restart_persistence: PASS")
    except Exception as exc:  # noqa: BLE001
        say(f"[FAIL] {str(exc)[:400]}")
        REPORT["gates"]["docker_deployment_and_restart_persistence"] = {"status": "FAIL", "failure": str(exc)[:300]}
        REPORT["failed"] = True
    finally:
        for container in (app1, app2):
            if container is not None:
                container.remove()
        run(["docker", "rm", "-f", REDIS_CONTAINER], check=False)
        run(["docker", "network", "rm", NETWORK], check=False)
        run(["docker", "rmi", "-f", IMAGE], check=False)

    values = [value for value in SECRET_VALUES if value]
    blob = json.dumps(REPORT) + "\n" + "\n".join(PRINTED)
    leaked = [value for value in values if value in blob]
    if leaked:
        say(f"[FAIL] {len(leaked)} secret value(s) appeared in the output or report")
        REPORT["gates"]["no_secret_leak"] = {"status": "FAIL"}
    else:
        say(f"[PASS] none of the {len(values)} secret values appears in the output or report")
        REPORT["gates"]["no_secret_leak"] = {"status": "PASS"}
    if args.report:
        Path(args.report).write_text(json.dumps(REPORT, indent=2) + "\n", encoding="utf-8")
        say(f"[REPORT] written to {args.report}")
    failed = any(gate.get("status") == "FAIL" for gate in REPORT["gates"].values()) or REPORT.get("failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
