"""Petros Token Pools — Python example with the official OpenAI SDK.

Install: pip install openai
Run: PETROS_BASE_URL=http://127.0.0.1:8080 PETROS_API_KEY=pk_... python examples/python_openai_sdk.py
"""

from __future__ import annotations

import os

from openai import OpenAI


def main() -> None:
    base_url = os.environ.get("PETROS_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
    api_key = os.environ.get("PETROS_API_KEY", "")
    if not api_key:
        raise SystemExit("Set PETROS_API_KEY to your Petros API key")

    client = OpenAI(base_url=f"{base_url}/v1", api_key=api_key)

    print("models:", [model.id for model in client.models.list().data])

    answer = client.chat.completions.create(
        model="petros-auto",
        messages=[{"role": "user", "content": "Hello Petros"}],
        max_tokens=128,
    )
    print("answer:", answer.choices[0].message.content)
    print("usage:", answer.usage)

    stream = client.chat.completions.create(
        model="petros-auto",
        messages=[{"role": "user", "content": "Count from 1 to 5."}],
        max_tokens=128,
        stream=True,
    )
    pieces: list[str] = []
    for chunk in stream:
        if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
            pieces.append(chunk.choices[0].delta.content)
    print("streamed:", "".join(pieces))


if __name__ == "__main__":
    main()
