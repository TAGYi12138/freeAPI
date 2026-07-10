from .base import AdapterError, AdapterOutcome, ProviderAdapter
from .bailian import BailianAdapter

ADAPTERS: dict[str, type[ProviderAdapter]] = {
    BailianAdapter.adapter_id: BailianAdapter,
}

__all__ = [
    "ADAPTERS",
    "AdapterError",
    "AdapterOutcome",
    "BailianAdapter",
    "ProviderAdapter",
]
