"""GrexLabs-backed first model router for ``petros-auto``.

Every automatic routing request first calls a keyless GrexLabs free model with
the task signal and the list of currently available Petros models. The router
model is instructed (by prompt) to choose the best model for the task, and its
choice becomes the first candidate; existing Petros failover stays as fallback.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .config import Settings
from .utils import redact_secrets

log = logging.getLogger(__name__)

ROUTER_SYSTEM_PROMPT = """You are the routing model (router) inside Petros Token Pools. You do not answer the user's task yourself: you MUST choose the single BEST target model for the task from ALLOWED_MODELS.

Evaluate every request carefully before answering:
1. Coding, debugging, refactoring, SQL, shell, tool calling or multi-file changes: choose the strongest coding/reasoning model in ALLOWED_MODELS (prefer models with explicit coding/reasoning/tool capabilities and flagship names; never pick a weak fast model for code).
2. Math, logic, planning or deep analysis: choose the strongest reasoning model available.
3. Image, video or audio input: choose a model whose capabilities support that media; when none is explicitly marked, choose the strongest multimodal-capable model name.
4. Long technical writing or complicated questions: choose the highest-quality model.
5. Only for truly trivial tasks (greetings, one-word answers, simple translation, short summary) may you pick a faster/cheaper chat model.
6. If tools are present in TASK_SIGNAL, prefer a tool-capable model and the strongest model when the task is agentic.
7. Never choose a model just because it appears first or is cheapest; compare every ALLOWED_MODELS entry and choose the best fit for this specific task.
8. Only choose an exact id from ALLOWED_MODELS. Never invent or modify an id.

