"""Managed customer API keys created from the operator panel.

Keys created here are stored in the state store as a SHA-256 hash (the raw key
is shown once at creation and never stored or logged). They are accepted by
the public /v1 routes alongside the static PETROS_API_KEYS environment list.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any, Dict, List, Optional, Tuple

from .config import Settings
from .store import StateStore
from .utils import now_iso

KEYS_STORE_KEY = "api_keys"
KEY_PREFIX = "pk_live_"
KEYS_KEPT = 100
LAST_USED_WRITE_S = 60.0


def hash_key(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


class KeyManager:
    def __init__(self, settings: Settings, store: StateStore) -> None:
        self.settings = settings
        self.store = store

    async def _load(self) -> List[Dict[str, Any]]:
        stored = await self.store.get_json(self.store.key(KEYS_STORE_KEY))
        raw = stored.get("keys") if isinstance(stored, dict) else None
        items: List[Dict[str, Any]] = []
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                if not item.get("id") or not item.get("hash"):
                    continue
                items.append(dict(item))
        return items

    async def _save(self, items: List[Dict[str, Any]]) -> None:
        await self.store.set_json(
            self.store.key(KEYS_STORE_KEY), {"keys": items[-KEYS_KEPT:]}
        )

    def public(self, item: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": str(item.get("id") or ""),
            "label": str(item.get("label") or ""),
            "prefix": str(item.get("prefix") or ""),
            "created_at": str(item.get("created_at") or ""),
            "last_used_at": str(item.get("last_used_at") or ""),
            "enabled": bool(item.get("enabled", True)),
        }

    async def list(self) -> List[Dict[str, Any]]:
        return [self.public(item) for item in await self._load()]

    async def create(self, label: str) -> Tuple[Dict[str, Any], str]:
        clean = " ".join(str(label or "").split())[:60] or "api key"
        token = KEY_PREFIX + secrets.token_urlsafe(24)
        digest = hash_key(token)
        item = {
            "id": digest[:12],
            "label": clean,
            "hash": digest,
            "prefix": token[:12],
            "created_at": now_iso(),
            "last_used_at": "",
            "last_used_ts": 0.0,
            "enabled": True,
        }
        items = await self._load()
        items.append(item)
        await self._save(items)
        return self.public(item), token

    async def revoke(self, key_id: str) -> bool:
        items = await self._load()
        kept = [item for item in items if str(item.get("id")) != str(key_id)]
        if len(kept) == len(items):
            return False
        await self._save(kept)
        return True

    async def authenticate(self, token: str) -> Optional[Dict[str, Any]]:
        digest = hash_key(token)
        items = await self._load()
        for item in items:
            if not bool(item.get("enabled", True)):
                continue
            if not hmac.compare_digest(str(item.get("hash") or ""), digest):
                continue
            now = time.time()
            if now - float(item.get("last_used_ts") or 0.0) > LAST_USED_WRITE_S:
                item["last_used_ts"] = now
                item["last_used_at"] = now_iso()
                await self._save(items)
            return self.public(item)
        return None
