"""Petros Token Pools — plain Python example with httpx (no SDK needed).

Run: PETROS_BASE_URL=http://127.0.0.1:8080 PETROS_API_KEY=pk_... python examples/python_httpx.py
"""

from __future__ import annotations

import json
import os

import httpx


def main() -> None:
    base_url = os.environ.get("PETROS_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
    api_key = os.environ.get("PETROS_API_KEY", "")
    if not api_key:
        raise SystemExit("Set PETROS_API_KEY to your Petros API key")
    headers = {"Authorization": f"Bearer {api_key}"}

    with httpx.Client(base_url=base_url, headers=headers, timeout=120.0) as client:
        models = client.get("/v1/models")
        print("models:", [item["id"] for item in models.json()["data"]])

        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "petros-auto",
                "messages": [{"role": "user", "content": "Hello Petros"}],
                "max_tokens": 128,
            },
        )
        print("status:", response.status_code)
        print(json.dumps(response.json(), ensure_ascii=False, indent=2))

        with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "petros-auto",
                "stream": True,
                "messages": [{"role": "user", "content": "Count from 1 to 5."}],
                "max_tokens": 128,
            },
        ) as stream:
            text = ""
            for line in stream.iter_lines():
                if not line.startswith("data: "):
                    continue
                data = line[6:].strip()
                if data == "[DONE]":
                    break
                try:
                    event = json.loads(data)
                except json.JSONDecodeError:
                    continue
                choices = event.get("choices") or []
                if choices and isinstance(choices[0].get("delta"), dict):
                    text += choices[0]["delta"].get("content") or ""
            print("streamed:", text)


if __name__ == "__main__":
    main()
