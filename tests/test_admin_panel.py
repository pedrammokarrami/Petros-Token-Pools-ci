"""Management panel, managed API keys, runtime quotas and media content parts."""

from __future__ import annotations

import json
import time
from typing import Any

from conftest import ADMIN, AUTH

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


def _health(client: Any) -> dict[str, Any]:
    body = client.get("/admin/health", headers=ADMIN).json()
    return {item["provider"]: item for item in body["providers"]}


def test_admin_panel_page_is_public_shell_with_no_secret(stub: Any, api: Any) -> None:
    with api.open() as client:
        for path in ("/admin", "/admin/"):
            response = client.get(path)
            assert response.status_code == 200, response.text
            assert response.headers["content-type"].startswith("text/html")
            text = response.text
            assert "Petros Token Pools" in text
            assert "Operator sign in" in text
            assert "/admin/chat" in text
            for secret in ("sk-petros-test-key-0001", "admin-test-token-0001", "nvapi-test"):
                assert secret not in text


def test_managed_api_keys_create_use_list_and_revoke(stub: Any, api: Any) -> None:
    with api.open() as client:
        created = client.post("/admin/keys", json={"label": "Aigameria site"}, headers=ADMIN)
        assert created.status_code == 201, created.text
        body = created.json()
        key = body["key"]
        record = body["record"]
        assert key.startswith("pk_live_")
        assert record["label"] == "Aigameria site"
        assert record["id"] == record["id"][:12]
        assert key not in json.dumps(record)
        assert record["prefix"] == key[:12]

        unauthorized = client.post("/admin/keys", json={"label": "x"})
        assert unauthorized.status_code == 401

        used = _chat(client, headers={"Authorization": f"Bearer {key}"})
        assert used.status_code == 200, used.text
        usage = client.get("/admin/usage", headers=ADMIN).json()
        assert usage["recent"][-1]["api_key_id"] == record["id"]

        listed = client.get("/admin/keys", headers=ADMIN)
        assert listed.status_code == 200
        assert key not in listed.text  # only the prefix is shown
        assert listed.json()["keys"][0]["label"] == "Aigameria site"
        assert listed.json()["env_key_count"] == 1

        revoked = client.delete(f"/admin/keys/{record['id']}", headers=ADMIN)
        assert revoked.status_code == 200 and revoked.json()["revoked"] == record["id"]
        after = _chat(client, headers={"Authorization": f"Bearer {key}"})
        assert after.status_code == 401 and after.json()["error"]["code"] == "invalid_api_key"
        missing = client.delete("/admin/keys/no-such-key-id", headers=ADMIN)
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "key_not_found"


def test_managed_key_works_without_env_keys_but_closed_when_nothing_matches(stub: Any, api: Any) -> None:
    with api.open(PETROS_API_KEYS="") as client:
        created = client.post("/admin/keys", json={"label": "Code Studio"}, headers=ADMIN)
        key = created.json()["key"]
        ok = _chat(client, headers={"Authorization": f"Bearer {key}"})
        assert ok.status_code == 200, ok.text
        wrong = _chat(client, headers={"Authorization": "Bearer pk_live_wrong-key-value"})
        assert wrong.status_code == 401
        assert wrong.json()["error"]["code"] == "api_key_not_configured"


