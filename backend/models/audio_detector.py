from typing import Optional

import torch
import torch.nn as nn
from transformers import Wav2Vec2Model

from ._utils import has_weights, load_weights


class AudioDeepfakeDetector(nn.Module):
    def __init__(
        self,
        model_name: str = "facebook/wav2vec2-base",
        weights_path: Optional[str] = None,
        normalize_input: bool = True,
    ):
        super().__init__()
        self.normalize_input = normalize_input
        self.wav2vec = Wav2Vec2Model.from_pretrained(model_name)
        # Public API in current transformers; the old private _freeze_parameters() can disappear.
        if hasattr(self.wav2vec, "freeze_feature_encoder"):
            self.wav2vec.freeze_feature_encoder()
        else:
            self.wav2vec.feature_extractor._freeze_parameters()

        hidden = self.wav2vec.config.hidden_size
        self.classifier = nn.Sequential(
            nn.Linear(hidden, 128),
            nn.ReLU(),
            nn.Dropout(0.2),
            nn.Linear(128, 1),
        )
        if has_weights(weights_path):
            load_weights(self, weights_path)

    def forward(self, input_values: torch.Tensor) -> torch.Tensor:
        # input_values: (Batch, Samples) at 16 kHz. wav2vec2-base expects zero-mean / unit-variance audio.
        # (If you train with your own weights, train with the same normalisation.)
        if self.normalize_input:
            mean = input_values.mean(dim=-1, keepdim=True)
            std = input_values.std(dim=-1, keepdim=True)
            input_values = (input_values - mean) / (std + 1e-7)
        hidden = self.wav2vec(input_values).last_hidden_state
        return self.classifier(hidden.mean(dim=1))
