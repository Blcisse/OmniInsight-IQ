"""Training entrypoint contract: fit a registered adapter and persist it immutably."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from . import core_bridge
from .contracts import ArtifactRef, ModelSpec, PartitionName, PartitionWindow
from .models.base import ForecastModel
from .models.registry import ModelRegistry


@dataclass(frozen=True)
class TrainedModel:
    """A fitted adapter plus the facts needed to reuse it without refitting."""

    spec: ModelSpec
    model: ForecastModel
    feature_names: tuple[str, ...]
    n_train_rows: int
    fit_window: PartitionWindow | None = None


def train_model(
    spec: ModelSpec,
    X: pd.DataFrame,
    y: pd.Series,
    *,
    registry: ModelRegistry,
    fit_window: PartitionWindow | None = None,
) -> TrainedModel:
    """Fit one configured model. Fitting is only permitted on the train partition."""
    if fit_window is not None and fit_window.name != PartitionName.TRAIN:
        raise ValueError(f"models may only be fitted on the train partition (got {fit_window.name.value})")
    model = registry.create(spec)
    model.fit(X, y)
    return TrainedModel(
        spec=spec,
        model=model,
        feature_names=tuple(str(c) for c in X.columns),
        n_train_rows=int(len(X)),
        fit_window=fit_window,
    )


def persist_trained_model(
    trained: TrainedModel, models_dir: str | Path, *, metadata: Mapping[str, Any] | None = None
) -> ArtifactRef:
    """Save under the spec's explicit artifact version. Existing versions are never overwritten."""
    ref = trained.spec.artifact_ref()
    meta: dict[str, Any] = {
        "model_spec": trained.spec.model_dump(mode="json"),
        "feature_names": list(trained.feature_names),
        "n_train_rows": trained.n_train_rows,
        "fit_window": None if trained.fit_window is None else trained.fit_window.model_dump(mode="json"),
    }
    meta.update(metadata or {})
    return core_bridge.save_artifact(trained, models_dir, ref, metadata=meta)
