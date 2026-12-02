"""Inference entrypoint contract: load an explicit artifact version and predict.

Inference never refits or mutates a loaded model.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from . import core_bridge
from .contracts import ArtifactRef
from .models.base import FeatureMismatchError
from .training import TrainedModel


def load_trained_model(models_dir: str | Path, ref: ArtifactRef) -> TrainedModel:
    obj = core_bridge.load_artifact(models_dir, ref)
    if not isinstance(obj, TrainedModel):
        raise TypeError(f"artifact {ref.name}@{ref.version} is not a forecasting TrainedModel")
    return obj


def predict(trained: TrainedModel, X: pd.DataFrame) -> np.ndarray:
    """Predict with the training feature order; extra columns are ignored, missing ones rejected."""
    missing = [c for c in trained.feature_names if c not in X.columns]
    if missing:
        raise FeatureMismatchError(f"missing feature columns: {missing}")
    return trained.model.predict(X.loc[:, list(trained.feature_names)])
