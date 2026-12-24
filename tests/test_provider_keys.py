"""Provider key ring: panel-managed keys, automatic rotation and /ai-admin."""

from __future__ import annotations

import json
import time
from typing import Any

from conftest import ADMIN, AUTH, DEEPSEEK_KEY

KEYLESS_ENV = {
    "PETROS_DEEPSEEK_API_KEY": "",
    "PETROS_NVIDIA_API_KEY": "",
}


def _chat(client: Any, headers: dict[str, str] | None = None, **overrides: Any) -> Any:
    payload: dict[str, Any] = {
        "model": "petros-auto",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 32,
    }
    payload.update(overrides)
    return client.post("/v1/chat/completions", json=payload, headers=headers or AUTH)


def _add_key(client: Any, provider: str, label: str, key: str) -> Any:
    return client.post(
        "/admin/provider-keys",
        json={"provider": provider, "label": label, "key": key},
        headers=ADMIN,
    )


def _provider_row(client: Any, provider: str) -> dict[str, Any]:
    body = client.get("/admin/provider-keys", headers=ADMIN).json()
    return next(item for item in body["providers"] if item["provider"] == provider)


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


def test_ai_admin_page_and_api_alias_are_served(stub: Any, api: Any) -> None:
    with api.open() as client:
        for path in ("/ai-admin", "/ai-admin/"):
            page = client.get(path)
            assert page.status_code == 200, page.text
            assert page.headers["content-type"].startswith("text/html")
            assert "AI API keys" in page.text
            assert "/ai-admin/api" in page.text
            assert "Automatic rotation" in page.text
            for secret in ("sk-petros-test-key-0001", "admin-test-token-0001", "nvapi-test"):
                assert secret not in page.text
        assert client.get("/ai-admin/api/provider-keys").status_code == 401
        data = client.get("/ai-admin/api/provider-keys", headers=ADMIN)
        assert data.status_code == 200, data.text
        body = data.json()
        assert body["rotation"] == "automatic"
        providers = {item["provider"]: item for item in body["providers"]}
        assert "deepseek" in providers and "nvidia" in providers
        env_entries = [key for key in providers["deepseek"]["keys"] if key["source"] == "env"]
        assert env_entries and env_entries[0]["id"] == "env"
        assert env_entries[0]["prefix"].endswith("…")
        assert DEEPSEEK_KEY not in data.text
        alias = client.get("/admin/provider-keys", headers=ADMIN)
        assert alias.status_code == 200
        assert alias.json()["providers"] == body["providers"]


def test_panel_key_enables_a_provider_and_is_used_before_env(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="gemini",
        PETROS_GEMINI_API_KEY="",
        PETROS_GEMINI_MODELS="gemini-2.5-flash",
    ) as client:
        before = [item["id"] for item in client.get("/v1/models", headers=AUTH).json()["data"]]
        assert "gemini-2.5-flash" not in before
        created = _add_key(client, "gemini", "Gemini panel", "gemini-panel-key-0001")
        assert created.status_code == 201, created.text
        record = created.json()["record"]
        assert "gemini-panel-key-0001" not in created.text
        after = [item["id"] for item in client.get("/v1/models", headers=AUTH).json()["data"]]
        assert "gemini-2.5-flash" in after

        response = _chat(client)
        assert response.status_code == 200, response.text
        assert response.json()["petros"]["provider"] == "gemini"
        sent = stub.requests[-1]
        assert sent["path"] == "/gemini/chat/completions"
        assert sent["authorization"] == "Bearer gemini-panel-key-0001"
        row = _provider_row(client, "gemini")
        assert row["active_key_id"] == record["id"]
        assert row["keys"][0]["state"] == "active"
        assert row["keys"][0]["label"] == "Gemini panel"

    with api.open(PETROS_PROVIDER_ORDER="deepseek") as client:
        # Managed keys are tried before the environment key.
        created = _add_key(client, "deepseek", "Panel first", "sk-panel-key-first-0001")
        record = created.json()["record"]
        assert _provider_row(client, "deepseek")["active_key_id"] == record["id"]
        response = _chat(client)
        assert response.status_code == 200, response.text
        assert stub.requests[-1]["authorization"] == "Bearer sk-panel-key-first-0001"


