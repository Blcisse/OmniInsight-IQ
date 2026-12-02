"""Model adapter protocol shared by every forecasting model."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Protocol, runtime_checkable

import numpy as np
import pandas as pd

from ..contracts import ModelSpec


class ModelNotFittedError(RuntimeError):
    pass


class FeatureMismatchError(ValueError):
    pass


@runtime_checkable
class ForecastModel(Protocol):
    """Structural interface every adapter satisfies."""

    spec: ModelSpec

    def fit(self, X: pd.DataFrame, y: pd.Series) -> "ForecastModel": ...

    def predict(self, X: pd.DataFrame) -> np.ndarray: ...

    def get_params(self) -> dict[str, Any]: ...


class BaseForecastModel(ABC):
    """Template adapter: input validation, seed exposure and a fixed feature order.

    Subclasses implement ``_fit`` and ``_predict`` only.
    """

    def __init__(self, spec: ModelSpec) -> None:
        self.spec = spec
        self.feature_names_: tuple[str, ...] | None = None

    @property
    def seed(self) -> int | None:
        return self.spec.seed

    @property
    def is_fitted(self) -> bool:
        return self.feature_names_ is not None

    def get_params(self) -> dict[str, Any]:
        return dict(self.spec.params)

    def fit(self, X: pd.DataFrame, y: pd.Series) -> "BaseForecastModel":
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
        self._fit(X, pd.Series(y_arr, index=X.index))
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
