"""Model adapter protocol and registry."""
from .base import BaseForecastModel, FeatureMismatchError, ForecastModel, ModelNotFittedError, TrainedModel
from .registry import (
    DuplicateModelError,
    ModelFactory,
    ModelRegistry,
    UnknownModelError,
    build_default_registry,
)
from .sklearn_adapters import (
    SKLEARN_MODELS,
    HistGradientBoostingForecaster,
    ModelConfigError,
    RandomForestForecaster,
    RidgeForecaster,
    register_sklearn_models,
)

__all__ = [
    "SKLEARN_MODELS",
    "BaseForecastModel",
    "HistGradientBoostingForecaster",
    "ModelConfigError",
    "RandomForestForecaster",
    "RidgeForecaster",
    "TrainedModel",
    "register_sklearn_models",
    "DuplicateModelError",
    "FeatureMismatchError",
    "ForecastModel",
    "ModelFactory",
    "ModelNotFittedError",
    "ModelRegistry",
    "UnknownModelError",
    "build_default_registry",
]
