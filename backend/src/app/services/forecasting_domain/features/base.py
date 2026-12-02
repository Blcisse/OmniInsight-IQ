"""Feature transformer interface, train-only pipeline fitting and availability guard."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Sequence

import pandas as pd

from ..contracts import DatasetSpec, FeatureDefinition, FeatureKind, PartitionName, PartitionWindow


class LeakageError(ValueError):
    """A feature definition or request would expose information unavailable at forecast time."""


class NotFittedError(RuntimeError):
    pass


class FeatureTransformer(ABC):
    """Adds feature columns to a frame.

    Stateless transformers derive values from each row's own history; stateful
    transformers learn state in ``fit`` and must only ever be fitted on train rows.
    """

    stateful: bool = False

    def __init__(self) -> None:
        self._fitted = not self.stateful

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    @property
    def required_history_days(self) -> int:
        """Days of history needed before the first fully populated row."""
        return 0

    @abstractmethod
    def output_features(self) -> list[FeatureDefinition]: ...

    def describe(self) -> dict[str, Any]:
        return {"transformer": type(self).__name__}

    def fit(self, frame: pd.DataFrame) -> "FeatureTransformer":
        if self.stateful:
            self._fit(frame)
        self._fitted = True
        return self

    def _fit(self, frame: pd.DataFrame) -> None:  # pragma: no cover - stateless default
        return None

    def transform(self, frame: pd.DataFrame) -> pd.DataFrame:
        if not self._fitted:
            raise NotFittedError(f"{type(self).__name__} must be fitted before transform")
        new = self._compute(frame)
        clash = [c for c in new.columns if c in frame.columns]
        if clash:
            raise ValueError(f"{type(self).__name__} would overwrite existing columns {clash}")
        return pd.concat([frame, new.set_axis(frame.index)], axis=1)

    @abstractmethod
    def _compute(self, frame: pd.DataFrame) -> pd.DataFrame:
        """Return only the new feature columns, aligned row-for-row with ``frame``."""


class FeaturePipeline:
    """Ordered transformers. ``fit`` is restricted to the train window."""

    def __init__(self, transformers: Sequence[FeatureTransformer], *, time_column: str) -> None:
        names = [f.name for t in transformers for f in t.output_features()]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(f"duplicate feature names across transformers: {dupes}")
        self.transformers = list(transformers)
        self.time_column = time_column
        self.fit_window: PartitionWindow | None = None
        self.fit_rows: int | None = None

    @property
    def is_fitted(self) -> bool:
        return self.fit_window is not None

    @property
    def required_history_days(self) -> int:
        return max((t.required_history_days for t in self.transformers), default=0)

    @property
    def feature_definitions(self) -> list[FeatureDefinition]:
        return [f for t in self.transformers for f in t.output_features()]

    @property
    def feature_names(self) -> list[str]:
        return [f.name for f in self.feature_definitions]

    def describe(self) -> list[dict[str, Any]]:
        return [t.describe() for t in self.transformers]

    def fit(self, frame: pd.DataFrame, *, fit_window: PartitionWindow) -> "FeaturePipeline":
        """Fit stateful transformers on rows inside ``fit_window`` (which must be train)."""
        if fit_window.name != PartitionName.TRAIN:
            raise LeakageError(f"feature state may only be learned on train (got {fit_window.name.value})")
        times = pd.to_datetime(frame[self.time_column])
        mask = (times >= pd.Timestamp(fit_window.start)) & (times <= pd.Timestamp(fit_window.end))
        if not mask.any():
            raise ValueError("no rows inside the train window")
        work = frame
        for t in self.transformers:
            if t.stateful:
                t.fit(work.loc[mask])
            else:
                t.fit(work)
            work = t.transform(work)
        self.fit_window = fit_window
        self.fit_rows = int(mask.sum())
        return self

    def transform(self, frame: pd.DataFrame) -> pd.DataFrame:
        if not self.is_fitted:
            raise NotFittedError("FeaturePipeline must be fitted on the train window first")
        work = frame
        for t in self.transformers:
            work = t.transform(work)
        return work


def model_feature_definitions(spec: DatasetSpec, pipeline: FeaturePipeline) -> list[FeatureDefinition]:
    """Model-safe inputs: numeric raw features that are static/known in advance + safe derived features."""
    raw = [f for f in spec.features if f.model_safe and f.kind == FeatureKind.NUMERIC]
    derived = [f for f in pipeline.feature_definitions if f.model_safe]
    selected = raw + derived
    assert_features_available(spec, [f.name for f in selected], pipeline)
    return selected


def assert_features_available(spec: DatasetSpec, columns: Sequence[str], pipeline: FeaturePipeline) -> None:
    """Reject the target, entity keys, time column, observed-only and undeclared columns."""
    derived = {f.name: f for f in pipeline.feature_definitions}
    for col in columns:
        if col == spec.target_column:
            raise LeakageError(f"the target {col!r} cannot be a model input")
        if col == spec.time_column or col in spec.entity_keys:
            raise LeakageError(f"{col!r} is an index column, not a model input")
        definition = derived.get(col)
        if definition is None:
            try:
                definition = spec.feature(col)
            except KeyError:
                raise LeakageError(f"{col!r} is not a declared feature") from None
        if not definition.model_safe:
            raise LeakageError(
                f"{col!r} is {definition.availability.value!r}: not known at forecast time; use a lagged version"
            )
