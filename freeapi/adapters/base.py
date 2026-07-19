from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from playwright.async_api import Page

from ..state import JobState

# Streamed reply chunks are tagged by channel: the model's visible answer or
# its deep-thinking ("reasoning") trace.
CHANNEL_ANSWER = "answer"
CHANNEL_REASONING = "reasoning"

# on_delta(text, channel) — channel is one of CHANNEL_ANSWER / CHANNEL_REASONING.
DeltaCallback = Callable[[str, str], Awaitable[None]]
SubmittedCallback = Callable[[], Awaitable[None]]


class AdapterError(Exception):
    """Raised when the adapter must stop with a classified error state."""

    def __init__(self, state: JobState, diagnostic: str) -> None:
        super().__init__(diagnostic)
        self.state = state
        self.diagnostic = diagnostic


@dataclass
class AdapterOutcome:
    text: str
    completion_signal: str
    reasoning: str = ""


class ProviderAdapter(ABC):
    adapter_id: str = ""
    target_url: str = ""
    # URL substring identifying the provider's site (used to pick the right
    # working tab) and the OpenAI-visible model names this adapter serves.
    url_fragment: str = ""
    known_models: list[str] = []
    supports_direct: bool = False

    @classmethod
    def build_options(cls, model: str, params: dict[str, Any]) -> dict[str, Any]:
        """Map an OpenAI ``model`` name plus sampling/feature parameters to
        this adapter's job options. Raises ValueError for an invalid model."""
        return {}

    def target_url_for(self, options: dict[str, Any] | None) -> str:
        """URL to open for a job; adapters may vary it per job options."""
        return self.target_url

    async def capture_direct_credentials(self, page: Page) -> None:
        """Capture short-lived credentials in memory after browser readiness.

        Adapters with a browserless transport override this. The default is a
        no-op so browser-only providers keep their current behaviour.
        """
        return

    def invalidate_direct_credentials(self) -> None:
        """Forget a rejected in-memory credential snapshot."""
        return

    async def direct_converse(
        self,
        text: str,
        on_submitted: SubmittedCallback,
        on_delta: DeltaCallback,
        cancel_event: asyncio.Event,
        model_param: dict[str, Any] | None,
        images: list[str] | None,
        start_timeout_s: float,
        total_timeout_s: float,
        poll_interval_s: float,
    ) -> AdapterOutcome:
        """Send and observe one stateless turn without starting a browser."""
        from ..direct import DirectUnavailable

        raise DirectUnavailable

    @abstractmethod
    async def detect_page(self, page: Page) -> bool:
        """Return True when the current page belongs to this provider."""

    @abstractmethod
    async def inspect_readiness(self, page: Page) -> str:
        """Return one of: ready, login_required, human_action_required, site_changed."""

    @abstractmethod
    async def send_message(
        self,
        page: Page,
        text: str,
        model_param: dict[str, Any] | None = None,
        images: list[str] | None = None,
        mode: str | None = None,
    ) -> None:
        """Focus the input, type the message and submit it. ``mode`` is an
        optional provider-specific conversation mode to select first."""

    async def cleanup_conversation(self, page: Page) -> None:
        """Best-effort removal of a throwaway conversation after a stateless
        job completes. Default: nothing to clean up."""
        return

    @abstractmethod
    async def observe_response(
        self,
        page: Page,
        on_delta: DeltaCallback,
        cancel_event: asyncio.Event,
        start_timeout_s: float,
        total_timeout_s: float,
        stable_window_s: float,
        poll_interval_s: float,
    ) -> AdapterOutcome:
        """Watch for the new assistant reply and stream deltas until complete."""

    @abstractmethod
    async def cancel_generation(self, page: Page) -> bool:
        """Try to stop an in-flight generation. Return True when a stop was issued."""
