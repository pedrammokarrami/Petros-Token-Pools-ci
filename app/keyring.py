"""Provider API keys managed from the operator panel, with automatic rotation.

Keys added at runtime are encrypted at rest (Fernet, secret derived from
PETROS_SECRET_KEY or the admin token) and stored in the state store (Redis
when configured), so every Petros instance sees the same key ring.

For each provider the ring is ordered: managed keys in the order they were
added, then the environment key (`PETROS_*_API_KEY`) as a fallback. The first
usable key is used. When a call is rate-limited, out of balance or refused
(HTTP 429/402/403), the pool calls `mark_exhausted()`, the key rests until
its cooldown ends (upstream Retry-After when sent, otherwise
PETROS_KEY_COOLDOWN_SECONDS) and the next key is used for every request across
the whole backend. Only a masked prefix of each key is ever returned.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
import time
from typing import Any, Dict, List, Optional, Tuple

from cryptography.fernet import Fernet

from .config import Settings
from .store import StateStore
from .utils import now_iso

PROVIDER_KEYS_STORE_KEY = "provider_keys"
KEY_PROVIDERS: Tuple[str, ...] = (
    "deepseek",
    "nvidia",
    "gemini",
    "openrouter",
    "pollinations",
    "pollinations_gateway",
    "freegateway",
    "freecode",
)
KEY_REFRESH_SECONDS = 1.0
LAST_USED_WRITE_S = 60.0
MAX_COOLDOWN_S = 7 * 24 * 3600


def mask_key(secret: str) -> str:
    clean = str(secret or "").strip()
    if not clean:
        return ""
    if len(clean) <= 8:
        return clean[:2] + "…"
    return clean[:6] + "…"


def _fernet(secret: str) -> Fernet:
    digest = hashlib.sha256(("petros-provider-keys:" + secret).encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


class ProviderKeyRing:
    def __init__(self, settings: Settings, store: StateStore) -> None:
        self.settings = settings
        self.store = store
        self._lock = asyncio.Lock()
        self._snapshot: Dict[str, List[Dict[str, Any]]] = {}
        self._env_exhausted: Dict[str, Dict[str, Any]] = {}
        self._loaded_at = 0.0

    # -- encryption ------------------------------------------------------
    @property
    def secret(self) -> str:
        return (self.settings.secret_key or "").strip() or (self.settings.admin_token or "").strip()

    def _cipher(self) -> Fernet:
        secret = self.secret
        if not secret:
            raise ValueError("No key encryption secret: set PETROS_SECRET_KEY or PETROS_ADMIN_TOKEN.")
        return _fernet(secret)

    def _encrypt(self, value: str) -> str:
        return self._cipher().encrypt(value.encode("utf-8")).decode("ascii")

    def _decrypt(self, token: str) -> str:
        try:
            return self._cipher().decrypt(str(token or "").encode("ascii")).decode("utf-8")
        except Exception:  # noqa: BLE001 - unreadable entry is skipped, never crashes
            return ""

    # -- storage ---------------------------------------------------------
    async def _load_raw(self) -> Dict[str, Any]:
        stored = await self.store.get_json(self.store.key(PROVIDER_KEYS_STORE_KEY))
        raw: Dict[str, Any] = {"providers": {}, "env_exhausted": {}}
        if not isinstance(stored, dict):
            return raw
        providers = stored.get("providers")
        if isinstance(providers, dict):
            for name, items in providers.items():
                if name not in KEY_PROVIDERS or not isinstance(items, list):
                    continue
                clean: List[Dict[str, Any]] = []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    if not item.get("id") or not item.get("secret"):
                        continue
                    clean.append(
                        {
                            "id": str(item.get("id")),
                            "label": str(item.get("label") or ""),
                            "secret": str(item.get("secret") or ""),
                            "prefix": str(item.get("prefix") or ""),
                            "created_at": str(item.get("created_at") or ""),
                            "last_used_at": str(item.get("last_used_at") or ""),
                            "last_used_ts": float(item.get("last_used_ts") or 0.0),
                            "exhausted_until": float(item.get("exhausted_until") or 0.0),
                            "last_error_class": str(item.get("last_error_class") or ""),
                            "enabled": bool(item.get("enabled", True)),
                        }
                    )
                raw["providers"][name] = clean
        env_raw = stored.get("env_exhausted")
        if isinstance(env_raw, dict):
            for name, item in env_raw.items():
                if name in KEY_PROVIDERS and isinstance(item, dict):
                    raw["env_exhausted"][name] = {
                        "exhausted_until": float(item.get("exhausted_until") or 0.0),
                        "last_error_class": str(item.get("last_error_class") or ""),
                    }
        return raw

    async def _save_raw(self, raw: Dict[str, Any]) -> None:
        await self.store.set_json(self.store.key(PROVIDER_KEYS_STORE_KEY), raw)

    async def refresh(self, force: bool = False) -> None:
        now = time.time()
        if not force and self._loaded_at and now - self._loaded_at < KEY_REFRESH_SECONDS:
            return
        raw = await self._load_raw()
        self._snapshot = {name: list(items) for name, items in raw["providers"].items()}
        self._env_exhausted = raw["env_exhausted"]
        self._loaded_at = now

    # -- selection -------------------------------------------------------
    def has_keys(self, provider: str) -> bool:
        return bool(self._snapshot.get(provider))

    def _managed_usable(self, provider: str, now: Optional[float] = None) -> List[Dict[str, Any]]:
        stamp = time.time() if now is None else now
        return [
            item
            for item in self._snapshot.get(provider, [])
            if bool(item.get("enabled", True))
            and float(item.get("exhausted_until") or 0.0) <= stamp
        ]

    def _env_usable(self, provider: str, env_key: str, now: Optional[float] = None) -> bool:
        if not env_key:
            return False
        stamp = time.time() if now is None else now
        item = self._env_exhausted.get(provider) or {}
        return float(item.get("exhausted_until") or 0.0) <= stamp

    async def active_key(self, provider: str, env_key: str = "") -> Tuple[str, str]:
        """(key_id, secret) of the first usable key; managed keys before env."""
        await self.refresh()
        for item in self._managed_usable(provider):
            secret = self._decrypt(item.get("secret", ""))
            if secret:
                return str(item["id"]), secret
        if env_key and self._env_usable(provider, env_key):
            return "env", env_key
        return "", ""

    def available(self, provider: str, env_key: str = "", keyless: bool = False) -> bool:
        if keyless:
            return True
        if self._managed_usable(provider):
            return True
        return self._env_usable(provider, env_key)

    async def retry_after(self, provider: str, env_key: str = "") -> Optional[int]:
        await self.refresh()
        now = time.time()
        waits: List[float] = []
        for item in self._snapshot.get(provider, []):
            if not bool(item.get("enabled", True)):
                continue
            remaining = float(item.get("exhausted_until") or 0.0) - now
            if remaining > 0:
                waits.append(remaining)
        if env_key:
            remaining = float((self._env_exhausted.get(provider) or {}).get("exhausted_until") or 0.0) - now
            if remaining > 0:
                waits.append(remaining)
        if not waits:
            return None
        return max(1, int(min(waits)))

    # -- rotation state --------------------------------------------------
    async def mark_exhausted(
        self, provider: str, key_id: str, cooldown_s: float, error_class: str = ""
    ) -> None:
        if not key_id or provider not in KEY_PROVIDERS:
            return
        cooldown = max(1.0, min(MAX_COOLDOWN_S, float(cooldown_s)))
        until = time.time() + cooldown
        async with self._lock:
            raw = await self._load_raw()
            if key_id == "env":
                raw["env_exhausted"][provider] = {
                    "exhausted_until": until,
                    "last_error_class": error_class,
                }
                await self._save_raw(raw)
                self._env_exhausted = raw["env_exhausted"]
                self._loaded_at = time.time()
                return
            items = raw["providers"].get(provider) or []
            changed = False
            for item in items:
                if str(item.get("id")) == str(key_id):
                    item["exhausted_until"] = until
                    item["last_error_class"] = error_class
                    item["last_used_at"] = now_iso()
                    item["last_used_ts"] = time.time()
                    changed = True
            if changed:
                raw["providers"][provider] = items
                await self._save_raw(raw)
                self._snapshot[provider] = list(items)
            self._loaded_at = time.time()

    async def record_use(self, provider: str, key_id: str) -> None:
        if not key_id or key_id == "env" or provider not in KEY_PROVIDERS:
            return
        now = time.time()
        for item in self._snapshot.get(provider, []):
            if str(item.get("id")) == key_id:
                if now - float(item.get("last_used_ts") or 0.0) < LAST_USED_WRITE_S:
                    return
                break
        async with self._lock:
            raw = await self._load_raw()
            items = raw["providers"].get(provider) or []
            for item in items:
                if str(item.get("id")) == key_id:
                    item["last_used_at"] = now_iso()
                    item["last_used_ts"] = now
                    raw["providers"][provider] = items
                    await self._save_raw(raw)
                    self._snapshot[provider] = list(items)
                    self._loaded_at = time.time()
                    return

    # -- operator API ----------------------------------------------------
    def _record(self, provider: str, item: Dict[str, Any], state: str) -> Dict[str, Any]:
        return {
            "id": str(item.get("id")),
            "provider": provider,
            "label": str(item.get("label") or ""),
            "prefix": str(item.get("prefix") or ""),
            "created_at": str(item.get("created_at") or ""),
            "last_used_at": str(item.get("last_used_at") or ""),
            "exhausted_until": float(item.get("exhausted_until") or 0.0),
            "last_error_class": str(item.get("last_error_class") or ""),
            "enabled": bool(item.get("enabled", True)),
            "state": state,
            "source": "env" if str(item.get("id")) == "env" else "panel",
        }

    def _state_of(self, item: Dict[str, Any], active_id: str, now: float) -> str:
        key_id = str(item.get("id"))
        if not bool(item.get("enabled", True)):
            return "disabled"
        if active_id and key_id == active_id:
            return "active"
        if float(item.get("exhausted_until") or 0.0) > now:
            return "exhausted"
        return "standby"

    async def list_providers(
        self,
        env_keys: Dict[str, str],
        keyless: Dict[str, bool],
    ) -> List[Dict[str, Any]]:
        await self.refresh(force=True)
        now = time.time()
        rows: List[Dict[str, Any]] = []
        for provider in KEY_PROVIDERS:
            env_key = (env_keys.get(provider) or "").strip()
            managed = self._snapshot.get(provider, [])
            active_id = ""
            for item in self._managed_usable(provider, now):
                if self._decrypt(item.get("secret", "")):
                    active_id = str(item.get("id"))
                    break
            if not active_id and env_key and self._env_usable(provider, env_key, now):
                active_id = "env"
            keys: List[Dict[str, Any]] = []
            for item in managed:
                keys.append(self._record(provider, item, self._state_of(item, active_id, now)))
            if env_key:
                env_item = {
                    "id": "env",
                    "label": "Environment key",
                    "prefix": mask_key(env_key),
                    "created_at": "",
                    "last_used_at": "",
                    "exhausted_until": float((self._env_exhausted.get(provider) or {}).get("exhausted_until") or 0.0),
                    "last_error_class": str((self._env_exhausted.get(provider) or {}).get("last_error_class") or ""),
                    "enabled": True,
                }
                keys.append(self._record(provider, env_item, self._state_of(env_item, active_id, now)))
            rows.append(
                {
                    "provider": provider,
                    "env_key_set": bool(env_key),
                    "keyless": bool(keyless.get(provider, False)),
                    "active_key_id": active_id,
                    "keys": keys,
                }
            )
        return rows

    async def add_key(self, provider: str, label: str, secret: str) -> Dict[str, Any]:
        if provider not in KEY_PROVIDERS:
            raise ValueError(f"Unknown key provider '{provider}'.")
        clean_secret = str(secret or "").strip()
        if len(clean_secret) < 8:
            raise ValueError("The API key looks too short (at least 8 characters).")
        clean_label = " ".join(str(label or "").split())[:60] or "key"
        item = {
            "id": secrets.token_hex(4),
            "label": clean_label,
            "secret": self._encrypt(clean_secret),
            "prefix": mask_key(clean_secret),
            "created_at": now_iso(),
            "last_used_at": "",
            "last_used_ts": 0.0,
            "exhausted_until": 0.0,
            "last_error_class": "",
            "enabled": True,
        }
        async with self._lock:
            raw = await self._load_raw()
            items = raw["providers"].setdefault(provider, [])
            items.append(item)
            raw["providers"][provider] = items
            await self._save_raw(raw)
            self._snapshot[provider] = list(items)
            self._loaded_at = time.time()
        return self._record(provider, item, "standby")

    async def delete_key(self, provider: str, key_id: str) -> bool:
        if provider not in KEY_PROVIDERS:
            return False
        if key_id == "env":
            raise ValueError("The environment key comes from .env; remove it there.")
        async with self._lock:
            raw = await self._load_raw()
            items = raw["providers"].get(provider) or []
            kept = [item for item in items if str(item.get("id")) != str(key_id)]
            if len(kept) == len(items):
                return False
            raw["providers"][provider] = kept
            await self._save_raw(raw)
            self._snapshot[provider] = list(kept)
            self._loaded_at = time.time()
        return True

    async def reset_key(self, provider: str, key_id: str) -> bool:
        if provider not in KEY_PROVIDERS:
            return False
        async with self._lock:
            raw = await self._load_raw()
            if key_id == "env":
                if provider not in raw["env_exhausted"]:
                    return False
                raw["env_exhausted"].pop(provider, None)
                await self._save_raw(raw)
                self._env_exhausted = raw["env_exhausted"]
                self._loaded_at = time.time()
                return True
            items = raw["providers"].get(provider) or []
            changed = False
            for item in items:
                if str(item.get("id")) == str(key_id):
                    item["exhausted_until"] = 0.0
                    item["last_error_class"] = ""
                    item["enabled"] = True
                    changed = True
            if changed:
                raw["providers"][provider] = items
                await self._save_raw(raw)
                self._snapshot[provider] = list(items)
                self._loaded_at = time.time()
            return changed
