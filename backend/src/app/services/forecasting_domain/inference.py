"""Inference entrypoint: load an explicit artifact version and predict.

Inference never refits or mutates a loaded model, and never resolves an
implicit "latest" version.
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal, Sequence

import numpy as np
import pandas as pd

from . import core_bridge
from .contracts import ArtifactRef
from .models.base import FeatureMismatchError, TrainedModel

Postprocessing = Literal["none", "clip_non_negative"]


class PredictionIntegrityError(ValueError):
    """Model output is missing, misaligned or non-finite."""


def load_trained_model(models_dir: str | Path, ref: ArtifactRef) -> TrainedModel:
    obj = core_bridge.load_artifact(models_dir, ref)
    if not isinstance(obj, TrainedModel):
        raise TypeError(f"artifact {ref.name}@{ref.version} is not a forecasting TrainedModel")
    return obj


def predict(trained: TrainedModel, X: pd.DataFrame) -> np.ndarray:
    """Raw predictions in the training feature order; extra columns are ignored, missing ones rejected."""
    missing = [c for c in trained.feature_names if c not in X.columns]
    if missing:
        raise FeatureMismatchError(f"missing feature columns: {missing}")
    preds = trained.model.predict(X.loc[:, list(trained.feature_names)])
    if preds.shape != (len(X),):
        raise PredictionIntegrityError(f"expected {len(X)} predictions, got shape {preds.shape}")
    bad = int((~np.isfinite(preds)).sum())
    if bad:
        raise PredictionIntegrityError(f"{trained.spec.instance_label} produced {bad} non-finite predictions")
    return preds


def postprocess(raw: np.ndarray, rule: Postprocessing) -> np.ndarray:
    if rule == "none":
        return raw.copy()
    if rule == "clip_non_negative":
        return np.clip(raw, 0.0, None)
    raise ValueError(f"unknown postprocessing rule {rule!r}")


def forecast(
    trained: TrainedModel,
    features: pd.DataFrame,
    *,
    key_columns: Sequence[str],
    postprocessing: Postprocessing = "none",
) -> pd.DataFrame:
    """Keyed forecast table: key columns, ``prediction_raw`` and post-processed ``prediction``."""
    raw = predict(trained, features)
    out = features.loc[:, list(key_columns)].copy()
    out["prediction_raw"] = raw
    out["prediction"] = postprocess(raw, postprocessing)
    return out


def forecast_pinned(
    models_dir: str | Path,
    ref: ArtifactRef,
    features: pd.DataFrame,
    *,
    key_columns: Sequence[str],
    postprocessing: Postprocessing = "none",
) -> pd.DataFrame:
    """Load ``ref`` (explicit version) and forecast; the stored artifact is not modified."""
    return forecast(load_trained_model(models_dir, ref), features, key_columns=key_columns, postprocessing=postprocessing)
