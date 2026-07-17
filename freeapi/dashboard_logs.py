from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from typing import Any


_SECRET_PATTERNS = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"\bfreeapi_[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"(?i)\b(authorization|cookie|password|secret|token)(\s*[:=]\s*)([^\s,;]+)"),
    # Browser/Playwright errors often embed full navigation URLs. Redact every
    # query value rather than trying to enumerate OAuth parameter names such
    # as code, state, code_challenge or provider-specific tokens.
    re.compile(r"(?i)([?&][A-Za-z0-9_.~-]+=)[^&#\s\"']+"),
    re.compile(r"(?i)data:image/[^;\s]+;base64,[A-Za-z0-9+/=]{20,}"),
)


def redact_log_message(message: str) -> str:
    value = message
    value = _SECRET_PATTERNS[0].sub("Bearer [REDACTED]", value)
    value = _SECRET_PATTERNS[1].sub("freeapi_[REDACTED]", value)
    value = _SECRET_PATTERNS[2].sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", value)
    value = _SECRET_PATTERNS[3].sub(lambda m: f"{m.group(1)}[REDACTED]", value)
    value = _SECRET_PATTERNS[4].sub("data:image/[REDACTED]", value)
    return value[:4000]


class DashboardLogHandler(logging.Handler):
    """Small in-memory log ring for the local dashboard.

    The handler intentionally stores only already-rendered log messages and
    basic logger metadata. Prompts, responses, cookies and tokens are never
    added by this module.
    """

    def __init__(self, capacity: int = 1000) -> None:
        super().__init__(level=logging.DEBUG)
        self._entries: deque[dict[str, Any]] = deque(maxlen=capacity)
        self._lock = threading.Lock()
        self._next_id = 1

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
        except Exception:  # noqa: BLE001
            message = record.getMessage()
        message = redact_log_message(message)
        entry = {
            "id": 0,
            "timestamp": record.created or time.time(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": message,
        }
        with self._lock:
            entry["id"] = self._next_id
            self._next_id += 1
            self._entries.append(entry)

    def entries(
        self, *, since_id: int = 0, level: str = "", limit: int = 200
    ) -> list[dict[str, Any]]:
        wanted = level.lower().strip()
        safe_limit = max(1, min(int(limit), 1000))
        with self._lock:
            rows = [
                dict(entry)
                for entry in self._entries
                if entry["id"] > since_id
                and (not wanted or entry["level"] == wanted)
            ]
        return rows[-safe_limit:]


_HANDLER = DashboardLogHandler()
_INSTALLED = False


def install_dashboard_logging() -> DashboardLogHandler:
    global _INSTALLED
    if not _INSTALLED:
        _HANDLER.setFormatter(logging.Formatter("%(message)s"))
        logging.getLogger().addHandler(_HANDLER)
        logging.getLogger("freeapi").setLevel(logging.INFO)
        _INSTALLED = True
    return _HANDLER
