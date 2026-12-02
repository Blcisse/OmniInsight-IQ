"""Model adapter protocol shared by every forecasting model."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence, runtime_checkable

import numpy as np
import pandas as pd

from ..contracts import ModelSpec, PartitionWindow


class ModelNotFittedError(RuntimeError):
    pass


class FeatureMismatchError(ValueError):
    pass


@runtime_checkable
class ForecastModel(Protocol):
    """Structural interface every adapter satisfies."""

    spec: ModelSpec

    def fit(
        self, X: pd.DataFrame, y: pd.Series, *, categorical_features: Sequence[str] = (),
        sample_weight: Any = None,
    ) -> "ForecastModel": ...

    def predict(self, X: pd.DataFrame) -> np.ndarray: ...

    def get_params(self) -> dict[str, Any]: ...


class BaseForecastModel(ABC):
    """Template adapter: input validation, seed exposure and a fixed feature order.

    Subclasses implement ``_fit`` and ``_predict`` only. Adapters that honour training
    weights set ``supports_sample_weight = True`` and read ``self._fit_sample_weight``.
    """

    supports_sample_weight = False

    def __init__(self, spec: ModelSpec) -> None:
        self.spec = spec
        self.feature_names_: tuple[str, ...] | None = None
        self.categorical_features_: tuple[str, ...] = ()

    @property
    def seed(self) -> int | None:
        return self.spec.seed

    @property
    def is_fitted(self) -> bool:
        return self.feature_names_ is not None

    def get_params(self) -> dict[str, Any]:
        return dict(self.spec.params)

    def fit(
        self, X: pd.DataFrame, y: pd.Series, *, categorical_features: Sequence[str] = (),
        sample_weight: Any = None,
    ) -> "BaseForecastModel":
        """Fit on ``X``; ``categorical_features`` names columns holding integer category codes."""
        if not isinstance(X, pd.DataFrame):
            raise TypeError("X must be a pandas DataFrame")
        if X.empty or X.shape[1] == 0:
            raise ValueError("X must contain at least one row and one column")
        y_arr = np.asarray(y, dtype=float)
        if y_arr.shape != (len(X),):
            raise ValueError(f"y has shape {y_arr.shape}; expected ({len(X)},)")
        if not np.isfinite(y_arr).all():
            raise ValueError("y contains missing or non-finite values")
        if len(set(X.columns)) != X.shape[1]:
            raise ValueError("X has duplicate column names")
        unknown = [c for c in categorical_features if c not in X.columns]
        if unknown:
            raise ValueError(f"categorical features not in X: {unknown}")
        weights = None
        if sample_weight is not None:
            if not self.supports_sample_weight:
                raise ValueError(f"{type(self).__name__} does not support sample weights")
            weights = np.asarray(sample_weight, dtype=float)
            if weights.shape != (len(X),) or not np.isfinite(weights).all() or (weights < 0).any() or weights.sum() <= 0:
                raise ValueError("sample_weight must be finite, non-negative, aligned with X and not all zero")
        self.categorical_features_ = tuple(categorical_features)
        self._fit_sample_weight = weights
        try:
            self._fit(X, pd.Series(y_arr, index=X.index))
        finally:
            del self._fit_sample_weight  # never persisted with the model
        self.feature_names_ = tuple(str(c) for c in X.columns)
        return self

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        if not self.is_fitted:
            raise ModelNotFittedError(f"{self.spec.instance_label} has not been fitted")
        if tuple(str(c) for c in X.columns) != self.feature_names_:
            raise FeatureMismatchError(
                f"{self.spec.instance_label}: prediction columns differ from training columns"
            )
        preds = np.asarray(self._predict(X), dtype=float).reshape(-1)
        if preds.shape != (len(X),):
            raise RuntimeError("adapter returned an unexpected prediction shape")
        return preds

    @abstractmethod
    def _fit(self, X: pd.DataFrame, y: pd.Series) -> None: ...

    @abstractmethod
    def _predict(self, X: pd.DataFrame) -> np.ndarray: ...


@dataclass(frozen=True)
class TrainedModel:
    """A fitted adapter plus everything needed to reuse it without refitting.

    ``feature_pipeline`` (optional) is the fitted feature pipeline the model was trained
    with; ``provenance`` records configuration/data identities for audit.
    """

    spec: ModelSpec
    model: ForecastModel
    feature_names: tuple[str, ...]
    n_train_rows: int
    fit_window: PartitionWindow | None = None
    categorical_features: tuple[str, ...] = ()
    feature_pipeline: Any = None
    provenance: dict[str, Any] = field(default_factory=dict)
