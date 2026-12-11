import os
from typing import Optional

import torch


def has_weights(path: Optional[str]) -> bool:
    return bool(path) and os.path.isfile(path)


def load_weights(model: torch.nn.Module, path: str) -> None:
    """Loads a checkpoint, tolerating the common save formats (wrapped dicts, DataParallel prefix)."""
    state = torch.load(path, map_location="cpu", weights_only=True)
    for key in ("state_dict", "model_state_dict", "model"):
        if isinstance(state, dict) and isinstance(state.get(key), dict):
            state = state[key]
            break
    state = {k.removeprefix("module."): v for k, v in state.items()}
    model.load_state_dict(state)