def test_runtime_quota_override_applies_and_clears(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="pollinations,duckduckgo",
        PETROS_POLLINATIONS_ENABLED="true",
        PETROS_DUCKDUCKGO_ENABLED="true",
    ) as client:
        set_limits = client.put(
            "/admin/quotas",
            json={"updates": {"pollinations": {"requests": 1}}},
            headers=ADMIN,
        )
        assert set_limits.status_code == 200, set_limits.text
        quotas = {row["provider"]: row for row in set_limits.json()["quotas"]}
        assert quotas["pollinations"]["requests"] == 1
        assert quotas["pollinations"]["requests_override"] is True

        first = _chat(client)
        assert first.status_code == 200 and first.json()["petros"]["provider"] == "pollinations"
        second = _chat(client)
        assert second.status_code == 200 and second.json()["petros"]["provider"] == "duckduckgo"
        health = _health(client)
        assert health["pollinations"]["daily_quota"]["requests_limit"] == 1

        cleared = client.put(
            "/admin/quotas",
            json={"updates": {"pollinations": {"requests": None}}},
            headers=ADMIN,
        )
        assert cleared.status_code == 200
        quotas = {row["provider"]: row for row in cleared.json()["quotas"]}
        assert quotas["pollinations"]["requests_override"] is False
        third = _chat(client)
        assert third.status_code == 200 and third.json()["petros"]["provider"] == "pollinations"

        bad_provider = client.put(
            "/admin/quotas", json={"updates": {"nope": {"requests": 1}}}, headers=ADMIN
        )
        assert bad_provider.status_code == 400
        bad_value = client.put(
            "/admin/quotas", json={"updates": {"pollinations": {"requests": -2}}}, headers=ADMIN
        )
        assert bad_value.status_code == 400


def test_circuit_reset_endpoint_closes_an_open_circuit(stub: Any, api: Any) -> None:
    stub.queue("deepseek", {"mode": "error", "status": 503, "message": "down"})
    with api.open(PETROS_MAX_ATTEMPTS="1") as client:
        failed = _chat(client)
        assert failed.status_code == 502, failed.text
        health = _health(client)
        model = next(
            item for item in health["deepseek"]["models"] if item["model"] == "deepseek-flash"
        )
        assert model["status"] == "degraded"
        assert model["circuit_open_until"] > time.time()

        reset = client.post(
            "/admin/circuits/reset", json={"provider": "deepseek"}, headers=ADMIN
        )
        assert reset.status_code == 200 and reset.json()["reset"] == ["deepseek"]
        health = _health(client)
        model = next(
            item for item in health["deepseek"]["models"] if item["model"] == "deepseek-flash"
        )
        assert model["status"] == "unverified"
        assert model["circuit_open_until"] == 0.0

        recovered = _chat(client)
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["petros"]["provider"] == "deepseek"

        bad = client.post("/admin/circuits/reset", json={"provider": "nope"}, headers=ADMIN)
        assert bad.status_code == 400
        all_reset = client.post("/admin/circuits/reset", json={}, headers=ADMIN)
        assert all_reset.status_code == 200
        assert "deepseek" in all_reset.json()["reset"]


