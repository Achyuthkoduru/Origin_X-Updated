from typing import Optional

import timm
import torch
import torch.nn as nn

from ._utils import has_weights, load_weights


class VideoDeepfakeDetector(nn.Module):
    def __init__(
        self,
        backbone_name: str = "tf_efficientnet_b0.ns_jft_in1k",
        hidden_dim: int = 256,
        pretrained: bool = True,
        weights_path: Optional[str] = None,
    ):
        super().__init__()
        trained = has_weights(weights_path)
        self.encoder = timm.create_model(backbone_name, pretrained=pretrained and not trained, num_classes=0)
        feat_dim = self.encoder.num_features

        self.lstm = nn.LSTM(
            input_size=feat_dim,
            hidden_size=hidden_dim,
            num_layers=2,
            batch_first=True,
            bidirectional=True,
            dropout=0.2,
        )
        self.classifier = nn.Sequential(
            nn.Linear(hidden_dim * 2, 128),
            nn.ReLU(),
            nn.Dropout(0.2),
            nn.Linear(128, 1),
        )
        if trained:
            load_weights(self, weights_path)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # x: (Batch, Frames, Channels, Height, Width). reshape() (not view()) tolerates non-contiguous input.
        b, f, c, h, w = x.shape
        feats = self.encoder(x.reshape(b * f, c, h, w)).reshape(b, f, -1)
        lstm_out, _ = self.lstm(feats)
        return self.classifier(lstm_out.mean(dim=1))
