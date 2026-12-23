"""Small shared helpers that never leak provider key material."""

from __future__ import annotations

import datetime as _datetime
import re
from typing import Any

_WS_RE = re.compile(r"\s+")
_SECRET_KEY_RE = re.compile(r"(?i)\b(?:nvapi|sk)-[A-Za-z0-9_\-]{6,}")
_SECRET_MASK_RE = re.compile(r"(?i)(api key:\s*)\*+[A-Za-z0-9]+")


def collapse(text: str) -> str:
    return _WS_RE.sub(" ", (text or "")).strip()


def redact_secrets(text: Any) -> str:
    """Remove full provider key shapes and masked key echoes from any text."""
    out = str(text or "")
    out = _SECRET_KEY_RE.sub("[redacted-key]", out)
    out = _SECRET_MASK_RE.sub(r"\1[redacted]", out)
    return out


def redact_url(url: str) -> str:
    """Hide credentials inside a connection URL before logging it."""
    text = str(url or "")
    scheme, sep, rest = text.partition("://")
    if not sep:
        return text
    userinfo, at, host = rest.partition("@")
    if not at:
        return text
    if ":" in userinfo:
        user, _, _ = userinfo.partition(":")
        return f"{scheme}://{user}:***@{host}"
    return f"{scheme}://***@{host}"


def now_iso() -> str:
    return _datetime.datetime.now(_datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
