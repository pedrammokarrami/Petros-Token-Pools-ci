"""First-model router for ``petros-auto``, with router-model failover.

Every automatic routing request first asks a router model with the task signal
and the list of currently available Petros models. The router model is
instructed (by prompt) to choose the best model for the task, and its choice
becomes the first candidate; existing Petros failover stays as fallback.

The router itself is a chain of sources, not one model. If a router model fails
for any reason — network error, timeout, HTTP error, rate limit, auth, balance,
an empty answer or an invalid choice — the next router model is asked before
the request falls back to the provider order. Coding tasks prefer freecode.sh
(``https://freecode.sh/api/v1``) as the router model and as a route target; it
works without a key like the other keyless sites, and a source that refuses
hard (auth or balance) rests for a while instead of being asked every request.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .config import Settings
from .utils import redact_secrets

log = logging.getLogger(__name__)

FREECODE_BASE = "https://freecode.sh/api/v1"
FREECODE_DEFAULT_MODELS = "free,muse-ember,gpt-astra,ergo,gemini-neon"

ROUTER_SYSTEM_PROMPT = """You are the routing model (router) inside Petros Token Pools. You do not answer the user's task yourself: you MUST choose the single BEST target model for the task from ALLOWED_MODELS.

Evaluate every request carefully before answering:
1. Coding, debugging, refactoring, SQL, shell, tool calling or multi-file changes: when ALLOWED_MODELS lists a freecode model (provider: freecode, freecode.sh's coding models), choose it first; otherwise choose the strongest coding/reasoning model in ALLOWED_MODELS (prefer models with explicit coding/reasoning/tool capabilities and flagship names; never pick a weak fast model for code).
2. Math, logic, planning or deep analysis: choose the strongest reasoning model available.
3. Image, video or audio input: choose a model whose capabilities support that media; when none is explicitly marked, choose the strongest multimodal-capable model name.
4. Long technical writing or complicated questions: choose the highest-quality model.
5. Only for truly trivial tasks (greetings, one-word answers, simple translation, short summary) may you pick a faster/cheaper chat model.
6. If tools are present in TASK_SIGNAL, prefer a tool-capable model and the strongest model when the task is agentic.
7. Never choose a model just because it appears first or is cheapest; compare every ALLOWED_MODELS entry and choose the best fit for this specific task.
8. Only choose an exact id from ALLOWED_MODELS. Never invent or modify an id.

Return ONLY one valid JSON object with no markdown and no extra text:
{"model":"<exact id from ALLOWED_MODELS>","reason":"<short reason, max 20 words>"}"""

CODING_PATTERN = re.compile(
    r"(```|\bcode\b|\bcoding\b|\bfunction\b|\bclass\b|\bbug\b|\bdebug\b|\brefactor\b|"
    r"\bimplement\b|\bcompile\b|\bgithub\b|\bgit\b|\bpython\b|\bjavascript\b|"
    r"\btypescript\b|\bsql\b|\bshell\b|\bbash\b|\bregex\b|\bapi\b|\bhtml\b|\bcss\b|"
    r"\bcomponent\b|\bscript\b|\bunit test\b|\bstack trace\b|"
    r"\bکد\b|\bبرنامه\s*نویسی\b|\bدیباگ\b|\bتابع\b|\bخطا\b)",
    re.IGNORECASE,
)


@dataclass
class RouterSource:
    """One router model: an OpenAI-compatible endpoint and the model id on it."""

    provider: str
    base: str
    model: str
    api_key: str = ""
    coding: bool = False

    def meta(self) -> Dict[str, str]:
        return {"provider": self.provider, "model": self.model}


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
    attempts: int = 0
    tried: List[Dict[str, Any]] = field(default_factory=list)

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
            "attempts": int(self.attempts),
            "tried": list(self.tried),
        }


@dataclass
class _Choice:
    selected: str = ""
    reason: str = ""
    error_class: str = ""
    status: int = 0


def _split_csv(raw: str) -> List[str]:
    return [item.strip() for item in (raw or "").split(",") if item.strip()]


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
    coding = bool(tools) or bool(CODING_PATTERN.search(latest or "")) or bool(
        CODING_PATTERN.search(previous or "")
    )
    return {
        "has_image": has_image,
        "has_video": has_video,
        "has_audio": has_audio,
        "has_tools": bool(tools),
        "tool_names": tool_names[:20],
        "is_coding": coding,
        "message_count": len(messages or []),
        "latest_user_text": latest[:1600],
        "previous_user_text": previous[:400],
    }


def is_coding_request(
    messages: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]] = None
) -> bool:
    """Whether the request reads as a coding task (tools or code wording)."""
    return bool(_task_signal(messages, tools).get("is_coding"))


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


def _error_class_for_status(status: int) -> str:
    if status == 429:
        return "rate_limited"
    if status in (401, 403):
        return "auth"
    if status == 402:
        return "balance"
    if status == 408:
        return "timeout"
    if status >= 500:
        return "server_error"
    return "http_error"


class ModelRouter:
    """A chain of first routing models for ``petros-auto`` (GrexLabs first).

    Sources are tried in order until one returns a valid choice. Any failure
    (network, timeout, HTTP error, rate limit, auth, balance, empty answer or
    invalid choice) moves to the next source; when every source fails the
    request falls back to the provider order unchanged.
    """

    coding_provider = "freecode"
    # Router failures that mean "this source is not going to answer for a while".
    RESTING_CLASSES = {"auth", "balance", "http_error"}

    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        self.settings = settings
        self.client = client
        self._resting_until: Dict[str, float] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.settings.router_enabled)

    def _primary(self) -> RouterSource:
        return RouterSource(
            provider="grexlabs",
            base=(self.settings.router_base or "https://www.grexlabs.in/api/v1")
            .strip()
            .rstrip("/"),
            model=(self.settings.router_model or "deepseek/deepseek-v4:free").strip(),
            api_key=(self.settings.router_api_key or "").strip(),
        )

    def _freecode_key(self) -> str:
        return (
            (self.settings.freecode_api_key or "").strip()
            or (os.environ.get("FREECODE_API_KEY") or "").strip()
            or (os.environ.get("FREECODE_TOKEN") or "").strip()
        )

    def _freecode_source(self) -> Optional[RouterSource]:
        if not self.settings.freecode_enabled:
            return None
        models = _split_csv(self.settings.freecode_models or FREECODE_DEFAULT_MODELS)
        if not models:
            return None
        return RouterSource(
            provider=self.coding_provider,
            base=(self.settings.freecode_base or FREECODE_BASE).strip().rstrip("/"),
            model=models[0],
            api_key=self._freecode_key(),
            coding=True,
        )

    def _configured_sources(self) -> List[RouterSource]:
        """Router sources offered by the providers configured on this server."""
        sources: List[RouterSource] = []
        token = (
            (self.settings.pollinations_token or "").strip()
            or (os.environ.get("POLLINATIONS_TOKEN") or "").strip()
            or (os.environ.get("AIGAMERIA_POLLINATIONS_TOKEN") or "").strip()
        )
        if token:
            sources.append(
                RouterSource(
                    provider="pollinations_gateway",
                    base=(self.settings.pollinations_gateway_base or "").strip().rstrip("/"),
                    model=(self.settings.pollinations_gateway_model or "").strip(),
                    api_key=token,
                )
            )
        if self.settings.pollinations_enabled:
            base = (self.settings.pollinations_base or "").strip().rstrip("/")
            if base:
                sources.append(
                    RouterSource(
                        provider="pollinations",
                        base=base + "/openai",
                        model=(self.settings.pollinations_model or "openai-fast").strip(),
                        api_key=(self.settings.pollinations_token or "").strip(),
                    )
                )
        gateway_base = (
            (self.settings.free_gateway_base or "").strip()
            or (os.environ.get("FREE_LLM_BASE_URL") or "").strip()
        ).rstrip("/")
        gateway_models = _split_csv(self.settings.free_gateway_models)
        if gateway_base and gateway_models:
            sources.append(
                RouterSource(
                    provider="freegateway",
                    base=gateway_base,
                    model=gateway_models[0],
                    api_key=(
                        (self.settings.free_gateway_api_key or "").strip()
                        or (os.environ.get("FREE_LLM_API_KEY") or "").strip()
                    ),
                )
            )
        return [source for source in sources if source.base and source.model]

    def _explicit_sources(self) -> List[RouterSource]:
        """PETROS_ROUTER_CHAIN entries: ``name=base|model`` or ``name=base|model|KEY_ENV``."""
        sources: List[RouterSource] = []
        for entry in str(self.settings.router_chain or "").split(";"):
            item = entry.strip()
            if not item:
                continue
            name, sep, rest = item.partition("=")
            if not sep:
                name, rest = "", item
            parts = [part.strip() for part in rest.split("|")]
            if len(parts) < 2 or not parts[0] or not parts[1]:
                continue
            base, model = parts[0], parts[1]
            api_key = ""
            if len(parts) >= 3 and parts[2]:
                key_ref = parts[2]
                api_key = (
                    (os.environ.get(key_ref) or "").strip()
                    if re.fullmatch(r"[A-Z][A-Z0-9_]*", key_ref)
                    else key_ref
                )
            provider = name.strip() or "custom"
            sources.append(
                RouterSource(
                    provider=provider,
                    base=base.rstrip("/"),
                    model=model,
                    api_key=api_key,
                    coding=provider == self.coding_provider,
                )
            )
        return sources

    def sources(self) -> List[RouterSource]:
        """The router chain in default order: primary first, then every fallback."""
        primary = self._primary()
        chain: List[RouterSource] = [primary]
        seen = {(primary.base, primary.model)}

        def add(source: Optional[RouterSource]) -> None:
            if source is None or not source.base or not source.model:
                return
            key = (source.base, source.model)
            if key in seen:
                return
            seen.add(key)
            chain.append(source)

        for model in _split_csv(self.settings.router_fallback_models):
            add(
                RouterSource(
                    provider=primary.provider,
                    base=primary.base,
                    model=model,
                    api_key=primary.api_key,
                )
            )
        add(self._freecode_source())
        for source in self._explicit_sources():
            add(source)
        for source in self._configured_sources():
            add(source)
        return chain

    def ordered_sources(self, *, coding: bool) -> List[RouterSource]:
        """The chain for one request; coding tasks try freecode.sh first.

        A source that recently refused hard (auth/balance/http error) rests for
        ``PETROS_UNAVAILABLE_COOLDOWN_SECONDS`` and is skipped meanwhile, so a
        keyless source that needs an account is asked once and not on every
        request.
        """
        now = time.time()
        chain = [
            source
            for source in self.sources()
            if self._resting_until.get(source.provider, 0.0) <= now
        ]
        if not coding:
            return chain
        return [source for source in chain if source.coding] + [
            source for source in chain if not source.coding
        ]

    @property
    def provider(self) -> str:
        return self._primary().provider

    @property
    def model_name(self) -> str:
        return self._primary().model

    def chain_meta(self) -> List[Dict[str, str]]:
        return [source.meta() for source in self.sources()]

    def _headers(self, source: RouterSource) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "petros-token-pools-router/1.0",
        }
        api_key = (source.api_key or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _failure(
        self,
        decision: RouterDecision,
        started: float,
        error_class: str,
        status: int = 0,
        tried: Optional[List[Dict[str, Any]]] = None,
    ) -> RouterDecision:
        decision.elapsed_ms = int((time.perf_counter() - started) * 1000)
        decision.fallback = True
        decision.error_class = error_class
        decision.tried = list(tried if tried is not None else decision.tried)
        log.info(
            "router provider=%s model=%s selected=%s selected_provider=%s fallback=true "
            "status=%s elapsed_ms=%s error_class=%s attempts=%s",
            decision.provider,
            decision.model,
            decision.selected_model or "-",
            decision.selected_provider or "-",
            status,
            decision.elapsed_ms,
            error_class,
            decision.attempts,
        )
        return decision

    async def _ask(
        self,
        source: RouterSource,
        *,
        prompt: str,
        allowed: List[str],
        timeout: Optional[float],
    ) -> _Choice:
        payload = {
            "model": source.model,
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
                source.base + "/chat/completions",
                json=payload,
                headers=self._headers(source),
                timeout=httpx.Timeout(limit, connect=min(5.0, limit)),
            )
        except httpx.TimeoutException:
            return _Choice(error_class="timeout")
        except Exception as exc:  # noqa: BLE001
            log.debug("router transport error: %s", redact_secrets(str(exc)[:200]))
            return _Choice(error_class="network")
        if response.status_code >= 400:
            return _Choice(
                error_class=_error_class_for_status(response.status_code),
                status=response.status_code,
            )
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
            return _Choice(
                reason=reason,
                error_class="invalid_choice",
                status=response.status_code,
            )
        return _Choice(selected=selected, reason=reason, status=response.status_code)

    async def select(
        self,
        *,
        candidates: List[Dict[str, Any]],
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        timeout: Optional[float] = None,
    ) -> RouterDecision:
        started = time.perf_counter()
        primary = self._primary()
        decision = RouterDecision(provider=primary.provider, model=primary.model, fallback=True)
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
        coding = is_coding_request(messages, tools)
        chain = self.ordered_sources(coding=coding)
        if not chain:
            return self._failure(decision, started, "no_sources")
        tried: List[Dict[str, Any]] = []
        last_error_class = "router_failed"
        last_status = 0
        base_timeout = max(1.0, float(timeout or self.settings.router_timeout or 15.0))
        # The whole router chain shares two router timeouts; a slow source never
        # starves the request's own provider budget.
        deadline = started + base_timeout * 2
        for source in chain:
            remaining = deadline - time.perf_counter()
            if remaining < 0.5:
                break
            decision.attempts += 1
            choice = await self._ask(
                source,
                prompt=prompt,
                allowed=allowed,
                timeout=min(base_timeout, remaining),
            )
            if choice.selected:
                provider = next(
                    (
                        str(candidate.get("provider") or "")
                        for candidate in candidates
                        if str(candidate.get("model") or "") == choice.selected
                    ),
                    "",
                )
                decision.provider = source.provider
                decision.model = source.model
                decision.selected_model = choice.selected
                decision.selected_provider = provider
                decision.reason = redact_secrets(choice.reason)[:200]
                decision.fallback = False
                decision.error_class = ""
                decision.tried = tried
                decision.elapsed_ms = int((time.perf_counter() - started) * 1000)
                log.info(
                    "router provider=%s model=%s selected=%s selected_provider=%s fallback=false "
                    "status=%s elapsed_ms=%s attempts=%s",
                    decision.provider,
                    decision.model,
                    decision.selected_model,
                    decision.selected_provider or "-",
                    choice.status,
                    decision.elapsed_ms,
                    decision.attempts,
                )
                return decision
            tried.append(
                {
                    "provider": source.provider,
                    "model": source.model,
                    "error_class": choice.error_class or "router_failed",
                    "status": int(choice.status),
                }
            )
            if choice.error_class in self.RESTING_CLASSES:
                rest = float(self.settings.unavailable_cooldown_seconds or 3600.0)
                self._resting_until[source.provider] = time.time() + max(1.0, rest)
            last_error_class = choice.error_class or "router_failed"
            last_status = int(choice.status)
            if choice.reason:
                decision.reason = redact_secrets(choice.reason)[:200]
        decision.tried = tried
        return self._failure(decision, started, last_error_class, last_status, tried)


# The previous name of the router class, kept for direct imports.
GrexLabsRouter = ModelRouter
