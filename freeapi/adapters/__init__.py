from .base import AdapterError, AdapterOutcome, ProviderAdapter
from .bailian import BailianAdapter
from .deepseek import DeepSeekAdapter
from .devin import DevinAdapter
from .glm import GLMAdapter

ADAPTERS: dict[str, type[ProviderAdapter]] = {
    BailianAdapter.adapter_id: BailianAdapter,
    DeepSeekAdapter.adapter_id: DeepSeekAdapter,
    DevinAdapter.adapter_id: DevinAdapter,
    GLMAdapter.adapter_id: GLMAdapter,
}

__all__ = [
    "ADAPTERS",
    "AdapterError",
    "AdapterOutcome",
    "BailianAdapter",
    "DeepSeekAdapter",
    "DevinAdapter",
    "GLMAdapter",
    "ProviderAdapter",
]
