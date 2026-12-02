"""Shared fixtures for the isolated Forecasting Domain test suite (no DB, no frontend)."""
from __future__ import annotations

import copy
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src.app.services.forecasting_domain.contracts import ModelSpec
from src.app.services.forecasting_domain.models import BaseForecastModel, ModelRegistry

REPO_ROOT = Path(__file__).resolve().parents[3]
DOMAIN_PKG = REPO_ROOT / "backend" / "src" / "app" / "services" / "forecasting_domain"
RETAIL_PKG = REPO_ROOT / "backend" / "src" / "app" / "services" / "forecasting_retail"
BASELINE_CONFIG = REPO_ROOT / "domains" / "forecasting" / "configs" / "retail" / "baseline.json"


class MeanModel(BaseForecastModel):
    """Minimal test adapter: predicts the training mean plus a seeded constant."""

    def _fit(self, X: pd.DataFrame, y: pd.Series) -> None:
        rng = np.random.default_rng(self.seed)
        self.level_ = float(y.mean()) + float(rng.normal(0.0, self.spec.params.get("jitter", 0.0)))

    def _predict(self, X: pd.DataFrame) -> np.ndarray:
        return np.full(len(X), self.level_)


@pytest.fixture
def registry() -> ModelRegistry:
    reg = ModelRegistry()
    reg.register("mean_model", MeanModel, description="test-only mean predictor")
    return reg


@pytest.fixture
def mean_spec() -> ModelSpec:
    return ModelSpec(name="mean_model", label="mean_v", seed=7, artifact_version="v1", params={"jitter": 0.5})


@pytest.fixture
def toy_xy() -> tuple[pd.DataFrame, pd.Series]:
    rng = np.random.default_rng(0)
    X = pd.DataFrame({"a": rng.normal(size=50), "b": rng.normal(size=50)})
    y = pd.Series(10 + rng.normal(size=50))
    return X, y


def make_panel(n_entities: int = 3, days: int = 400, seed: int = 0, start: str = "2024-01-01") -> pd.DataFrame:
    """Generic toy panel: entity_id, segment, ts, y (target), x_known, x_obs."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range(start, periods=days, freq="D")
    rows = []
    for e in range(n_entities):
        level = 10 * (e + 1)
        y = level + 3 * np.sin(np.arange(days) * 2 * np.pi / 7) + rng.normal(0, 1, days)
        rows.append(
            pd.DataFrame(
                {
                    "entity_id": f"E{e}",
                    "segment": "seg_a" if e % 2 == 0 else "seg_b",
                    "ts": dates,
                    "y": np.clip(y, 0, None).round(3),
                    "x_known": rng.normal(size=days).round(4),
                    "x_obs": rng.normal(size=days).round(4),
                }
            )
        )
    return pd.concat(rows, ignore_index=True)


def panel_spec():
    from src.app.services.forecasting_domain.contracts import DatasetSpec, FeatureDefinition

    return DatasetSpec(
        name="toy_panel",
        entity_keys=["entity_id"],
        time_column="ts",
        target_column="y",
        features=[
            FeatureDefinition(name="x_known", availability="known_in_advance"),
            FeatureDefinition(name="x_obs", availability="observed"),
            FeatureDefinition(name="segment", kind="categorical", availability="static"),
        ],
    )


MINIMAL_CONFIG = {
    "experiment_id": "toy_experiment",
    "task": {"horizon_days": 7},
    "implementation": {"name": "toy", "params": {"k": 1}},
}


@pytest.fixture
def minimal_config() -> dict:
    return copy.deepcopy(MINIMAL_CONFIG)