Return ONLY one valid JSON object with no markdown and no extra text:
{"model":"<exact id from ALLOWED_MODELS>","reason":"<short reason, max 20 words>"}"""


@dataclass
class RouterDecision:
    provider: str = "grexlabs"
    model: str = ""
    selected_model: str = ""
    selected_provider: str = ""
    reason: str = ""
    elapsed_ms: int = 0
    fallback: bool = True
    error_class: str = ""

    def meta(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "selected_model": self.selected_model,
            "selected_provider": self.selected_provider,
            "reason": self.reason,
            "elapsed_ms": int(self.elapsed_ms),
            "fallback": bool(self.fallback),
            "error_class": self.error_class,
        }


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: List[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)
    if isinstance(value, dict) and isinstance(value.get("text"), str):
        return str(value["text"])
    return ""


def _task_signal(
    messages: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]]
) -> Dict[str, Any]:
    has_image = has_video = has_audio = False
    user_texts: List[str] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                kind = part.get("type")
                if kind == "image_url":
                    has_image = True
                elif kind == "video_url":
                    has_video = True
                elif kind == "input_audio":
                    has_audio = True
        if str(message.get("role") or "") == "user":
            text = _content_text(content).strip()
            if text:
                user_texts.append(text)
    tool_names: List[str] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if isinstance(tool.get("function"), dict) else {}
        name = function.get("name") or tool.get("name")
        if isinstance(name, str) and name.strip():
            tool_names.append(name.strip())
    latest = user_texts[-1] if user_texts else ""
    previous = user_texts[-2] if len(user_texts) > 1 else ""
    return {
        "has_image": has_image,
        "has_video": has_video,
        "has_audio": has_audio,
        "has_tools": bool(tools),
        "tool_names": tool_names[:20],
        "message_count": len(messages or []),
        "latest_user_text": latest[:1600],
        "previous_user_text": previous[:400],
    }


def build_router_prompt(
    candidates: List[Dict[str, Any]],
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
) -> str:
    model_lines: List[str] = []
    for candidate in candidates:
        model_id = str(candidate.get("model") or "").strip()
        if not model_id:
            continue
        capabilities = candidate.get("capabilities") or {}
        line = (
            f"- id: {model_id} | provider: {candidate.get('provider', '')}"
            f" | capabilities: {json.dumps(capabilities, ensure_ascii=False, sort_keys=True)}"
        )
        if candidate.get("registry"):
            line += f" | registry: {candidate['registry']}"
        if candidate.get("title"):
            line += f" | provider_title: {candidate['title']}"
        model_lines.append(line)
    signal = _task_signal(messages, tools)
    return (
        "ALLOWED_MODELS (choose exactly one id; copy it character-for-character):\n"
        + "\n".join(model_lines)
        + "\n\nTASK_SIGNAL:\n"
        + json.dumps(signal, ensure_ascii=False, indent=2)
        + "\n\nChoose the SINGLE BEST target model for this task from ALLOWED_MODELS. "
        "Return ONLY the JSON object described in your instructions."
    )


def parse_router_choice(content: str, allowed_ids: List[str]) -> Tuple[str, str]:
    """(model_id, reason) from a router reply; model_id is validated against allowed_ids."""
    text = str(content or "").strip()
    if not text or not allowed_ids:
        return "", ""
    candidate = text
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        candidate = fenced.group(1).strip()
    data: Optional[Dict[str, Any]] = None
    for body in (candidate, text):
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                data = parsed
                break
        except Exception:  # noqa: BLE001
            pass
        match = re.search(r"\{.*\}", body, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, dict):
                    data = parsed
                    break
            except Exception:  # noqa: BLE001
                pass
    selected = ""
    reason = ""
    if isinstance(data, dict):
        for key in ("model", "model_id", "selected_model", "choice", "target"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                selected = value.strip()
                break
        for key in ("reason", "why", "rationale"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                reason = value.strip()[:240]
                break
    if not selected:
        for model_id in sorted(allowed_ids, key=len, reverse=True):
            if model_id in text:
                selected = model_id
                break
    if selected in allowed_ids:
        return selected, reason
    normalized = selected.lower().strip().strip("\"'`.,;:")
    mapping = {model_id.lower(): model_id for model_id in allowed_ids}
    if normalized in mapping:
        return mapping[normalized], reason
    for model_id in sorted(allowed_ids, key=len, reverse=True):
        pattern = (
            r"(?<![A-Za-z0-9._/:\-])"
            + re.escape(model_id)
            + r"(?![A-Za-z0-9._/:\-])"
        )
        if re.search(pattern, text, re.IGNORECASE):
            return model_id, reason
        if normalized and len(model_id) >= 3 and model_id.lower() in normalized:
            return model_id, reason
    return "", reason


class GrexLabsRouter:
    """Calls a keyless GrexLabs free model as Petros's first routing model."""

    provider = "grexlabs"

    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        self.settings = settings
        self.client = client

    @property
    def enabled(self) -> bool:
        return bool(self.settings.router_enabled)

    @property
    def base(self) -> str:
        return (self.settings.router_base or "https://www.grexlabs.in/api/v1").strip().rstrip("/")

    @property
    def model_name(self) -> str:
        return (self.settings.router_model or "deepseek/deepseek-v4:free").strip()

    def _headers(self) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "petros-token-pools-router/1.0",
        }
        api_key = (self.settings.router_api_key or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _failure(
        self, decision: RouterDecision, started: float, error_class: str, status: int = 0
    ) -> RouterDecision:
        decision.elapsed_ms = int((time.perf_counter() - started) * 1000)
        decision.fallback = True
        decision.error_class = error_class
        log.info(
            "router provider=%s model=%s selected=%s selected_provider=%s fallback=true "
            "status=%s elapsed_ms=%s error_class=%s",
            decision.provider,
            decision.model,
            decision.selected_model or "-",
            decision.selected_provider or "-",
            status,
            decision.elapsed_ms,
            error_class,
        )
        return decision

    async def select(
        self,
        *,
        candidates: List[Dict[str, Any]],
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        timeout: Optional[float] = None,
    ) -> RouterDecision:
        started = time.perf_counter()
        decision = RouterDecision(provider=self.provider, model=self.model_name, fallback=True)
        if not self.enabled:
            return self._failure(decision, started, "disabled")
        allowed: List[str] = []
        for candidate in candidates:
            model_id = str(candidate.get("model") or "").strip()
            if model_id and model_id not in allowed:
                allowed.append(model_id)
        if not allowed:
            return self._failure(decision, started, "no_candidates")
        prompt = build_router_prompt(candidates, messages, tools)
        payload = {
            "model": self.model_name,
            "messages": [
                {"role": "system", "content": ROUTER_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0,
            "max_tokens": max(32, min(int(self.settings.router_max_tokens or 256), 2048)),
            "stream": False,
        }
        default_timeout = float(self.settings.router_timeout or 15.0)
        limit = max(1.0, min(float(timeout or default_timeout), default_timeout))
        try:
            response = await self.client.post(
                self.base + "/chat/completions",
                json=payload,
                headers=self._headers(),
                timeout=httpx.Timeout(limit, connect=min(5.0, limit)),
            )
        except httpx.TimeoutException:
            return self._failure(decision, started, "timeout")
        except Exception as exc:  # noqa: BLE001
            log.debug("router transport error: %s", redact_secrets(str(exc)[:200]))
            return self._failure(decision, started, "network")
        decision.elapsed_ms = int((time.perf_counter() - started) * 1000)
        if response.status_code >= 400:
            if response.status_code == 429:
                error_class = "rate_limited"
            elif response.status_code in (401, 403):
                error_class = "auth"
            elif response.status_code == 408:
                error_class = "timeout"
            elif response.status_code >= 500:
                error_class = "server_error"
            else:
                error_class = "http_error"
            return self._failure(decision, started, error_class, response.status_code)
        try:
            data = response.json()
        except Exception:  # noqa: BLE001
            data = {}
        if not isinstance(data, dict):
            data = {}
        content = ""
        choices = data.get("choices") if isinstance(data.get("choices"), list) else []
        if choices and isinstance(choices[0], dict):
            message = choices[0].get("message") if isinstance(choices[0].get("message"), dict) else {}
            content = _content_text(message.get("content"))
        selected, reason = parse_router_choice(content, allowed)
        if not selected:
            decision.reason = redact_secrets(reason)[:200]
            return self._failure(decision, started, "invalid_choice", response.status_code)
        provider = next(
            (
                str(candidate.get("provider") or "")
                for candidate in candidates
                if str(candidate.get("model") or "") == selected
            ),
            "",
        )
        decision.selected_model = selected
        decision.selected_provider = provider
        decision.reason = redact_secrets(reason)[:200]
        decision.fallback = False
        decision.error_class = ""
        decision.elapsed_ms = int((time.perf_counter() - started) * 1000)
        log.info(
            "router provider=%s model=%s selected=%s selected_provider=%s fallback=false "
            "status=%s elapsed_ms=%s",
            decision.provider,
            decision.model,
            decision.selected_model,
            decision.selected_provider or "-",
            response.status_code,
            decision.elapsed_ms,
        )
        return decision
