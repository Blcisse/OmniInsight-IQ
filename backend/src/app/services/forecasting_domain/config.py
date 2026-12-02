"""Experiment configuration: loading, validation, hashing and environment capture."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
from importlib import metadata
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .contracts import MIN_GAP_FLOOR_DAYS, ForecastTask, ModelSpec

CalendarPart = Literal[
    "day_of_week",
    "day_of_month",
    "day_of_year",
    "week_of_year",
    "month",
    "quarter",
    "year",
    "is_weekend",
    "is_month_start",
    "is_month_end",
    "day_of_week_sin",
    "day_of_week_cos",
    "day_of_year_sin",
    "day_of_year_cos",
]
RollingStatistic = Literal["mean", "std", "min", "max"]

TRACKED_LIBRARIES = ("numpy", "pandas", "scikit-learn", "scipy", "joblib", "pydantic")


class ConfigError(ValueError):
    """Raised when an experiment configuration cannot be loaded or validated."""


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PartitionLayout(_Config):
    """Partition sizes in days; windows are laid out backwards from the last timestamp."""

    gap_days: int = Field(default=MIN_GAP_FLOOR_DAYS, ge=MIN_GAP_FLOOR_DAYS)
    baseline_eval_days: int = Field(default=84, ge=7)
    recent_diagnostic_days: int = Field(default=56, ge=7)
    recent_holdout_days: int = Field(default=56, ge=7)
    min_train_days: int = Field(default=365, ge=28)


class FeatureConfig(_Config):
    target_lags_days: tuple[int, ...] = (7, 14, 21, 28)
    rolling_windows_days: tuple[int, ...] = (7, 28, 91)
    rolling_statistics: tuple[RollingStatistic, ...] = ("mean", "std")
    calendar_features: tuple[CalendarPart, ...] = (
        "day_of_week",
        "day_of_month",
        "month",
        "week_of_year",
        "is_weekend",
        "day_of_year_sin",
        "day_of_year_cos",
    )

    @field_validator("target_lags_days", "rolling_windows_days")
    @classmethod
    def _positive_sorted(cls, v: tuple[int, ...]) -> tuple[int, ...]:
        if any(x < 1 for x in v):
            raise ValueError("lags and windows must be positive")
        if len(set(v)) != len(v):
            raise ValueError("lags and windows must be unique")
        return tuple(sorted(v))

    @field_validator("rolling_statistics", "calendar_features")
    @classmethod
    def _unique(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(v)) != len(v):
            raise ValueError("entries must be unique")
        return v


class ArtifactConfig(_Config):
    models_dir: str = "domains/forecasting/artifacts/models"
    results_dir: str = "domains/forecasting/results"


class TrainingConfig(_Config):
    """Training-row policy. Warm-up rows (incomplete lag/rolling history) are excluded from fitting."""

    exclude_incomplete_feature_rows: bool = True


ErrorMetric = Literal["mae", "rmse", "abs_bias"]


class EvaluationConfig(_Config):
    primary_metric: Literal["mae", "rmse"] = "mae"
    tie_breakers: tuple[ErrorMetric, ...] = ("rmse", "abs_bias")
    postprocessing: Literal["none", "clip_non_negative"] = "clip_non_negative"
    normalized_bias_min_denominator: float = Field(default=1e-9, gt=0)
    float_tolerance: float = Field(default=1e-9, gt=0)

    @model_validator(mode="after")
    def _distinct(self) -> "EvaluationConfig":
        if self.primary_metric in self.tie_breakers or len(set(self.tie_breakers)) != len(self.tie_breakers):
            raise ValueError("tie_breakers must be distinct and exclude the primary metric")
        return self


class ReproducibilityConfig(_Config):
    seed: int = Field(default=42, ge=0)


class ImplementationConfig(_Config):
    """Opaque, industry-specific section validated by the named implementation."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    params: dict[str, Any] = Field(default_factory=dict)


