"""Forecast evaluation: metrics, keyed prediction tables and deterministic model comparison.

Sign convention: ``bias = mean(predicted - actual)``; positive = over-forecasting.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict

from . import core_bridge
from .config import EvaluationConfig
from .contracts import (
    ArtifactRef,
    DatasetSpec,
    EvaluationResult,
    EvaluationStage,
    MetricSet,
    PartitionName,
)
from .inference import PredictionIntegrityError, postprocess, predict
from .models.base import TrainedModel

RAW_SUFFIX = "__raw"
PRED_SUFFIX = "__pred"
ROW_ORDER = "row_order"


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #
def _arrays(y_true: Any, y_pred: Any) -> tuple[np.ndarray, np.ndarray]:
    t = np.asarray(y_true, dtype=float).reshape(-1)
    p = np.asarray(y_pred, dtype=float).reshape(-1)
    if t.shape != p.shape or t.size == 0:
        raise PredictionIntegrityError(f"actual/prediction shapes differ or are empty: {t.shape} vs {p.shape}")
    if not (np.isfinite(t).all() and np.isfinite(p).all()):
        raise PredictionIntegrityError("actuals or predictions contain non-finite values")
    return t, p


def forecast_bias(y_true: Any, y_pred: Any) -> float:
    t, p = _arrays(y_true, y_pred)
    return float(np.mean(p - t))


def normalized_bias(y_true: Any, y_pred: Any, *, min_denominator: float = 1e-9) -> float | None:
    """Bias divided by mean actual demand; ``None`` when |mean actual| < ``min_denominator``."""
    t, p = _arrays(y_true, y_pred)
    denom = float(np.mean(t))
    if abs(denom) < min_denominator:
        return None
    return float(np.mean(p - t) / denom)


def forecast_metrics(y_true: Any, y_pred: Any, *, min_denominator: float = 1e-9) -> MetricSet:
    t, p = _arrays(y_true, y_pred)
    core = core_bridge.regression_metrics(t, p)  # mae, rmse, r2 from the OIIQ core evaluator
    r2 = core.get("r2")
    return MetricSet(
        mae=core["mae"],
        rmse=core["rmse"],
        bias=forecast_bias(t, p),
        normalized_bias=normalized_bias(t, p, min_denominator=min_denominator),
        r2=r2 if r2 is not None and np.isfinite(r2) else None,
    )


# --------------------------------------------------------------------------- #
# Keyed prediction tables
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class PartitionForecast:
    """Actuals and every model's raw and post-processed predictions, keyed by entity and time."""

    partition: PartitionName
    frame: pd.DataFrame
    key_columns: tuple[str, ...]
    target_column: str
    model_labels: tuple[str, ...]
    postprocessing: str

    def raw(self, label: str) -> np.ndarray:
        return self.frame[label + RAW_SUFFIX].to_numpy()

    def predictions(self, label: str) -> np.ndarray:
        return self.frame[label + PRED_SUFFIX].to_numpy()

    @property
    def actual(self) -> np.ndarray:
        return self.frame[self.target_column].to_numpy(dtype=float)


def forecast_partition(
    trained_models: Sequence[TrainedModel],
    frame: pd.DataFrame,
    *,
    spec: DatasetSpec,
    partition: PartitionName,
    postprocessing: str,
    stage: EvaluationStage | None = None,
) -> PartitionForecast:
    """Predict every row of ``frame`` with every model; verifies alignment and finiteness.

    ``recent_holdout`` is only accepted with ``stage=EvaluationStage.FINAL_VERIFICATION``.
    """
    if partition == PartitionName.RECENT_HOLDOUT and stage != EvaluationStage.FINAL_VERIFICATION:
        raise PredictionIntegrityError("recent_holdout is not evaluated outside final verification")
    keys = [*spec.entity_keys, spec.time_column]
    if frame.duplicated(subset=keys).any():
        raise PredictionIntegrityError("duplicate entity/timestamp rows in the evaluation frame")
    table = frame.loc[:, [*keys, spec.target_column]].reset_index(drop=True)
    table.insert(0, ROW_ORDER, np.arange(len(table), dtype=np.int64))
    labels = []
    for tm in trained_models:
        label = tm.spec.instance_label
        if label in labels:
            raise PredictionIntegrityError(f"duplicate model label {label!r}")
        raw = predict(tm, frame.reset_index(drop=True))
        table[label + RAW_SUFFIX] = raw
        table[label + PRED_SUFFIX] = postprocess(raw, postprocessing)  # type: ignore[arg-type]
        labels.append(label)
    # alignment: keys and actuals are exactly the source rows, in source order
    src = frame.loc[:, [*keys, spec.target_column]].reset_index(drop=True)
    if not table.loc[:, src.columns].equals(src):
        raise PredictionIntegrityError("prediction table is misaligned with the evaluated rows")
    return PartitionForecast(partition, table, tuple(keys), spec.target_column, tuple(labels), postprocessing)


