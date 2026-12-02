"""Training pipeline: fit every configured model on the train partition and persist it immutably.

All models receive the same training observations, target, feature columns and
categorical designations. Only the ``train`` partition is ever used for fitting.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import pandas as pd

from . import core_bridge
from .config import ExperimentConfig
from .evaluation import evaluate_forecast, forecast_partition
from .contracts import ArtifactRef, EvaluationResult, EvaluationStage, ModelSpec, PartitionName, PartitionWindow
from .models.base import TrainedModel
from .models.registry import ModelRegistry
from .preparation import PreparedDataset
from .records import baseline_version, build_identity, execution_metadata

__all__ = [
    "TrainedModel",
    "TrainingMatrix",
    "TrainingRun",
    "persist_trained_model",
    "run_training",
    "train_model",
    "train_models",
    "training_matrix",
]


@dataclass(frozen=True)
class TrainingMatrix:
    X: pd.DataFrame
    y: pd.Series
    keys: pd.DataFrame
    partition_rows: int
    excluded_rows: int


def training_matrix(prepared: PreparedDataset, *, exclude_incomplete: bool) -> TrainingMatrix:
    """Model inputs from the train partition. Warm-up rows lacking complete history are excluded."""
    train = prepared.partitions.train
    cols = prepared.model_feature_names
    mask = train[cols].notna().all(axis=1) if exclude_incomplete else pd.Series(True, index=train.index)
    rows = train.loc[mask].reset_index(drop=True)
    if rows.empty:
        raise ValueError("no complete training rows remain after warm-up exclusion")
    return TrainingMatrix(
        X=rows.loc[:, cols],
        y=rows[prepared.spec.target_column].astype(float),
        keys=rows.loc[:, prepared.key_columns],
        partition_rows=len(train),
        excluded_rows=int((~mask).sum()),
    )


def train_model(
    spec: ModelSpec,
    X: pd.DataFrame,
    y: pd.Series,
    *,
    registry: ModelRegistry,
    fit_window: PartitionWindow | None = None,
    categorical_features: Sequence[str] = (),
    feature_pipeline: Any = None,
    provenance: Mapping[str, Any] | None = None,
    sample_weight: Any = None,
) -> TrainedModel:
    """Fit one configured model. Fitting is only permitted on the train partition."""
    if fit_window is not None and fit_window.name != PartitionName.TRAIN:
        raise ValueError(f"models may only be fitted on the train partition (got {fit_window.name.value})")
    model = registry.create(spec)
    model.fit(X, y, categorical_features=tuple(categorical_features), sample_weight=sample_weight)
    return TrainedModel(
        spec=spec,
        model=model,
        feature_names=tuple(str(c) for c in X.columns),
        n_train_rows=int(len(X)),
        fit_window=fit_window,
        categorical_features=tuple(categorical_features),
        feature_pipeline=feature_pipeline,
        provenance=dict(provenance or {}),
    )


def train_models(
    prepared: PreparedDataset,
    specs: Sequence[ModelSpec],
    *,
    registry: ModelRegistry,
    exclude_incomplete: bool = True,
    provenance: Mapping[str, Any] | None = None,
) -> tuple[list[TrainedModel], TrainingMatrix]:
    """Train every spec on one shared training matrix (identical rows, target and features)."""
    matrix = training_matrix(prepared, exclude_incomplete=exclude_incomplete)
    for spec in specs:  # validate every configuration before any fitting starts
        registry.create(spec)
    window = prepared.partition_spec.window(PartitionName.TRAIN)
    trained = [
        train_model(
            spec, matrix.X, matrix.y, registry=registry, fit_window=window,
            categorical_features=prepared.categorical_feature_names,
            feature_pipeline=prepared.pipeline, provenance=provenance,
        )
        for spec in specs
    ]
    return trained, matrix


def persist_trained_model(
    trained: TrainedModel, models_dir: str | Path, *, metadata: Mapping[str, Any] | None = None
) -> ArtifactRef:
    """Save under the spec's explicit artifact version. Existing versions are never overwritten."""
    ref = trained.spec.artifact_ref()
    meta: dict[str, Any] = {
        "model_spec": trained.spec.model_dump(mode="json"),
        "feature_names": list(trained.feature_names),
        "categorical_features": list(trained.categorical_features),
        "n_train_rows": trained.n_train_rows,
        "fit_window": None if trained.fit_window is None else trained.fit_window.model_dump(mode="json"),
        "provenance": dict(trained.provenance),
    }
    meta.update(metadata or {})
    return core_bridge.save_artifact(trained, models_dir, ref, metadata=meta)


@dataclass(frozen=True)
class TrainingRun:
    identity: dict[str, Any]
    trained: tuple[TrainedModel, ...]
    artifacts: tuple[ArtifactRef, ...]
    matrix: TrainingMatrix
    train_results: tuple[EvaluationResult, ...]
    record: dict[str, Any]


def run_training(
    prepared: PreparedDataset,
    config: ExperimentConfig,
    *,
    registry: ModelRegistry,
    models_dir: str | Path,
    config_hash: str,
) -> TrainingRun:
    """Train all configured models, persist them (immutable versions) and record in-sample metrics."""
    started = datetime.now(timezone.utc)
    baseline_version(config.models)
    refs = [m.artifact_ref() for m in config.models]
    existing = [f"{r.name}@{r.version}" for r in refs if r.version in core_bridge.list_artifact_versions(models_dir, r.name)]
    if existing:
        raise core_bridge.ArtifactExistsError(f"artifact versions already exist (immutable): {existing}")

    identity = build_identity(config, prepared, config_hash)
    provenance = {k: identity[k] for k in ("run_id", "config_hash", "data_fingerprint",
                                           "partition_fingerprint", "feature_fingerprint")}
    trained, matrix = train_models(
        prepared, config.models, registry=registry,
        exclude_incomplete=config.training.exclude_incomplete_feature_rows, provenance=provenance,
    )
    artifacts = tuple(persist_trained_model(tm, models_dir) for tm in trained)

    fit_frame = pd.concat([matrix.keys, matrix.X, matrix.y.rename(prepared.spec.target_column)], axis=1)
    fc = forecast_partition(trained, fit_frame, spec=prepared.spec, partition=PartitionName.TRAIN,
                            postprocessing=config.evaluation.postprocessing)
    results = evaluate_forecast(fc, stage=EvaluationStage.BASELINE,
                                artifacts={r.name: r for r in artifacts}, config=config.evaluation)
    finished = datetime.now(timezone.utc)
    record = {
        "record_type": "training",
        "identity": identity,
        "metrics": {r.model_label: r.metrics.model_dump(mode="json") for r in results},
        "training_rows": {
            "partition_rows": matrix.partition_rows,
            "fitted_rows": len(matrix.X),
            "excluded_warmup_rows": matrix.excluded_rows,
            "fit_window": prepared.partition_spec.window(PartitionName.TRAIN).model_dump(mode="json"),
        },
        "artifacts": [{"name": r.name, "version": r.version} for r in artifacts],
        "train_evaluations": [r.model_dump(mode="json") for r in results],
        "holdout_accessed": prepared.partitions.holdout_accessed,
        "execution": execution_metadata(started, finished),
    }
    return TrainingRun(identity, tuple(trained), artifacts, matrix, tuple(results), record)