class ExperimentConfig(_Config):
    schema_version: Literal["1.0"] = "1.0"
    experiment_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    description: str = ""
    task: ForecastTask = Field(default_factory=lambda: ForecastTask(horizon_days=7))
    partitions: PartitionLayout = Field(default_factory=PartitionLayout)
    features: FeatureConfig = Field(default_factory=FeatureConfig)
    models: tuple[ModelSpec, ...] = ()
    training: TrainingConfig = Field(default_factory=TrainingConfig)
    evaluation: EvaluationConfig = Field(default_factory=EvaluationConfig)
    artifacts: ArtifactConfig = Field(default_factory=ArtifactConfig)
    reproducibility: ReproducibilityConfig = Field(default_factory=ReproducibilityConfig)
    implementation: ImplementationConfig

    @model_validator(mode="after")
    def _cross_checks(self) -> "ExperimentConfig":
        if self.partitions.gap_days < self.task.required_gap_days:
            raise ValueError(
                f"partitions.gap_days={self.partitions.gap_days} must be >= {self.task.required_gap_days}"
            )
        short = [lag for lag in self.features.target_lags_days if lag < self.task.min_lag_days]
        if short:
            raise ValueError(f"target lags {short} are shorter than min_lag_days={self.task.min_lag_days}")
        labels = [m.instance_label for m in self.models]
        if len(labels) != len(set(labels)):
            raise ValueError("model labels must be unique")
        unversioned = [m.instance_label for m in self.models if m.artifact_version is None]
        if unversioned:
            raise ValueError(f"models require an explicit artifact_version: {unversioned}")
        return self


