"""Industry-agnostic contracts for the OIIQ Forecasting Domain.

Every structure exchanged between domain components is a validated, immutable
Pydantic model. Contracts describe entities, timestamps, targets and features
generically; industry implementations map their own fields onto them.
"""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: Minimum distance (days) between a forecast target and any target-derived input.
MIN_LAG_FLOOR_DAYS = 7
#: Minimum number of excluded days between consecutive chronological partitions.
MIN_GAP_FLOOR_DAYS = 7

_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]*$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _check_identifier(value: str, what: str) -> str:
    if not _IDENTIFIER.match(value):
        raise ValueError(f"{what} must be lower snake_case (got {value!r})")
    return value


# --------------------------------------------------------------------------- #
# Dataset description
# --------------------------------------------------------------------------- #
class FeatureKind(str, Enum):
    NUMERIC = "numeric"
    CATEGORICAL = "categorical"


class FeatureAvailability(str, Enum):
    """When a feature value is known relative to the forecast origin.

    - ``static``: fixed entity attribute, known at any time.
    - ``known_in_advance``: value for time ``t`` is known before ``t`` (calendar, plans).
    - ``observed``: only known once time ``t`` has happened; never a direct model input.
    - ``lagged``: derived exclusively from values at or before ``t - min_lag_days``.
    """

    STATIC = "static"
    KNOWN_IN_ADVANCE = "known_in_advance"
    OBSERVED = "observed"
    LAGGED = "lagged"


MODEL_SAFE_AVAILABILITY = frozenset(
    {FeatureAvailability.STATIC, FeatureAvailability.KNOWN_IN_ADVANCE, FeatureAvailability.LAGGED}
)


class FeatureDefinition(_Contract):
    name: str = Field(min_length=1)
    kind: FeatureKind = FeatureKind.NUMERIC
    availability: FeatureAvailability
    required: bool = True
    description: str = ""

    @property
    def model_safe(self) -> bool:
        return self.availability in MODEL_SAFE_AVAILABILITY


class DatasetSpec(_Contract):
    """Generic description of a panel of time series (entities x timestamps)."""

    name: str
    entity_keys: tuple[str, ...] = Field(min_length=1)
    time_column: str = Field(min_length=1)
    target_column: str = Field(min_length=1)
    features: tuple[FeatureDefinition, ...] = ()
    frequency: Literal["D"] = "D"
    non_negative_target: bool = True

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return _check_identifier(v, "DatasetSpec.name")

    @model_validator(mode="after")
    def _unique_columns(self) -> "DatasetSpec":
        cols = [*self.entity_keys, self.time_column, self.target_column, *(f.name for f in self.features)]
        if any(not c.strip() for c in cols):
            raise ValueError("column names must be non-empty")
        dupes = sorted({c for c in cols if cols.count(c) > 1})
        if dupes:
            raise ValueError(f"column names must be unique across roles: {dupes}")
        return self

    @property
    def feature_names(self) -> tuple[str, ...]:
        return tuple(f.name for f in self.features)

    @property
    def required_columns(self) -> tuple[str, ...]:
        req = tuple(f.name for f in self.features if f.required)
        return (*self.entity_keys, self.time_column, self.target_column, *req)

    @property
    def all_columns(self) -> tuple[str, ...]:
        return (*self.entity_keys, self.time_column, self.target_column, *self.feature_names)

    def feature(self, name: str) -> FeatureDefinition:
        for f in self.features:
            if f.name == name:
                return f
        raise KeyError(name)


