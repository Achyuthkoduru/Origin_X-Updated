from typing import Optional

import timm
import torch
import torch.nn as nn

from ._utils import has_weights, load_weights


class ImageDeepfakeDetector(nn.Module):
    def __init__(
        self,
        model_name: str = "convnext_small.fb_in22k",
        pretrained: bool = True,
        weights_path: Optional[str] = None,
    ):
        super().__init__()
        trained = has_weights(weights_path)
        # If a full trained checkpoint exists, skip the ~200 MB ImageNet download at startup.
        self.backbone = timm.create_model(model_name, pretrained=pretrained and not trained, num_classes=0)
        in_features = self.backbone.num_features

        self.head = nn.Sequential(
            nn.LayerNorm(in_features),
            nn.Dropout(0.3),
            nn.Linear(in_features, 256),
            nn.GELU(),
            nn.Linear(256, 1),
        )
        if trained:
            load_weights(self, weights_path)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.head(self.backbone(x))
