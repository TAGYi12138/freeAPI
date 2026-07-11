from .base import AdapterError, AdapterOutcome, ProviderAdapter
from .bailian import BailianAdapter
from .deepseek import DeepSeekAdapter

ADAPTERS: dict[str, type[ProviderAdapter]] = {
    BailianAdapter.adapter_id: BailianAdapter,
    DeepSeekAdapter.adapter_id: DeepSeekAdapter,
}

__all__ = [
    "ADAPTERS",
    "AdapterError",
    "AdapterOutcome",
    "BailianAdapter",
    "DeepSeekAdapter",
    "ProviderAdapter",
]
