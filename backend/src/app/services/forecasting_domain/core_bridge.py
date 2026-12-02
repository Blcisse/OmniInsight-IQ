"""The single integration point between the Forecasting Domain and OIIQ core.

Only the utilities approved in the domain blueprint are exposed here:

- versioned artifact persistence (``src.ai.model_training.save_load_model``)
- regression metrics and model ranking (``src.ai.model_training.evaluate_model``)
- tabular file loading (``src.ai.model_training.dataset_loader.load_dataset``)

Deliberately *not* exposed: the shuffled ``train_test_split_df``, the generic
``build_preprocess_pipeline`` (incompatible with the pinned scikit-learn) and
the legacy forecast inference helpers that refit loaded models.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

from src.ai.model_training import dataset_loader as _core_data
from src.ai.model_training import evaluate_model as _core_eval
from src.ai.model_training import save_load_model as _core_artifacts

from .contracts import ArtifactRef

APPROVED_CORE_MODULES = (
    "src.ai.model_training.save_load_model",
    "src.ai.model_training.evaluate_model",
    "src.ai.model_training.dataset_loader",
)
_RESERVED_METADATA_KEYS = frozenset({"name", "version", "framework", "artifact", "created_at"})


class ArtifactExistsError(FileExistsError):
    """An artifact version already exists; versions are immutable."""


class ArtifactNotFoundError(FileNotFoundError):
    """The explicitly requested artifact version does not exist."""


def _version_dir(models_dir: str | Path, ref: ArtifactRef) -> Path:
    return Path(models_dir) / ref.name / ref.version


def save_artifact(
    obj: Any, models_dir: str | Path, ref: ArtifactRef, *, metadata: Mapping[str, Any] | None = None
) -> ArtifactRef:
    """Persist ``obj`` under exactly ``ref.version``; never overwrite or rename a version."""
    if _version_dir(models_dir, ref).exists():
        raise ArtifactExistsError(f"artifact {ref.name}@{ref.version} already exists in {models_dir}")
    extra = dict(metadata or {})
    clash = _RESERVED_METADATA_KEYS & extra.keys()
    if clash:
        raise ValueError(f"metadata keys reserved by core persistence: {sorted(clash)}")
    json.dumps(extra, allow_nan=False)  # metadata must be JSON-serialisable
    written = _core_artifacts.save_model(
        obj, models_dir, ref.name, framework="sklearn", version=ref.version, extra_meta=extra
    )
    if written != ref.version:  # pragma: no cover - guarded by the existence check above
        raise RuntimeError(f"core persistence wrote version {written!r} instead of {ref.version!r}")
    return ref


def load_artifact(models_dir: str | Path, ref: ArtifactRef) -> Any:
    """Load exactly ``ref.version`` (no implicit 'latest' resolution)."""
    if not (_version_dir(models_dir, ref) / "metadata.json").is_file():
        raise ArtifactNotFoundError(f"artifact {ref.name}@{ref.version} not found in {models_dir}")
    return _core_artifacts.load_model(models_dir, ref.name, version=ref.version)


def read_artifact_metadata(models_dir: str | Path, ref: ArtifactRef) -> dict[str, Any]:
    path = _version_dir(models_dir, ref) / "metadata.json"
    if not path.is_file():
        raise ArtifactNotFoundError(f"artifact {ref.name}@{ref.version} not found in {models_dir}")
    return json.loads(path.read_text(encoding="utf-8"))


def artifact_digest(models_dir: str | Path, ref: ArtifactRef) -> str:
    """sha256 over every file of one artifact version (used to prove loads never mutate it)."""
    root = _version_dir(models_dir, ref)
    if not (root / "metadata.json").is_file():
        raise ArtifactNotFoundError(f"artifact {ref.name}@{ref.version} not found in {models_dir}")
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def list_artifact_versions(models_dir: str | Path, name: str) -> list[str]:
    if not (Path(models_dir) / name).is_dir():
        return []
    return sorted(_core_artifacts.list_models(models_dir, name).get(name, []))


def regression_metrics(y_true: Any, y_pred: Any) -> dict[str, float]:
    """MAE, RMSE and R2 from the core evaluator."""
    return _core_eval.evaluate_regression(y_true, y_pred)


def rank_models(metrics_by_label: Mapping[str, Mapping[str, float]], primary_metric: str = "mae") -> dict[str, Any]:
    """Rank models by an error metric (lower is better) using the core comparator."""
    if primary_metric not in {"mae", "rmse", "mape"}:
        raise ValueError("primary_metric must be an error metric: mae, rmse or mape")
    return _core_eval.compare_models(
        {k: dict(v) for k, v in metrics_by_label.items()}, task="regression", primary_metric=primary_metric
    )


def load_tabular(path: str | Path, **read_kwargs: Any):
    """Load a CSV/JSON/Parquet/Excel file into a DataFrame via the core loader."""
    return _core_data.load_dataset(path, **read_kwargs)
