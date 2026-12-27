"""Public API surface: index, docs, CORS and managed consumer keys."""

from __future__ import annotations

from typing import Any

from conftest import ADMIN, AUTH


def test_v1_index_and_docs_are_public(api: Any) -> None:
    with api.open(PETROS_PROVIDER_ORDER="kilo,pollinations,aihorde,freecode") as client:
        index = client.get("/v1")
        assert index.status_code == 200
        body = index.json()
        assert body["object"] == "petros.api"
        assert body["api_base"] == "/v1"
        assert body["endpoints"]["chat_completions"] == "POST /v1/chat/completions"
        assert body["endpoints"]["messages"] == "POST /v1/messages"
        assert body["endpoints"]["models"] == "GET /v1/models"
        assert body["endpoints"]["docs"] == "/v1/docs"
        policy = body["routing_policy"]
        assert policy["primary_provider"] == "kilo"
        assert policy["auto_order"] == ["kilo", "pollinations", "aihorde", "freecode"]
        assert policy["fallbacks"] == ["pollinations", "aihorde", "freecode"]
        assert "greeting_fast_path" in policy

        docs = client.get("/v1/docs")
        assert docs.status_code == 200
        assert "/v1/openapi.json" in docs.text
        assert "Petros Token Pools" in docs.text

        schema = client.get("/v1/openapi.json")
        assert schema.status_code == 200
        schema_body = schema.json()
        description = schema_body["info"]["description"]
        assert "Kilo Gateway" in description
        assert "/v1/messages" in description
        assert "Pollinations" in description
        paths = schema_body["paths"]
        assert "/v1" in paths
        assert "/v1/chat/completions" in paths
        assert "/v1/models" in paths
        assert not any(path.startswith("/admin") for path in paths)
        assert not any(path.startswith("/ai-admin") for path in paths)


def test_v1_requires_bearer_key_with_openai_error(api: Any) -> None:
    with api.open() as client:
        response = client.get("/v1/models")
        assert response.status_code == 401
        error = response.json()["error"]
        assert error["type"] == "invalid_request_error"
        assert error["code"] == "invalid_api_key"


def test_cors_allows_browser_clients_with_bearer_auth(api: Any) -> None:
    with api.open() as client:
        preflight = client.options(
            "/v1/chat/completions",
            headers={
                "Origin": "https://external.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        assert preflight.status_code in (200, 204), preflight.text
        assert preflight.headers.get("access-control-allow-origin") == "*"
        allowed = (preflight.headers.get("access-control-allow-headers") or "").lower()
        assert "authorization" in allowed
        assert "content-type" in allowed

        response = client.get("/v1/models", headers={**AUTH, "Origin": "https://external.example"})
        assert response.status_code == 200
        assert response.headers.get("access-control-allow-origin") == "*"
        exposed = (response.headers.get("access-control-expose-headers") or "").lower()
        assert "x-request-id" in exposed


def test_cors_origin_list_can_be_restricted(api: Any) -> None:
    with api.open(PETROS_CORS_ORIGINS="https://app.example") as client:
        allowed = client.options(
            "/v1/models",
            headers={
                "Origin": "https://app.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert allowed.status_code in (200, 204)
        assert allowed.headers.get("access-control-allow-origin") == "https://app.example"

        other = client.get("/v1/models", headers={**AUTH, "Origin": "https://other.example"})
        assert other.status_code == 200
        assert "access-control-allow-origin" not in other.headers


def test_public_api_accepts_a_managed_customer_key(api: Any) -> None:
    with api.open() as client:
        created = client.post("/admin/keys", json={"label": "External app"}, headers=ADMIN)
        assert created.status_code == 201, created.text
        key = created.json()["key"]
        assert key.startswith("pk_live_")
        headers = {"Authorization": f"Bearer {key}"}

        models = client.get("/v1/models", headers=headers)
        assert models.status_code == 200, models.text

        api.stub.queue("deepseek", {"mode": "ok", "content": "answered for the external app"})
        chat = client.post(
            "/v1/chat/completions",
            json={
                "model": "petros-auto",
                "messages": [{"role": "user", "content": "hello"}],
                "max_tokens": 16,
            },
            headers=headers,
        )
        assert chat.status_code == 200, chat.text
        assert chat.json()["choices"][0]["message"]["content"] == "answered for the external app"

        revoked = client.delete(f"/admin/keys/{created.json()['record']['id']}", headers=ADMIN)
        assert revoked.status_code == 200
        after = client.get("/v1/models", headers=headers)
        assert after.status_code == 401
