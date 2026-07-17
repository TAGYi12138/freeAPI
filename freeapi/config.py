from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"  # Keep the browser-backed gateway local by default.
DEFAULT_PORT = 8765

APP_DIR = Path(os.environ.get("FREEAPI_HOME", Path.home() / ".freeapi"))
DEFAULT_PROFILE_DIR = APP_DIR / "profiles" / "deepseek"


def profile_dir_for(adapter: str) -> Path:
    return APP_DIR / "profiles" / adapter


ACCOUNT_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
DEFAULT_DEVIN_ACCOUNT = "default"


def validate_account_alias(alias: str) -> str:
    value = alias.strip()
    if not ACCOUNT_ALIAS_RE.fullmatch(value):
        raise ValueError(
            "account alias must be 1-32 characters: letters, numbers, '.', '_', '-'"
        )
    return value


def devin_profile_dir(account: str = DEFAULT_DEVIN_ACCOUNT) -> Path:
    alias = validate_account_alias(account)
    base = profile_dir_for("devin")
    # Preserve the profile path used by every existing single-account install.
    return base if alias == DEFAULT_DEVIN_ACCOUNT else base / alias


TOKEN_FILE = APP_DIR / "token"
DB_FILE = APP_DIR / "freeapi.db"

MAX_MESSAGE_CHARS = 30000
MAX_QUEUE_SIZE = 16


# Routing order for multi-adapter serving: bailian last because it accepts
# any model id (catch-all).
ALL_ADAPTERS = ["deepseek", "glm", "devin", "bailian"]


@dataclass
class Settings:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    adapter: str = "deepseek"
    # When non-empty, serve all of these adapters at once and route requests
    # by model name; ``adapter`` / ``profile_dir`` then only apply when a
    # single adapter is listed.
    adapters: list[str] = field(default_factory=list)
    # Used when an OpenAI-compatible request omits ``model``. Individual
    # requests can still override it with their own model field.
    default_model: str = ""
    # Multiple Devin accounts are isolated by Chromium profile. An empty list
    # keeps the historical single profile under ~/.freeapi/profiles/devin.
    devin_accounts: list[str] = field(default_factory=list)
    devin_pool_strategy: str = "round-robin"
    devin_usage_cache_s: float = 60.0
    profile_dir: Path = field(default_factory=lambda: DEFAULT_PROFILE_DIR)
    db_path: Path = field(default_factory=lambda: DB_FILE)
    headless: bool = False
    page_ready_timeout_s: float = 40.0
    response_start_timeout_s: float = 30.0
    response_total_timeout_s: float = 300.0
    response_stable_window_s: float = 3.0
    poll_interval_s: float = 0.4


def load_or_create_token() -> str:
    """Return the local access token, creating one on first use."""
    env_token = os.environ.get("FREEAPI_TOKEN")
    if env_token:
        return env_token
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if token:
            return token
    APP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    token = secrets.token_urlsafe(32)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    TOKEN_FILE.chmod(0o600)
    return token