def test_admin_playground_chat_records_an_operator_request(stub: Any, api: Any) -> None:
    with api.open() as client:
        response = client.post(
            "/admin/chat",
            json={
                "model": "petros-auto",
                "messages": [{"role": "user", "content": "hello from the panel"}],
                "max_tokens": 32,
            },
            headers=ADMIN,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["choices"][0]["message"]["content"] == "stub-deepseek: hello from the panel"
        assert body["petros"]["provider"] == "deepseek"
        usage = client.get("/admin/usage", headers=ADMIN).json()
        assert usage["recent"][-1]["api_key_id"] == "admin"
        unauthenticated = client.post(
            "/admin/chat", json={"messages": [{"role": "user", "content": "x"}]}
        )
        assert unauthenticated.status_code == 401
        streaming = client.post(
            "/admin/chat",
            json={"messages": [{"role": "user", "content": "x"}], "stream": True},
            headers=ADMIN,
        )
        assert streaming.status_code == 400


def test_image_and_audio_content_parts_reach_openai_compatible_providers(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="gemini",
        PETROS_GEMINI_API_KEY="gemini-test-key-0001",
        PETROS_GEMINI_MODELS="gemini-2.5-flash",
    ) as client:
        stub.queue("gemini", {"mode": "ok", "content": "vision answer"})
        content = [
            {"type": "text", "text": "what is in this screenshot?"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUFBQQ=="}},
        ]
        response = _chat(
            client, messages=[{"role": "user", "content": content}], model="gemini-2.5-flash"
        )
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "vision answer"
        sent = stub.requests[-1]["body"]["messages"][0]["content"]
        assert isinstance(sent, list)
        assert sent[0] == {"type": "text", "text": "what is in this screenshot?"}
        assert sent[1]["type"] == "image_url"
        assert sent[1]["image_url"]["url"] == "data:image/png;base64,QUFBQQ=="

        stub.queue("gemini", {"mode": "ok", "content": "heard"})
        audio = [
            {"type": "text", "text": "write the words"},
            {"type": "input_audio", "input_audio": {"data": "QUFBQQ==", "format": "wav"}},
        ]
        second = _chat(client, messages=[{"role": "user", "content": audio}])
        assert second.status_code == 200, second.text
        sent = stub.requests[-1]["body"]["messages"][0]["content"]
        assert sent[1] == {"type": "input_audio", "input_audio": {"data": "QUFBQQ==", "format": "wav"}}

        stub.queue("gemini", {"mode": "ok", "content": "text only"})
        text_parts = [
            {"type": "text", "text": "first line"},
            {"type": "text", "text": "second line"},
        ]
        third = _chat(client, messages=[{"role": "user", "content": text_parts}])
        assert third.status_code == 200
        assert stub.requests[-1]["body"]["messages"][0]["content"] == "first line\nsecond line"


def test_keyless_sites_take_text_and_aifreeforever_takes_the_image_file(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="duckduckgo,aifreeforever",
        PETROS_DUCKDUCKGO_ENABLED="true",
        PETROS_AIFREE_ENABLED="true",
    ) as client:
        content = [
            {"type": "text", "text": "describe the HUD"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUFBQQ=="}},
        ]
        first = _chat(client, messages=[{"role": "user", "content": content}])
        assert first.status_code == 200, first.text
        assert first.json()["petros"]["provider"] == "duckduckgo"
        chat_call = [item for item in stub.requests if item["path"].endswith("/chat")][-1]
        assert chat_call["body"]["messages"][0]["content"] == "describe the HUD"

        stub.queue(
            "duckduckgo",
            {"status_mode": "header"},
            {"mode": "error", "status": 503, "message": "ddg down"},
        )
        second = _chat(client, messages=[{"role": "user", "content": content}])
        assert second.status_code == 200, second.text
        assert second.json()["petros"]["provider"] == "aifreeforever"
        aifree_call = [item for item in stub.requests if "aifreeforever" in item["path"]][-1]
        assert aifree_call["body"]["question"] == "describe the HUD"
        assert aifree_call["body"]["file"]["data"] == "QUFBQQ=="
        assert aifree_call["body"]["file"]["type"] == "image/png"


def test_media_content_validation_errors_are_openai_400(stub: Any, api: Any) -> None:
    with api.open() as client:
        cases = [
            [{"type": "image_url", "image_url": {"url": "x"}}],
            [{"type": "image_url", "image_url": "not-an-object"}],
            [{"type": "input_audio", "input_audio": {"data": "", "format": "wav"}}],
            [{"type": "video_url", "video_url": {"url": "ftp://example.com/v.mp4"}}],
            [{"type": "mystery", "value": 1}],
            [{"type": "text", "text": "   "}],
        ]
        for content in cases:
            response = _chat(client, messages=[{"role": "user", "content": content}])
            assert response.status_code == 400, (content, response.text)
            error = response.json()["error"]
            assert error["type"] == "invalid_request_error"
            assert error["param"] == "messages[0].content"
        assert stub.requests == []


def test_media_body_over_one_mebibyte_is_accepted(stub: Any, api: Any) -> None:
    with api.open(
        **KEYLESS_ENV,
        PETROS_PROVIDER_ORDER="gemini",
        PETROS_GEMINI_API_KEY="gemini-test-key-0001",
        PETROS_GEMINI_MODELS="gemini-2.5-flash",
    ) as client:
        stub.queue("gemini", {"mode": "ok", "content": "big image ok"})
        big = "A" * 1_100_000
        content = [
            {"type": "text", "text": "look"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + big}},
        ]
        response = _chat(client, messages=[{"role": "user", "content": content}])
        assert response.status_code == 200, response.status_code
        assert response.json()["choices"][0]["message"]["content"] == "big image ok"
        sent = stub.requests[-1]["body"]["messages"][0]["content"]
        assert len(sent[1]["image_url"]["url"]) > 1_000_000