def test_key_limit_rotates_to_the_next_key_for_the_whole_backend(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="deepseek",
        PETROS_KEY_COOLDOWN_SECONDS="3600",
    ) as client:
        key_a = "sk-panel-key-aaaaaaaa-0001"
        key_b = "sk-panel-key-bbbbbbbb-0002"
        rec_a = _add_key(client, "deepseek", "DeepSeek 1", key_a).json()["record"]
        rec_b = _add_key(client, "deepseek", "DeepSeek 2", key_b).json()["record"]
        assert rec_a["id"] != rec_b["id"]
        assert _provider_row(client, "deepseek")["active_key_id"] == rec_a["id"]

        stub.queue(
            "deepseek",
            {"mode": "error", "status": 429, "message": "rate limit", "retry_after": 3600},
        )
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "deepseek"
        assert body["petros"]["failover_from"] == []
        posts = [item for item in stub.requests if item["provider"] == "deepseek"]
        assert [item["authorization"] for item in posts] == [
            f"Bearer {key_a}",
            f"Bearer {key_b}",
        ]

        row = _provider_row(client, "deepseek")
        states = {key["id"]: key for key in row["keys"]}
        assert row["active_key_id"] == rec_b["id"]
        assert states[rec_a["id"]]["state"] == "exhausted"
        assert states[rec_b["id"]]["state"] == "active"
        assert states[rec_a["id"]]["exhausted_until"] > time.time()
        assert states[rec_a["id"]]["last_error_class"] == "rate_limited"
        exhausted = client.get("/admin/health", headers=ADMIN).json()
        deepseek_models = next(
            item["models"] for item in exhausted["providers"] if item["provider"] == "deepseek"
        )
        # A rotated key is not a model failure: the model circuit stays usable.
        assert all(model["status"] != "unavailable" for model in deepseek_models)

        # The next request uses the second key directly; the first keeps resting.
        follow_up = _chat(client)
        assert follow_up.status_code == 200, follow_up.text
        posts = [item for item in stub.requests if item["provider"] == "deepseek"]
        assert len(posts) == 3
        assert posts[-1]["authorization"] == f"Bearer {key_b}"

        # Reactivating the first key makes it the active key again at once.
        reset = client.post(
            f"/admin/provider-keys/deepseek/{rec_a['id']}/reset", headers=ADMIN
        )
        assert reset.status_code == 200, reset.text
        assert _provider_row(client, "deepseek")["active_key_id"] == rec_a["id"]
        third = _chat(client)
        assert third.status_code == 200
        assert stub.requests[-1]["authorization"] == f"Bearer {key_a}"


def test_env_key_is_used_after_panel_keys_and_rotates(stub: Any, api: Any) -> None:
    with api.open(PETROS_PROVIDER_ORDER="deepseek", PETROS_KEY_COOLDOWN_SECONDS="3600") as client:
        assert _provider_row(client, "deepseek")["active_key_id"] == "env"
        panel_key = "sk-panel-key-second-0002"
        rec = _add_key(client, "deepseek", "Panel key", panel_key).json()["record"]
        assert _provider_row(client, "deepseek")["active_key_id"] == rec["id"]
        stub.queue(
            "deepseek",
            {"mode": "error", "status": 429, "message": "limit", "retry_after": 3600},
        )
        response = _chat(client)
        assert response.status_code == 200, response.text
        posts = [item for item in stub.requests if item["provider"] == "deepseek"]
        assert [item["authorization"] for item in posts] == [
            f"Bearer {panel_key}",
            f"Bearer {DEEPSEEK_KEY}",
        ]
        row = _provider_row(client, "deepseek")
        states = {key["id"]: key for key in row["keys"]}
        assert row["active_key_id"] == "env"
        assert states[rec["id"]]["state"] == "exhausted"
        assert states["env"]["state"] == "active"


