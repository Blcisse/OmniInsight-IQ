"""Run identities and immutable result records.

A record has a deterministic ``identity`` (configuration, data, partition and
feature fingerprints, model specifications) and comparable ``metrics``, kept
apart from nondeterministic ``execution`` metadata (timestamps, durations,
environment). Writing a record whose file already exists never overwrites it:
an identical identity with metrics equal within tolerance is reported as
*verified*; anything else is refused.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Sequence

from .config import ExperimentConfig, capture_environment, resolve_path
from .contracts import ArtifactRef, EvaluationResult, EvaluationStage, ModelSpec, RunRecord
from .preparation import PreparedDataset


class ImmutableRecordError(RuntimeError):
    """An existing record differs from the one being written."""


class RunConfigurationError(ValueError):
    pass


def baseline_version(models: Sequence[ModelSpec]) -> str:
    """All models of one run share a single explicit artifact version."""
    if not models:
        raise RunConfigurationError("the experiment configuration defines no models")
    versions = {m.artifact_version for m in models}
    if len(versions) != 1 or None in versions:
        raise RunConfigurationError(f"all models in a run must share one explicit artifact_version (got {versions})")
    return next(iter(versions))  # type: ignore[return-value]


def run_id(config: ExperimentConfig) -> str:
    return f"{config.experiment_id}-{baseline_version(config.models)}"


def results_dir(config: ExperimentConfig, override: str | Path | None = None) -> Path:
    base = Path(override) if override is not None else resolve_path(config.artifacts.results_dir)
    return base / config.experiment_id / baseline_version(config.models)


def models_dir(config: ExperimentConfig, override: str | Path | None = None) -> Path:
    return Path(override) if override is not None else resolve_path(config.artifacts.models_dir)


def build_identity(config: ExperimentConfig, prepared: PreparedDataset, config_hash: str) -> dict[str, Any]:
    """Deterministic inputs that define a run (no timestamps, no environment)."""
    return {
        "experiment_id": config.experiment_id,
        "run_id": run_id(config),
        "config_hash": config_hash,
        "data_fingerprint": prepared.data_fingerprint,
        "partition_fingerprint": prepared.partition_fingerprint,
        "feature_fingerprint": prepared.feature_fingerprint,
        "horizon_days": prepared.task.horizon_days,
        "min_lag_days": prepared.task.min_lag_days,
        "partition_spec": prepared.partition_spec.model_dump(mode="json"),
        "model_features": prepared.model_feature_names,
        "categorical_features": prepared.categorical_feature_names,
        "models": [m.model_dump(mode="json") for m in config.models],
        "seeds": {"reproducibility": config.reproducibility.seed,
                  **{m.instance_label: m.seed for m in config.models}},
    }


def execution_metadata(started: datetime, finished: datetime) -> dict[str, Any]:
    env = capture_environment()
    return {
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
        "duration_seconds": round((finished - started).total_seconds(), 3),
        **env,
    }


def build_run_record(
    config: ExperimentConfig,
    identity: dict[str, Any],
    *,
    artifacts: Sequence[ArtifactRef],
    evaluations: Sequence[EvaluationResult],
    prepared: PreparedDataset,
) -> RunRecord:
    env = capture_environment()
    return RunRecord(
        run_id=identity["run_id"],
        experiment_id=config.experiment_id,
        stage=EvaluationStage.BASELINE,
        created_at=datetime.now(timezone.utc),
        config_hash=identity["config_hash"],
        data_fingerprint=identity["data_fingerprint"],
        seed=config.reproducibility.seed,
        python_version=env["python_version"],
        library_versions=env["library_versions"],
        git_commit=env["git_commit"],
        task=prepared.task,
        partition_spec=prepared.partition_spec,
        artifacts=tuple(artifacts),
        evaluations=tuple(evaluations),
        holdout_accessed=prepared.partitions.holdout_accessed,
    )


def _metrics_close(a: Any, b: Any, tol: float) -> bool:
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_metrics_close(a[k], b[k], tol) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_metrics_close(x, y, tol) for x, y in zip(a, b))
    if isinstance(a, float) or isinstance(b, float):
        if a is None or b is None:
            return a is b
        return math.isclose(float(a), float(b), rel_tol=tol, abs_tol=tol)
    return a == b


def compare_records(existing: dict[str, Any], new: dict[str, Any], tol: float) -> list[str]:
    """Differences between two records' deterministic identity and metrics sections."""
    problems = []
    if existing.get("identity") != new.get("identity"):
        problems.append("identity differs")
    if not _metrics_close(existing.get("metrics"), new.get("metrics"), tol):
        problems.append("metrics differ beyond tolerance")
    return problems


def write_immutable_record(path: Path, record: dict[str, Any], *, tol: float) -> Literal["written", "verified"]:
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        problems = compare_records(existing, record, tol)
        if problems:
            raise ImmutableRecordError(f"{path} already exists and differs ({'; '.join(problems)}); refusing to overwrite")
        return "verified"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    return "written"