# --------------------------------------------------------------------------- #
# Forecast task and partitions
# --------------------------------------------------------------------------- #
class ForecastTask(_Contract):
    """Forecast horizon and the leakage floor derived from it."""

    horizon_days: int = Field(default=7, ge=1, le=366)
    min_lag_days: int
    frequency: Literal["D"] = "D"

    @model_validator(mode="before")
    @classmethod
    def _default_lag(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("min_lag_days") is None:
            data = dict(data)
            data["min_lag_days"] = max(MIN_LAG_FLOOR_DAYS, int(data.get("horizon_days", 7)))
        return data

    @model_validator(mode="after")
    def _lag_floor(self) -> "ForecastTask":
        floor = max(MIN_LAG_FLOOR_DAYS, self.horizon_days)
        if self.min_lag_days < floor:
            raise ValueError(
                f"min_lag_days={self.min_lag_days} must be >= max({MIN_LAG_FLOOR_DAYS}, horizon_days)={floor}"
            )
        return self

    @property
    def required_gap_days(self) -> int:
        return max(MIN_GAP_FLOOR_DAYS, self.horizon_days)


class PartitionName(str, Enum):
    TRAIN = "train"
    BASELINE_EVAL = "baseline_eval"
    RECENT_DIAGNOSTIC = "recent_diagnostic"
    RECENT_HOLDOUT = "recent_holdout"


PARTITION_ORDER: tuple[PartitionName, ...] = (
    PartitionName.TRAIN,
    PartitionName.BASELINE_EVAL,
    PartitionName.RECENT_DIAGNOSTIC,
    PartitionName.RECENT_HOLDOUT,
)


class PartitionWindow(_Contract):
    name: PartitionName
    start: date
    end: date

    @model_validator(mode="after")
    def _ordered(self) -> "PartitionWindow":
        if self.start > self.end:
            raise ValueError(f"{self.name.value}: start {self.start} is after end {self.end}")
        return self

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


class PartitionSpec(_Contract):
    """Four strictly ordered, non-overlapping chronological windows separated by gaps."""

    windows: tuple[PartitionWindow, ...]
    gap_days: int = Field(ge=MIN_GAP_FLOOR_DAYS)

    @model_validator(mode="after")
    def _layout(self) -> "PartitionSpec":
        names = tuple(w.name for w in self.windows)
        if names != PARTITION_ORDER:
            raise ValueError(f"partitions must be exactly {[p.value for p in PARTITION_ORDER]} in order")
        for a, b in zip(self.windows, self.windows[1:]):
            gap = (b.start - a.end).days - 1
            if gap < 0:
                raise ValueError(f"{a.name.value} and {b.name.value} overlap")
            if gap < self.gap_days:
                raise ValueError(
                    f"gap between {a.name.value} and {b.name.value} is {gap} days; {self.gap_days} required"
                )
        return self

    def window(self, name: PartitionName | str) -> PartitionWindow:
        name = PartitionName(name)
        return next(w for w in self.windows if w.name == name)

    def gap_between(self, first: PartitionName | str, second: PartitionName | str) -> int:
        return (self.window(second).start - self.window(first).end).days - 1

    @property
    def start(self) -> date:
        return self.windows[0].start

    @property
    def end(self) -> date:
        return self.windows[-1].end

    def assert_compatible(self, task: ForecastTask) -> None:
        if self.gap_days < task.required_gap_days:
            raise ValueError(
                f"gap_days={self.gap_days} is smaller than the task's required gap {task.required_gap_days}"
            )


# --------------------------------------------------------------------------- #
# Models and artifacts
# --------------------------------------------------------------------------- #
class ArtifactRef(_Contract):
    """Explicit reference to one persisted artifact version (never 'latest')."""

    name: str
    version: str

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return _check_identifier(v, "ArtifactRef.name")

    @field_validator("version")
    @classmethod
    def _version(cls, v: str) -> str:
        if not _VERSION.match(v):
            raise ValueError(f"invalid artifact version {v!r}")
        return v


class ModelSpec(_Contract):
    """A configured model instance: registry key, hyperparameters, seed and version."""

    name: str
    label: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    seed: int | None = Field(default=None, ge=0)
    artifact_version: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return _check_identifier(v, "ModelSpec.name")

    @field_validator("label")
    @classmethod
    def _label(cls, v: str | None) -> str | None:
        return None if v is None else _check_identifier(v, "ModelSpec.label")

    @field_validator("artifact_version")
    @classmethod
    def _version(cls, v: str | None) -> str | None:
        if v is not None and not _VERSION.match(v):
            raise ValueError(f"invalid artifact version {v!r}")
        return v

    @field_validator("params")
    @classmethod
    def _serialisable(cls, v: dict[str, Any]) -> dict[str, Any]:
        try:
            json.dumps(v, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"model params must be JSON-serialisable: {exc}") from exc
        return v

    @property
    def instance_label(self) -> str:
        return self.label or self.name

    def artifact_ref(self) -> ArtifactRef:
        if self.artifact_version is None:
            raise ValueError(f"model {self.instance_label!r} has no explicit artifact_version")
        return ArtifactRef(name=self.instance_label, version=self.artifact_version)


# --------------------------------------------------------------------------- #
# Evaluation and run records
# --------------------------------------------------------------------------- #
class EvaluationStage(str, Enum):
    BASELINE = "baseline"
    DIAGNOSTIC = "diagnostic"
    OPTIMIZATION = "optimization"
    FINAL_VERIFICATION = "final_verification"


class MetricSet(_Contract):
    mae: float = Field(ge=0)
    rmse: float = Field(ge=0)
    bias: float
    normalized_bias: float | None = None
    r2: float | None = None

    @model_validator(mode="after")
    def _consistent(self) -> "MetricSet":
        for key, value in self.model_dump().items():
            if value is not None and not math.isfinite(value):
                raise ValueError(f"metric {key} must be finite")
        if self.rmse + 1e-9 < self.mae:
            raise ValueError("rmse cannot be smaller than mae")
        return self


class EvaluationResult(_Contract):
    model_label: str
    artifact: ArtifactRef | None = None
    partition: PartitionName
    stage: EvaluationStage
    period_start: date
    period_end: date
    n_observations: int = Field(ge=1)
    metrics: MetricSet

    @model_validator(mode="after")
    def _rules(self) -> "EvaluationResult":
        if self.period_start > self.period_end:
            raise ValueError("period_start is after period_end")
        if self.partition == PartitionName.RECENT_HOLDOUT and self.stage != EvaluationStage.FINAL_VERIFICATION:
            raise ValueError("recent_holdout may only be evaluated in the final_verification stage")
        return self


class RunRecord(_Contract):
    """Reproducibility record written for every forecasting run."""

    run_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    experiment_id: str
    stage: EvaluationStage
    created_at: datetime
    config_hash: str
    data_fingerprint: str
    seed: int = Field(ge=0)
    python_version: str
    library_versions: dict[str, str]
    git_commit: str | None = None
    task: ForecastTask
    partition_spec: PartitionSpec | None = None
    artifacts: tuple[ArtifactRef, ...] = ()
    evaluations: tuple[EvaluationResult, ...] = ()
    holdout_accessed: bool = False

    @field_validator("config_hash", "data_fingerprint")
    @classmethod
    def _sha(cls, v: str) -> str:
        if not _SHA256.match(v):
            raise ValueError("expected a lowercase sha256 hex digest")
        return v

    @field_validator("created_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("created_at must be timezone-aware")
        return v

    @model_validator(mode="after")
    def _audit(self) -> "RunRecord":
        refs = [(a.name, a.version) for a in self.artifacts]
        if len(refs) != len(set(refs)):
            raise ValueError("duplicate artifact references")
        touched = any(e.partition == PartitionName.RECENT_HOLDOUT for e in self.evaluations)
        if touched and not self.holdout_accessed:
            raise ValueError("holdout evaluations require holdout_accessed=True")
        if self.holdout_accessed and self.stage != EvaluationStage.FINAL_VERIFICATION:
            raise ValueError("holdout access is only permitted in the final_verification stage")
        return self
