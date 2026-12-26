"""Authentication, admin gate and secret-hygiene regression tests."""

from __future__ import annotations

import logging
from typing import Any

from conftest import ADMIN, ADMIN_TOKEN, API_KEY, AUTH, DEEPSEEK_KEY, NVIDIA_KEY


def _chat(client: Any, headers: dict[str, str]) -> Any:
    return client.post(
        "/v1/chat/completions",
        json={"model": "deepseek-flash", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 16},
        headers=headers,
    )


def test_api_key_is_required_and_compared_safely(stub: Any, api: Any) -> None:
    with api.open() as client:
        missing = client.get("/v1/models")
        assert missing.status_code == 401
        assert missing.json()["error"]["code"] == "invalid_api_key"
        assert missing.json()["error"]["type"] == "invalid_request_error"
        wrong = client.get("/v1/models", headers={"Authorization": "Bearer sk-wrong-key"})
        assert wrong.status_code == 401
        assert wrong.json()["error"]["code"] == "invalid_api_key"
        bad_scheme = client.get("/v1/models", headers={"Authorization": f"Token {API_KEY}"})
        assert bad_scheme.status_code == 401
        chat_missing = _chat(client, {})
        assert chat_missing.status_code == 401
        assert stub.requests == []
        assert client.get("/v1/models", headers=AUTH).status_code == 200


def test_no_api_keys_configured_fails_closed_in_production(stub: Any, api: Any) -> None:
    with api.open(PETROS_API_KEYS="") as client:
        response = client.get("/v1/models", headers=AUTH)
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "api_key_not_configured"
    with api.open(PETROS_API_KEYS="", PETROS_ENVIRONMENT="development") as client:
        assert client.get("/v1/models", headers=AUTH).status_code == 401
    with api.open(
        PETROS_API_KEYS="",
        PETROS_ENVIRONMENT="development",
        PETROS_ALLOW_ANONYMOUS="true",
    ) as client:
        assert client.get("/v1/models").status_code == 200


def test_allow_anonymous_defaults_to_open() -> None:
    from app.config import Settings

    assert Settings.model_fields["allow_anonymous"].default is True


def test_gateway_works_without_any_key_when_anonymous_is_allowed(stub: Any, api: Any) -> None:
    with api.open(PETROS_API_KEYS="", PETROS_ALLOW_ANONYMOUS="true") as client:
        models = client.get("/v1/models")
        assert models.status_code == 200
        stub.queue("deepseek", {"content": "answered without a key"})
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "petros-auto",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 16,
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["petros"]["provider"] == "deepseek"
        assert body["petros"]["requested_model"] == "petros-auto"
        # An OpenAI SDK sends a placeholder key; the open gateway accepts it.
        stub.queue("deepseek", {"content": "placeholder ok"})
        sdk = client.post(
            "/v1/chat/completions",
            json={
                "model": "petros-auto",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 16,
            },
            headers={"Authorization": "Bearer sk-placeholder-key"},
        )
        assert sdk.status_code == 200, sdk.text
        usage = client.get("/admin/usage", headers=ADMIN).json()
        assert all(
            str(row["api_key_id"]).startswith("anonymous:") for row in usage["recent"]
        )


def test_anonymous_idempotency_scope_ignores_the_client_address() -> None:
    from app.main import _idempotency_scope

    # A retry can arrive from another address (NAT pool, mobile network); the
    # anonymous idempotency scope must not depend on the per-IP rate bucket.
    assert _idempotency_scope("anonymous:111111111111") == "anonymous"
    assert _idempotency_scope("anonymous:222222222222") == "anonymous"
    assert _idempotency_scope("a1b2c3d4e5f6") == "a1b2c3d4e5f6"


def test_anonymous_chat_idempotency_replays_the_first_answer(stub: Any, api: Any) -> None:
    with api.open(PETROS_API_KEYS="", PETROS_ALLOW_ANONYMOUS="true") as client:
        stub.queue("deepseek", {"content": "answered once"})
        headers = {"Idempotency-Key": "anon-idem-0001"}
        payload = {
            "model": "deepseek-flash",
            "messages": [{"role": "user", "content": "once please"}],
            "max_tokens": 16,
        }
        first = client.post("/v1/chat/completions", json=payload, headers=headers)
        assert first.status_code == 200, first.text
        second = client.post("/v1/chat/completions", json=payload, headers=headers)
        assert second.status_code == 200, second.text
        assert second.headers.get("idempotency-replayed") == "true"
        assert second.json()["id"] == first.json()["id"]
        assert len(stub.requests) == 1


def test_admin_endpoints_need_the_admin_token_and_fail_closed(stub: Any, api: Any) -> None:
    with api.open() as client:
        for path in ("/admin/usage", "/admin/health"):
            missing = client.get(path)
            assert missing.status_code == 401
            assert missing.json()["error"]["code"] == "admin_token_required"
            wrong = client.get(path, headers={"X-Admin-Token": "wrong-admin"})
            assert wrong.status_code == 403
            assert wrong.json()["error"]["code"] == "admin_token_rejected"
            # a consumer API key is not an admin credential
            consumer = client.get(path, headers=AUTH)
            assert consumer.status_code == 401
            allowed = client.get(path, headers=ADMIN)
            assert allowed.status_code == 200
    with api.open(PETROS_ADMIN_TOKEN="") as client:
        closed = client.get("/admin/usage", headers=ADMIN)
        assert closed.status_code == 401
        assert closed.json()["error"]["code"] == "admin_token_not_configured"
    with api.open() as client:
        # the admin token is not a consumer API key
        as_bearer = client.get("/v1/models", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        assert as_bearer.status_code == 401


def test_no_secret_reaches_responses_logs_or_health(stub: Any, api: Any, caplog: Any) -> None:
    caplog.set_level(logging.DEBUG)
    with api.open() as client:
        chat = client.post(
            "/v1/chat/completions",
            json={
                "model": "petros-auto",
                "messages": [{"role": "user", "content": "tell me nothing secret"}],
                "max_tokens": 32,
            },
            headers=AUTH,
        )
        assert chat.status_code == 200, chat.text
        models = client.get("/v1/models", headers=AUTH)
        health = client.get("/health")
        admin_usage = client.get("/admin/usage", headers=ADMIN)
        admin_health = client.get("/admin/health", headers=ADMIN)
        texts = [
            chat.text,
            models.text,
            health.text,
            admin_usage.text,
            admin_health.text,
        ]
        for secret in (API_KEY, ADMIN_TOKEN, NVIDIA_KEY, DEEPSEEK_KEY):
            for text in texts:
                assert secret not in text
        assert "nvapi-" not in " ".join(texts)
        assert "sk-deepseek" not in " ".join(texts)
        # the key was still sent to the chosen upstream in its Authorization header
        assert any(
            item["authorization"] in (f"Bearer {DEEPSEEK_KEY}", f"Bearer {NVIDIA_KEY}")
            for item in stub.requests
        )
    app_log = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith("app.")
    )
    for secret in (API_KEY, ADMIN_TOKEN, NVIDIA_KEY, DEEPSEEK_KEY):
        assert secret not in app_log