def test_streaming_rotates_the_key_before_the_first_byte(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="deepseek",
        PETROS_KEY_COOLDOWN_SECONDS="3600",
    ) as client:
        key_a = "sk-panel-stream-aaaa-0001"
        key_b = "sk-panel-stream-bbbb-0002"
        _add_key(client, "deepseek", "Stream 1", key_a)
        _add_key(client, "deepseek", "Stream 2", key_b)
        stub.queue(
            "deepseek",
            {"mode": "error", "status": 429, "message": "limit", "retry_after": 3600},
        )
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "petros-auto",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers=AUTH,
        )
        assert response.status_code == 200, response.text
        events, done = _sse_events(response.text)
        assert done is True
        assert events[0]["petros"]["provider"] == "deepseek"
        contents = "".join(
            event["choices"][0]["delta"].get("content", "")
            for event in events
            if event.get("choices") and isinstance(event["choices"][0].get("delta"), dict)
        )
        assert contents == "Hello"
        posts = [item for item in stub.requests if item["provider"] == "deepseek"]
        assert [item["authorization"] for item in posts] == [
            f"Bearer {key_a}",
            f"Bearer {key_b}",
        ]


def test_all_keys_exhausted_skips_provider_and_explicit_model_is_429(stub: Any, api: Any) -> None:
    with api.open(
        PETROS_DEEPSEEK_API_KEY="",
        PETROS_PROVIDER_ORDER="deepseek,nvidia",
        PETROS_KEY_COOLDOWN_SECONDS="3600",
    ) as client:
        _add_key(client, "deepseek", "Only key", "sk-panel-single-key-0001")
        stub.queue(
            "deepseek",
            {"mode": "error", "status": 429, "message": "limit", "retry_after": 3600},
        )
        response = _chat(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "nvidia"
        assert body["petros"]["failover_from"] == ["deepseek:deepseek-flash"]
        row = _provider_row(client, "deepseek")
        assert row["active_key_id"] == ""
        assert row["keys"][0]["state"] == "exhausted"
        before = len(stub.requests)
        explicit = _chat(client, model="deepseek-flash")
        assert explicit.status_code == 429, explicit.text
        assert explicit.json()["error"]["code"] == "rate_limit_exceeded"
        assert int(explicit.headers["retry-after"]) >= 1
        assert len(stub.requests) == before  # no upstream call while every key rests


def test_provider_key_admin_validation_and_crud(stub: Any, api: Any) -> None:
    with api.open() as client:
        assert client.post("/admin/provider-keys", json={"provider": "nope", "key": "12345678"}, headers=ADMIN).status_code == 400
        assert client.post("/admin/provider-keys", json={"provider": "deepseek", "key": "short"}, headers=ADMIN).status_code == 400
        assert client.post("/admin/provider-keys", json={"provider": "deepseek"}, headers=ADMIN).status_code == 400
        assert client.post("/admin/provider-keys", json={"provider": "deepseek", "key": "sk-panel-key-0001"}).status_code == 401
        created = _add_key(client, "deepseek", "Key to remove", "sk-panel-key-0001")
        assert created.status_code == 201
        record = created.json()["record"]
        assert client.delete("/admin/provider-keys/deepseek/env", headers=ADMIN).status_code == 400
        missing = client.delete("/admin/provider-keys/deepseek/nope", headers=ADMIN)
        assert missing.status_code == 404 and missing.json()["error"]["code"] == "key_not_found"
        removed = client.delete(f"/admin/provider-keys/deepseek/{record['id']}", headers=ADMIN)
        assert removed.status_code == 200 and removed.json()["removed"] == record["id"]
        assert client.delete(f"/admin/provider-keys/deepseek/{record['id']}", headers=ADMIN).status_code == 404
        assert client.post("/admin/provider-keys/deepseek/nope/reset", headers=ADMIN).status_code == 404
        assert client.post("/admin/provider-keys/deepseek/env/reset", headers=ADMIN).status_code == 404
        listing = client.get("/admin/provider-keys", headers=ADMIN)
        assert "sk-panel-key-0001" not in listing.text
        assert "sk-panel-key-0001" not in client.get("/admin/health", headers=ADMIN).text
