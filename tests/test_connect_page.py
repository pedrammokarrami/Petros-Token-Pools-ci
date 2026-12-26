"""The /get-ai local server page, its service worker and operator endpoint."""

from __future__ import annotations

from typing import Any

from conftest import ADMIN, API_KEY


def test_get_ai_page_is_served_minimal_bilingual_and_secret_free(stub: Any, api: Any) -> None:
    with api.open() as client:
        for path in ("/get-ai", "/get-ai/"):
            response = client.get(path)
            assert response.status_code == 200, response.text
            assert response.headers["content-type"].startswith("text/html")
            assert response.headers.get("cache-control") == "no-store"
            text = response.text
            assert "Petros Token Pools" in text
            assert 'id="local-url"' in text
            assert 'id="local-key"' in text
            assert "/get-ai/sw.js" in text
            assert "pk_local_" in text
            assert "Your local Petros server" in text
            assert "سرور لوکال" in text
            assert 'id="admin-token"' not in text
            assert "/admin/connect" not in text
            assert API_KEY not in text
            assert "admin-test-token-0001" not in text


def test_connect_paths_redirect_to_get_ai(stub: Any, api: Any) -> None:
    with api.open() as client:
        for path in ("/connect", "/connect/", "/connect/get-ai", "/connect/get-ai/"):
            response = client.get(path, follow_redirects=False)
            assert response.status_code == 308
            assert response.headers.get("location") == "/get-ai"


def test_get_ai_service_worker_is_served_with_scope_header(stub: Any, api: Any) -> None:
    with api.open() as client:
        response = client.get("/get-ai/sw.js")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/javascript")
        assert response.headers.get("service-worker-allowed") == "/get-ai"
        assert response.headers.get("cache-control") == "no-cache"
        text = response.text
        assert "petros-local-config" in text
        assert "/get-ai/u/" in text
        assert "chat/completions" in text
        assert "petros-auto" in text
        assert API_KEY not in text


def test_root_serves_the_local_page_to_browsers_and_json_to_api_clients(stub: Any, api: Any) -> None:
    with api.open() as client:
        browser = client.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
        assert browser.status_code == 200
        assert browser.headers["content-type"].startswith("text/html")
        assert "accept" in browser.headers.get("vary", "").lower()
        assert 'id="local-url"' in browser.text

        api_client = client.get("/")
        assert api_client.status_code == 200
        body = api_client.json()
        assert body["api_base"] == "/v1"
        assert body["connect"] == "/get-ai"
        assert "accept" in api_client.headers.get("vary", "").lower()


def test_admin_connect_requires_admin_token_and_returns_connection_details(stub: Any, api: Any) -> None:
    with api.open() as client:
        assert client.get("/admin/connect").status_code == 401
        wrong = client.get("/admin/connect", headers={"X-Admin-Token": "wrong-admin"})
        assert wrong.status_code == 403

        allowed = client.get("/admin/connect", headers=ADMIN)
        assert allowed.status_code == 200, allowed.text
        body = allowed.json()
        assert body["ok"] is True
        assert body["api_base"] == "/v1"
        assert body["api_key"] == API_KEY
        assert body["env_key_count"] == 1
        assert body["default_model"] == "petros-auto"
        assert body["managed_keys"] == []
        assert "petros-auto" in body["models"]
        assert "deepseek-flash" in body["models"]
        assert "nvapi-test" not in allowed.text
        assert "sk-deepseek" not in allowed.text


def test_admin_connect_without_env_key_returns_an_empty_key(stub: Any, api: Any) -> None:
    with api.open(PETROS_API_KEYS="") as client:
        body = client.get("/admin/connect", headers=ADMIN).json()
        assert body["api_key"] == ""
        assert body["env_key_count"] == 0
        assert body["managed_keys"] == []
        assert "petros-auto" in body["models"]


def test_admin_connect_lists_managed_key_metadata_only(stub: Any, api: Any) -> None:
    with api.open() as client:
        created = client.post("/admin/keys", json={"label": "Connect page test"}, headers=ADMIN)
        assert created.status_code == 201, created.text
        key = created.json()["key"]
        body = client.get("/admin/connect", headers=ADMIN).json()
        assert body["api_key"] == API_KEY
        labels = [item["label"] for item in body["managed_keys"]]
        assert "Connect page test" in labels
        assert key not in str(body["managed_keys"])


def test_connect_routes_stay_out_of_the_public_openapi_schema(stub: Any, api: Any) -> None:
    with api.open() as client:
        schema = client.get("/v1/openapi.json").json()
        assert "/get-ai" not in schema["paths"]
        assert "/get-ai/sw.js" not in schema["paths"]
        assert "/connect" not in schema["paths"]
        assert "/admin/connect" not in schema["paths"]
