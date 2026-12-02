"""scikit-learn forecasting adapters: RandomForest, HistGradientBoosting and Ridge.

Each adapter validates its hyperparameters strictly (unknown or unsafe keys are
rejected), takes its seed from ``ModelSpec.seed`` and owns its model-specific
preprocessing. Categorical inputs are integer category codes (``-1`` = unknown).
"""
from __future__ import annotations

from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor, RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from ..contracts import ModelSpec
from .base import BaseForecastModel
from .registry import ModelRegistry

DEFAULT_SEED = 42


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RandomForestParams(_Params):
    n_estimators: int = Field(default=100, ge=1, le=2000)
    max_depth: int | None = Field(default=None, ge=1)
    min_samples_leaf: int = Field(default=1, ge=1)
    max_features: float | Literal["sqrt", "log2"] | None = 1.0
    max_samples: float | None = Field(default=None, gt=0, le=1)
    n_jobs: int | None = None


class HistGradientBoostingParams(_Params):
    loss: Literal["squared_error", "poisson"] = "squared_error"
    learning_rate: float = Field(default=0.1, gt=0, le=1)
    max_iter: int = Field(default=100, ge=1, le=10000)
    max_depth: int | None = Field(default=None, ge=1)
    max_leaf_nodes: int | None = Field(default=31, ge=2)
    min_samples_leaf: int = Field(default=20, ge=1)
    l2_regularization: float = Field(default=0.0, ge=0)
    max_bins: int = Field(default=255, ge=2, le=255)


class RidgeParams(_Params):
    alpha: float = Field(default=1.0, ge=0)
    fit_intercept: bool = True


class ModelConfigError(ValueError):
    pass


def _parse(params_cls: type[_Params], spec: ModelSpec) -> Any:
    try:
        return params_cls.model_validate(spec.params)
    except ValidationError as exc:
        raise ModelConfigError(f"invalid parameters for {spec.instance_label!r}: {exc}") from exc


def _seed(spec: ModelSpec) -> int:
    return DEFAULT_SEED if spec.seed is None else spec.seed


class RandomForestForecaster(BaseForecastModel):
    """Random forest on numeric inputs plus ordinal category codes; no scaling.

    Missing values are handled natively by scikit-learn's tree splitter.
    """

    supports_sample_weight = True

    def __init__(self, spec: ModelSpec) -> None:
        super().__init__(spec)
        self.params = _parse(RandomForestParams, spec)

    def build_estimator(self) -> RandomForestRegressor:
        p = self.params
        return RandomForestRegressor(
            n_estimators=p.n_estimators,
            max_depth=p.max_depth,
            min_samples_leaf=p.min_samples_leaf,
            max_features=p.max_features,
            max_samples=p.max_samples,
            bootstrap=True,
            n_jobs=p.n_jobs,
            random_state=_seed(self.spec),
        )

    def _fit(self, X: pd.DataFrame, y: pd.Series) -> None:
        self.estimator_ = self.build_estimator().fit(X.to_numpy(dtype=float), y.to_numpy(),
                                                     sample_weight=self._fit_sample_weight)

    def _predict(self, X: pd.DataFrame) -> np.ndarray:
        return self.estimator_.predict(X.to_numpy(dtype=float))


class HistGradientBoostingForecaster(BaseForecastModel):
    """Gradient boosting with native categorical splits and native missing-value handling.

    Early stopping is disabled: it would draw a random (non-chronological) validation split.
    """

    supports_sample_weight = True

    def __init__(self, spec: ModelSpec) -> None:
        super().__init__(spec)
        self.params = _parse(HistGradientBoostingParams, spec)

    def build_estimator(self, categorical_mask: list[bool]) -> HistGradientBoostingRegressor:
        p = self.params
        return HistGradientBoostingRegressor(
            loss=getattr(p, "loss", "squared_error"),
            learning_rate=p.learning_rate,
            max_iter=p.max_iter,
            max_depth=p.max_depth,
            max_leaf_nodes=p.max_leaf_nodes,
            min_samples_leaf=p.min_samples_leaf,
            l2_regularization=p.l2_regularization,
            max_bins=p.max_bins,
            categorical_features=categorical_mask if any(categorical_mask) else None,
            early_stopping=False,
            random_state=_seed(self.spec),
        )

    def _matrix(self, X: pd.DataFrame) -> np.ndarray:
        arr = X.to_numpy(dtype=float).copy()
        for i, col in enumerate(X.columns):
            if col in self.categorical_features_:
                arr[arr[:, i] < 0, i] = np.nan  # unknown category → missing
        return arr

    def _fit(self, X: pd.DataFrame, y: pd.Series) -> None:
        mask = [c in self.categorical_features_ for c in X.columns]
        for col in self.categorical_features_:
            if X[col].max() >= self.params.max_bins:
                raise ModelConfigError(f"categorical {col!r} has codes >= max_bins={self.params.max_bins}")
        self.estimator_ = self.build_estimator(mask).fit(self._matrix(X), y.to_numpy(),
                                                         sample_weight=self._fit_sample_weight)

    def _predict(self, X: pd.DataFrame) -> np.ndarray:
        return self.estimator_.predict(self._matrix(X))


class RidgeForecaster(BaseForecastModel):
    """Ridge regression: median imputation + standard scaling for numeric inputs,
    one-hot encoding (unknown categories ignored) for categorical codes."""

    supports_sample_weight = True

    def __init__(self, spec: ModelSpec) -> None:
        super().__init__(spec)
        self.params = _parse(RidgeParams, spec)

    def build_estimator(self, numeric: list[str], categorical: list[str]) -> Pipeline:
        numeric_pipe = Pipeline(
            [("impute", SimpleImputer(strategy="median", keep_empty_features=True)), ("scale", StandardScaler())]
        )
        transformers = [("num", numeric_pipe, numeric)]
        if categorical:
            transformers.append(
                ("cat", OneHotEncoder(handle_unknown="ignore", sparse_output=False, dtype=np.float64), categorical)
            )
        pre = ColumnTransformer(transformers, remainder="drop", verbose_feature_names_out=False)
        return Pipeline(
            [("pre", pre), ("ridge", Ridge(alpha=self.params.alpha, fit_intercept=self.params.fit_intercept))]
        )

    def _frame(self, X: pd.DataFrame) -> pd.DataFrame:
        out = X.astype(float)
        for col in self.categorical_features_:
            out[col] = X[col].astype(np.int64)
        return out

    def _fit(self, X: pd.DataFrame, y: pd.Series) -> None:
        categorical = [c for c in X.columns if c in self.categorical_features_]
        numeric = [c for c in X.columns if c not in self.categorical_features_]
        self.estimator_ = self.build_estimator(numeric, categorical).fit(
            self._frame(X), y.to_numpy(), ridge__sample_weight=self._fit_sample_weight)

    def _predict(self, X: pd.DataFrame) -> np.ndarray:
        return self.estimator_.predict(self._frame(X))


SKLEARN_MODELS: dict[str, tuple[type[BaseForecastModel], str]] = {
    "random_forest": (RandomForestForecaster, "RandomForestRegressor; ordinal codes, native missing values"),
    "hist_gradient_boosting": (HistGradientBoostingForecaster, "HistGradientBoostingRegressor; native categoricals"),
    "ridge": (RidgeForecaster, "Ridge; median impute + scale numeric, one-hot categorical"),
}


def register_sklearn_models(registry: ModelRegistry) -> ModelRegistry:
    for name, (cls, description) in SKLEARN_MODELS.items():
        registry.register(name, cls, description=description)
    return registry
