"""Persistent state for usage, health/circuits, rate limits and idempotency.

Redis is used when PETROS_REDIS_URL is set and reachable, so the usage ledger,
circuit state, rate-limit windows and idempotency records survive a service
restart or container redeploy. Without Redis the same keys live in process
memory (the service still works, but a restart starts from empty state).
"""

from __future__ import annotations

import copy
import json
import logging
import time
from typing import Any, Optional

try:  # redis is optional at runtime: the service still runs on memory state
    import redis.asyncio as redis_asyncio
except Exception:  # pragma: no cover - import guard
    redis_asyncio = None  # type: ignore[assignment]

from .config import Settings
from .utils import redact_url

log = logging.getLogger(__name__)


class StateStore:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._redis: Optional[Any] = None
        self._redis_ok = False
        self._memory_json: dict[str, tuple[float, Any]] = {}
        self._memory_counters: dict[str, list[Any]] = {}

    # -- lifecycle -------------------------------------------------------
    async def connect(self) -> bool:
        url = (self.settings.redis_url or "").strip()
        if not url:
            log.info("redis not configured; using in-process state (no restart persistence)")
            return False
        if redis_asyncio is None:
            log.warning("redis library is not installed; using in-process state")
            return False
        try:
            client = redis_asyncio.from_url(
                url,
                encoding="utf-8",
                decode_responses=True,
                socket_connect_timeout=3,
                socket_timeout=3,
                health_check_interval=30,
            )
            await client.ping()
            self._redis = client
            self._redis_ok = True
            log.info(
                "redis connected (%s, prefix=%s)",
                redact_url(url),
                self.settings.redis_prefix,
            )
            return True
        except Exception as exc:  # pragma: no cover - depends on environment
            log.warning("redis unavailable (%s); using in-process state", exc)
            self._redis = None
            self._redis_ok = False
            return False

    async def close(self) -> None:
        if self._redis is not None:
            try:
                await self._redis.aclose()
            except Exception:  # pragma: no cover
                pass
        self._redis = None
        self._redis_ok = False

    async def ping(self) -> bool:
        if self._redis is None:
            return False
        try:
            return bool(await self._redis.ping())
        except Exception:  # pragma: no cover
            return False

    @property
    def redis_ok(self) -> bool:
        return self._redis_ok

    def key(self, name: str) -> str:
        return self.settings.redis_prefix + name

    # -- JSON values -----------------------------------------------------
    def _prune_memory(self) -> None:
        if len(self._memory_json) <= 4096:
            return
        now = time.time()
        for key in [k for k, v in self._memory_json.items() if v[0] and v[0] <= now][:2048]:
            self._memory_json.pop(key, None)

    async def get_json(self, key: str) -> Optional[Any]:
        if self._redis is not None:
            try:
                raw = await self._redis.get(key)
            except Exception as exc:  # pragma: no cover
                log.debug("redis get failed: %s", exc)
                raw = None
            if raw:
                try:
                    return json.loads(raw)
                except Exception:
                    return None
            return None
        item = self._memory_json.get(key)
        if not item:
            return None
        expires, value = item
        if expires and expires <= time.time():
            self._memory_json.pop(key, None)
            return None
        return copy.deepcopy(value)

    async def set_json(self, key: str, value: Any, ttl: Optional[int] = None) -> None:
        window = 0.0 if not ttl else time.time() + max(1, int(ttl))
        self._memory_json[key] = (window, copy.deepcopy(value))
        self._prune_memory()
        if self._redis is None:
            return
        try:
            payload = json.dumps(value, ensure_ascii=False)
        except Exception:  # pragma: no cover
            return
        try:
            if ttl is None or int(ttl) <= 0:
                await self._redis.set(key, payload)
            else:
                await self._redis.set(key, payload, ex=max(1, int(ttl)))
        except Exception as exc:  # pragma: no cover
            log.debug("redis set failed: %s", exc)

    async def delete(self, key: str) -> None:
        self._memory_json.pop(key, None)
        if self._redis is None:
            return
        try:
            await self._redis.delete(key)
        except Exception:  # pragma: no cover
            pass

    # -- fixed-window counters -------------------------------------------
    async def incr(self, key: str, ttl: int = 60, amount: int = 1) -> int:
        step = max(1, int(amount))
        window = max(1, int(ttl))
        if self._redis is not None:
            try:
                value = int(await self._redis.incrby(key, step))
                if value == step:
                    await self._redis.expire(key, window)
                return value
            except Exception as exc:  # pragma: no cover
                log.debug("redis incr failed: %s", exc)
        now = time.time()
        item = self._memory_counters.get(key)
        if item is None or float(item[0]) <= now:
            self._memory_counters[key] = [now + window, step]
            return step
        item[1] = int(item[1]) + step
        return int(item[1])

    async def get_int(self, key: str) -> int:
        """Current value of a fixed-window counter (0 when absent or expired)."""
        if self._redis is not None:
            try:
                raw = await self._redis.get(key)
                return int(raw) if raw else 0
            except Exception as exc:  # pragma: no cover
                log.debug("redis get_int failed: %s", exc)
        item = self._memory_counters.get(key)
        if not item or float(item[0]) <= time.time():
            return 0
        return int(item[1])
