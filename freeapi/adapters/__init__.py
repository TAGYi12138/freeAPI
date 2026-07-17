from .base import AdapterError, AdapterOutcome, ProviderAdapter
from .bailian import BailianAdapter
from .deepseek import DeepSeekAdapter
from .devin import DevinAdapter
from .glm import GLMAdapter
from .minimax import MinimaxAdapter

ADAPTERS: dict[str, type[ProviderAdapter]] = {
    BailianAdapter.adapter_id: BailianAdapter,
    DeepSeekAdapter.adapter_id: DeepSeekAdapter,
    DevinAdapter.adapter_id: DevinAdapter,
    GLMAdapter.adapter_id: GLMAdapter,
    MinimaxAdapter.adapter_id: MinimaxAdapter,
}

__all__ = [
    "ADAPTERS",
    "AdapterError",
    "AdapterOutcome",
    "BailianAdapter",
    "DeepSeekAdapter",
    "DevinAdapter",
    "GLMAdapter",
    "MinimaxAdapter",
    "ProviderAdapter",
]