# --------------------------------------------------------------------------- #
# Loading and hashing
# --------------------------------------------------------------------------- #
def canonical_json(payload: Any) -> str:
    """Deterministic JSON encoding (sorted keys, compact, no NaN)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def config_hash(config: BaseModel) -> str:
    """sha256 of the validated configuration (defaults included, key order irrelevant)."""
    return hashlib.sha256(canonical_json(config.model_dump(mode="json")).encode("utf-8")).hexdigest()


def parse_experiment_config(payload: dict[str, Any]) -> ExperimentConfig:
    try:
        return ExperimentConfig.model_validate(payload)
    except ValidationError as exc:
        raise ConfigError(str(exc)) from exc


def load_experiment_config(path: str | Path) -> ExperimentConfig:
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"configuration file not found: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: invalid JSON ({exc})") from exc
    if not isinstance(payload, dict):
        raise ConfigError(f"{path}: top-level JSON value must be an object")
    try:
        return ExperimentConfig.model_validate(payload)
    except ValidationError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


# --------------------------------------------------------------------------- #
# Paths and environment
# --------------------------------------------------------------------------- #
def repo_root() -> Path:
    """Repository root (override with OIIQ_REPO_ROOT)."""
    override = os.environ.get("OIIQ_REPO_ROOT")
    if override:
        return Path(override).resolve()
    for parent in Path(__file__).resolve().parents:
        if (parent / "backend").is_dir() and (parent / "domains").is_dir():
            return parent
    raise RuntimeError("could not locate the repository root; set OIIQ_REPO_ROOT")


def domain_home() -> Path:
    """Root of the Forecasting Domain assets (`domains/forecasting`)."""
    return repo_root() / "domains" / "forecasting"


def resolve_path(path: str | Path) -> Path:
    """Resolve a config path; relative paths are anchored at the repository root."""
    p = Path(path)
    return p if p.is_absolute() else repo_root() / p


def library_versions() -> dict[str, str]:
    out: dict[str, str] = {}
    for name in TRACKED_LIBRARIES:
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = "not-installed"
    return out


def git_commit() -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo_root(), capture_output=True, text=True, timeout=5, check=True
        )
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return None
    return result.stdout.strip() or None


def capture_environment() -> dict[str, Any]:
    return {
        "python_version": platform.python_version(),
        "library_versions": library_versions(),
        "git_commit": git_commit(),
    }


# --------------------------------------------------------------------------- #
# Drift diagnostics configuration
# --------------------------------------------------------------------------- #
class DriftThresholds(_Config):
    """Explicit, a-priori diagnostic thresholds (heuristics, not tuned on any recent period)."""

    mae_relative_increase: float = Field(default=0.10, gt=0)
    rmse_relative_increase: float = Field(default=0.10, gt=0)
    abs_normalized_bias_increase: float = Field(default=0.05, gt=0)
    residual_ks_alpha: float = Field(default=0.01, gt=0, lt=1)
    residual_ks_min_statistic: float = Field(default=0.05, ge=0, le=1)
    feature_ks_alpha: float = Field(default=0.01, gt=0, lt=1)
    feature_ks_min_statistic: float = Field(default=0.10, ge=0, le=1)
    psi_moderate: float = Field(default=0.10, gt=0)
    psi_major: float = Field(default=0.25, gt=0)
    min_samples: int = Field(default=100, ge=2)
    relative_change_min_denominator: float = Field(default=1e-9, gt=0)

    @model_validator(mode="after")
    def _psi_order(self) -> "DriftThresholds":
        if self.psi_major <= self.psi_moderate:
            raise ValueError("psi_major must exceed psi_moderate")
        return self


class PSIConfig(_Config):
    n_bins: int = Field(default=10, ge=2, le=100)
    epsilon: float = Field(default=1e-4, gt=0, lt=0.01)
    discrete_max_levels: int = Field(default=12, ge=1)


class SegmentationConfig(_Config):
    segment_columns: tuple[str, ...] = ()
    time_period_days: int = Field(default=7, ge=1)
    min_segment_size: int = Field(default=100, ge=1)
    error_quantiles: tuple[float, ...] = (0.5, 0.9, 0.95, 0.99)

    @field_validator("error_quantiles")
    @classmethod
    def _q(cls, v: tuple[float, ...]) -> tuple[float, ...]:
        if not v or any(not 0 < q < 1 for q in v):
            raise ValueError("error quantiles must lie strictly between 0 and 1")
        return tuple(sorted(set(v)))


class DriftConfig(_Config):
    """Read-only drift diagnostic run against a pinned baseline."""

    schema_version: Literal["1.0"] = "1.0"
    diagnostic_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    diagnostic_version: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    description: str = ""
    baseline_config: str
    baseline_version: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    reference_partition: Literal["train", "baseline_eval", "recent_diagnostic"] = "baseline_eval"
    recent_partition: Literal["train", "baseline_eval", "recent_diagnostic"] = "recent_diagnostic"
    thresholds: DriftThresholds = Field(default_factory=DriftThresholds)
    psi: PSIConfig = Field(default_factory=PSIConfig)
    segmentation: SegmentationConfig = Field(default_factory=SegmentationConfig)
    seasonal_features: tuple[str, ...] = ()
    multiple_testing: Literal["holm", "none"] = "holm"
    float_tolerance: float = Field(default=1e-9, gt=0)

    @model_validator(mode="after")
    def _partitions(self) -> "DriftConfig":
        order = ["train", "baseline_eval", "recent_diagnostic"]
        if order.index(self.reference_partition) >= order.index(self.recent_partition):
            raise ValueError("reference_partition must precede recent_partition")
        return self


def load_drift_config(path: str | Path) -> DriftConfig:
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"drift configuration not found: {path}")
    try:
        return DriftConfig.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc


# --------------------------------------------------------------------------- #
# Controlled optimization configuration
# --------------------------------------------------------------------------- #
EvidenceSource = Literal["diagnostic_summary", "drift_metrics", "feature_drift"]
EvidenceOp = Literal["==", "!=", ">", ">=", "<", "<=", "contains"]
DeclaredChange = Literal["params", "seed", "feature_exclusions", "training_weighting"]


class EvidenceCheck(_Config):
    """A claim about recorded diagnostic evidence, verified against the stored records before training.

    ``pointer`` is a JSON pointer; a list element may be selected with ``[key=value,...]``,
    e.g. ``/segments[model_label=m,dimension=d,segment=s]/bias_recent``.
    """

    source: EvidenceSource
    pointer: str = Field(pattern=r"^/")
    op: EvidenceOp
    value: Any
    description: str = ""


class HypothesisSpec(_Config):
    hypothesis_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")
    baseline_model: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    observed_problem: str = Field(min_length=10)
    supporting_evidence: tuple[EvidenceCheck, ...] = ()
    proposed_modification: str = Field(min_length=10)
    declared_changes: tuple[DeclaredChange, ...] = Field(min_length=1)
    expected_direction: Literal["decrease"] = "decrease"
    evaluation_metric: Literal["mae", "rmse"] = "mae"
    success_threshold: float = Field(ge=0, description="minimum relative improvement of the evaluation metric")
    allowed_development_partition: Literal["baseline_eval"] = "baseline_eval"
    exploratory: bool = False

    @model_validator(mode="after")
    def _evidence(self) -> "HypothesisSpec":
        if not self.exploratory and not self.supporting_evidence:
            raise ValueError("a non-exploratory hypothesis needs supporting evidence checks")
        if len(set(self.declared_changes)) != len(self.declared_changes):
            raise ValueError("declared_changes must be unique")
        return self


class ExperimentSpec(_Config):
    experiment_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    hypothesis: HypothesisSpec
    model: ModelSpec
    feature_exclusions: tuple[str, ...] = ()
    training_weighting: Literal["none", "exponential_recency"] = "none"
    recency_half_life_days: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _consistency(self) -> "ExperimentSpec":
        if self.model.label not in (None, self.experiment_id):
            raise ValueError("model.label must be omitted or equal experiment_id")
        if self.model.artifact_version is None:
            raise ValueError("experiments require an explicit model.artifact_version")
        if (self.training_weighting == "exponential_recency") != (self.recency_half_life_days is not None):
            raise ValueError("recency_half_life_days is required exactly when training_weighting is exponential_recency")
        if self.model.name != self.hypothesis.baseline_model:
            raise ValueError("candidates must stay within the baseline model's estimator family")
        return self

    @property
    def candidate_spec(self) -> ModelSpec:
        return self.model.model_copy(update={"label": self.experiment_id})


class SelectionRules(_Config):
    partition: Literal["baseline_eval"] = "baseline_eval"
    primary_metric: Literal["mae", "rmse"] = "mae"
    min_relative_improvement: float = Field(default=0.005, ge=0)
    max_rmse_relative_increase: float = Field(default=0.02, ge=0)
    tie_breakers: tuple[Literal["mae", "rmse", "abs_bias"], ...] = ("rmse", "abs_bias")


class VerificationRules(_Config):
    min_relative_improvement: float = Field(default=0.005, ge=0)
    regression_threshold: float = Field(default=0.005, ge=0)
    relative_change_min_denominator: float = Field(default=1e-9, gt=0)


class ReportingConfig(_Config):
    target_label: str = "target"
    time_label: str = "date"
    representative_entity: dict[str, str] = Field(default_factory=dict)
    residual_model: str | None = None


class OptimizationConfig(_Config):
    schema_version: Literal["1.0"] = "1.0"
    optimization_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    optimization_version: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    description: str = ""
    baseline_config: str
    baseline_version: str
    baseline_model: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    diagnostic_config: str
    models_dir: str = "domains/forecasting/artifacts/optimization"
    selection: SelectionRules = Field(default_factory=SelectionRules)
    verification: VerificationRules = Field(default_factory=VerificationRules)
    reporting: ReportingConfig = Field(default_factory=ReportingConfig)
    experiments: tuple[ExperimentSpec, ...] = Field(min_length=1)
    float_tolerance: float = Field(default=1e-9, gt=0)

    @model_validator(mode="after")
    def _experiments(self) -> "OptimizationConfig":
        ids = [e.experiment_id for e in self.experiments]
        if len(ids) != len(set(ids)) or self.baseline_model in ids:
            raise ValueError("experiment ids must be unique and differ from the baseline model label")
        hyp = [e.hypothesis.hypothesis_id for e in self.experiments]
        if len(hyp) != len(set(hyp)):
            raise ValueError("hypothesis ids must be unique")
        for e in self.experiments:
            if e.hypothesis.baseline_model != self.baseline_model:
                raise ValueError(f"{e.experiment_id}: hypothesis targets a different baseline model")
            if e.hypothesis.evaluation_metric != self.selection.primary_metric:
                raise ValueError(f"{e.experiment_id}: evaluation metric must match the selection primary metric")
        return self


def load_optimization_config(path: str | Path) -> OptimizationConfig:
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"optimization configuration not found: {path}")
    try:
        return OptimizationConfig.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
