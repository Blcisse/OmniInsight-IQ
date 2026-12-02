"""Model adapter protocol and registry."""
from .base import BaseForecastModel, FeatureMismatchError, ForecastModel, ModelNotFittedError
from .registry import (
    DuplicateModelError,
    ModelFactory,
    ModelRegistry,
    UnknownModelError,
    build_default_registry,
)

__all__ = [
    "BaseForecastModel",
    "DuplicateModelError",
    "FeatureMismatchError",
    "ForecastModel",
    "ModelFactory",
    "ModelNotFittedError",
    "ModelRegistry",
    "UnknownModelError",
    "build_default_registry",
]