def evaluate_forecast(
    fc: PartitionForecast,
    *,
    stage: EvaluationStage,
    artifacts: Mapping[str, ArtifactRef | None],
    config: EvaluationConfig,
) -> list[EvaluationResult]:
    times = pd.to_datetime(fc.frame[fc.key_columns[-1]])
    results = []
    for label in fc.model_labels:
        results.append(
            EvaluationResult(
                model_label=label,
                artifact=artifacts.get(label),
                partition=fc.partition,
                stage=stage,
                period_start=times.min().date(),
                period_end=times.max().date(),
                n_observations=len(fc.frame),
                metrics=forecast_metrics(fc.actual, fc.predictions(label),
                                         min_denominator=config.normalized_bias_min_denominator),
            )
        )
    return results


# --------------------------------------------------------------------------- #
# Comparison
# --------------------------------------------------------------------------- #
class ComparisonRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    rank: int
    model_label: str
    model_name: str
    artifact_version: str | None
    partition: PartitionName
    n_observations: int
    mae: float
    rmse: float
    bias: float
    normalized_bias: float | None
    r2: float | None
    mae_raw: float
    config_hash: str
    data_fingerprint: str


class ModelComparison(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    partition: PartitionName
    primary_metric: str
    tie_breakers: tuple[str, ...]
    postprocessing: str
    rows: tuple[ComparisonRow, ...]
    selected_model: str
    note: str = (
        "Selected on baseline_eval only. The ranking reflects that period and is not a claim "
        "about performance under later or shifted distributions."
    )


def _metric(m: MetricSet, name: str) -> float:
    return abs(m.bias) if name == "abs_bias" else float(getattr(m, name))


def compare_models(
    results: Sequence[EvaluationResult],
    fc: PartitionForecast,
    *,
    model_names: Mapping[str, str],
    config: EvaluationConfig,
    config_hash: str,
    data_fingerprint: str,
) -> ModelComparison:
    """Rank by the primary metric, then tie-breakers, then model label (fully deterministic)."""
    if not results:
        raise ValueError("no evaluation results to compare")
    if {r.partition for r in results} != {fc.partition} or len({r.n_observations for r in results}) != 1:
        raise ValueError("models must be compared on the same partition and observations")
    order = [config.primary_metric, *config.tie_breakers]
    ranked = sorted(results, key=lambda r: (*(_metric(r.metrics, k) for k in order), r.model_label))
    core = core_bridge.rank_models({r.model_label: {config.primary_metric: _metric(r.metrics, config.primary_metric)}
                                    for r in results}, primary_metric=config.primary_metric)
    if core["best_score"] != _metric(ranked[0].metrics, config.primary_metric):
        raise RuntimeError("domain ranking disagrees with the core comparator on the primary metric")
    rows = []
    for i, r in enumerate(ranked, start=1):
        rows.append(
            ComparisonRow(
                rank=i,
                model_label=r.model_label,
                model_name=model_names[r.model_label],
                artifact_version=r.artifact.version if r.artifact else None,
                partition=r.partition,
                n_observations=r.n_observations,
                mae=r.metrics.mae,
                rmse=r.metrics.rmse,
                bias=r.metrics.bias,
                normalized_bias=r.metrics.normalized_bias,
                r2=r.metrics.r2,
                mae_raw=float(np.mean(np.abs(fc.raw(r.model_label) - fc.actual))),
                config_hash=config_hash,
                data_fingerprint=data_fingerprint,
            )
        )
    return ModelComparison(
        partition=fc.partition,
        primary_metric=config.primary_metric,
        tie_breakers=config.tie_breakers,
        postprocessing=fc.postprocessing,
        rows=tuple(rows),
        selected_model=rows[0].model_label,
    )


# --------------------------------------------------------------------------- #
# Baseline evaluation from pinned artifacts
# --------------------------------------------------------------------------- #
PROVENANCE_KEYS = ("run_id", "config_hash", "data_fingerprint", "partition_fingerprint", "feature_fingerprint")


class ArtifactProvenanceError(RuntimeError):
    """A loaded artifact was trained for a different configuration, dataset, partitioning or feature set."""


@dataclass(frozen=True)
class BaselineEvaluation:
    identity: dict[str, Any]
    trained: tuple[TrainedModel, ...]
    artifacts: tuple[ArtifactRef, ...]
    forecast: PartitionForecast
    train_results: tuple[EvaluationResult, ...]
    results: tuple[EvaluationResult, ...]
    comparison: ModelComparison
    record: dict[str, Any]


def export_forecast_csv(fc: PartitionForecast, path: Any, *, float_format: str = "%.6f") -> None:
    out = fc.frame.copy()
    time_col = fc.key_columns[-1]
    out[time_col] = pd.to_datetime(out[time_col]).dt.strftime("%Y-%m-%d")
    out.to_csv(path, index=False, float_format=float_format, lineterminator="\n")


def comparison_frame(comparison: ModelComparison) -> pd.DataFrame:
    return pd.DataFrame([r.model_dump(mode="json") for r in comparison.rows])


def load_pinned_models(prepared: Any, config: Any, *, models_dir: Any, identity: Mapping[str, Any]) -> tuple[TrainedModel, ...]:
    """Load every configured model by explicit version and verify it belongs to this run.

    Provenance (config hash, data/partition/feature fingerprints), spec and feature order
    must all match; otherwise ``ArtifactProvenanceError`` is raised. Nothing is refitted.
    """
    from .inference import load_trained_model

    trained = tuple(load_trained_model(models_dir, m.artifact_ref()) for m in config.models)
    for tm, spec in zip(trained, config.models):
        mismatch = [k for k in PROVENANCE_KEYS if tm.provenance.get(k) != identity[k]]
        if mismatch or tm.spec != spec or list(tm.feature_names) != prepared.model_feature_names:
            raise ArtifactProvenanceError(
                f"{spec.instance_label}@{spec.artifact_version} does not match this run "
                f"(mismatch: {mismatch or 'spec/features'})"
            )
    return trained


def run_baseline_evaluation(prepared: Any, config: Any, *, models_dir: Any, config_hash: str) -> BaselineEvaluation:
    """Evaluate pinned artifact versions on ``baseline_eval`` (and in-sample on train).

    Artifacts are loaded by explicit version, checked against the current run's
    identity, and proven unmodified (file digests before/after) — nothing is refitted.
    """
    from datetime import datetime, timezone

    from .records import build_identity, build_run_record, execution_metadata
    from .training import training_matrix

    started = datetime.now(timezone.utc)
    identity = build_identity(config, prepared, config_hash)
    refs = tuple(m.artifact_ref() for m in config.models)
    digests_before = {f"{r.name}@{r.version}": core_bridge.artifact_digest(models_dir, r) for r in refs}
    trained = load_pinned_models(prepared, config, models_dir=models_dir, identity=identity)

    ev = config.evaluation
    artifacts = {r.name: r for r in refs}
    matrix = training_matrix(prepared, exclude_incomplete=config.training.exclude_incomplete_feature_rows)
    fit_frame = pd.concat([matrix.keys, matrix.X, matrix.y.rename(prepared.spec.target_column)], axis=1)
    train_fc = forecast_partition(trained, fit_frame, spec=prepared.spec, partition=PartitionName.TRAIN,
                                  postprocessing=ev.postprocessing)
    train_results = evaluate_forecast(train_fc, stage=EvaluationStage.BASELINE, artifacts=artifacts, config=ev)

    eval_frame = prepared.partitions.baseline_eval
    fc = forecast_partition(trained, eval_frame, spec=prepared.spec, partition=PartitionName.BASELINE_EVAL,
                            postprocessing=ev.postprocessing)
    results = evaluate_forecast(fc, stage=EvaluationStage.BASELINE, artifacts=artifacts, config=ev)
    comparison = compare_models(results, fc, model_names={m.instance_label: m.name for m in config.models},
                                config=ev, config_hash=config_hash, data_fingerprint=prepared.data_fingerprint)
    digests_after = {f"{r.name}@{r.version}": core_bridge.artifact_digest(models_dir, r) for r in refs}
    if digests_after != digests_before:
        raise RuntimeError("an artifact changed on disk during evaluation")

    missing_feature_rows = int(eval_frame[prepared.model_feature_names].isna().any(axis=1).sum())
    integrity = {
        "observations": len(eval_frame),
        "predictions_per_model": {lbl: int(np.isfinite(fc.raw(lbl)).sum()) for lbl in fc.model_labels},
        "all_predictions_finite": all(bool(np.isfinite(fc.raw(lbl)).all()) for lbl in fc.model_labels),
        "keys_aligned_with_source_rows": True,  # enforced by forecast_partition
        "eval_rows_with_missing_features": missing_feature_rows,
        "negative_raw_predictions": {lbl: int((fc.raw(lbl) < 0).sum()) for lbl in fc.model_labels},
        "artifacts_unmodified": True,
        "holdout_accessed": prepared.partitions.holdout_accessed,
        "partitions_evaluated": ["train", "baseline_eval"],
    }
    run_record = build_run_record(config, identity, artifacts=refs, evaluations=[*train_results, *results],
                                  prepared=prepared)
    finished = datetime.now(timezone.utc)
    record = {
        "record_type": "baseline",
        "identity": identity,
        "metrics": {
            "train": {r.model_label: r.metrics.model_dump(mode="json") for r in train_results},
            "baseline_eval": {r.model_label: r.metrics.model_dump(mode="json") for r in results},
            "ranking": [row.model_label for row in comparison.rows],
            "selected_model": comparison.selected_model,
        },
        "comparison": comparison.model_dump(mode="json"),
        "integrity_checks": integrity,
        "artifacts": [{"name": r.name, "version": r.version, "sha256": digests_before[f"{r.name}@{r.version}"]}
                      for r in refs],
        "run_record": run_record.model_dump(mode="json"),
        "execution": execution_metadata(started, finished),
    }
    return BaselineEvaluation(identity, trained, refs, fc, tuple(train_results), tuple(results), comparison, record)
