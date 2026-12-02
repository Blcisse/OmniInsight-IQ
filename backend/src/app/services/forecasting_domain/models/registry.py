"""Registry mapping model names to adapter factories."""
from __future__ import annotations

import re
from typing import Callable

from ..contracts import ModelSpec
from .base import ForecastModel

ModelFactory = Callable[[ModelSpec], ForecastModel]
_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


class DuplicateModelError(ValueError):
    pass


class UnknownModelError(LookupError):
    pass


class ModelRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, ModelFactory] = {}
        self._descriptions: dict[str, str] = {}

    def register(self, name: str, factory: ModelFactory, *, description: str = "") -> None:
        if not _NAME.match(name):
            raise ValueError(f"model name must be lower snake_case (got {name!r})")
        if not callable(factory):
            raise TypeError("factory must be callable")
        if name in self._factories:
            raise DuplicateModelError(f"model {name!r} is already registered")
        self._factories[name] = factory
        self._descriptions[name] = description

    def create(self, spec: ModelSpec) -> ForecastModel:
        try:
            factory = self._factories[spec.name]
        except KeyError:
            raise UnknownModelError(
                f"model {spec.name!r} is not registered (available: {self.names()})"
            ) from None
        model = factory(spec)
        if not isinstance(model, ForecastModel):
            raise TypeError(f"factory for {spec.name!r} did not return a ForecastModel")
        if model.spec != spec:
            raise TypeError(f"factory for {spec.name!r} did not bind the requested ModelSpec")
        return model

    def names(self) -> list[str]:
        return sorted(self._factories)

    def describe(self) -> dict[str, str]:
        return {n: self._descriptions[n] for n in self.names()}

    def __contains__(self, name: object) -> bool:
        return name in self._factories

    def __len__(self) -> int:
        return len(self._factories)


def build_default_registry() -> ModelRegistry:
    """Fresh registry with the approved scikit-learn adapters registered."""
    from .sklearn_adapters import register_sklearn_models

    return register_sklearn_models(ModelRegistry())
