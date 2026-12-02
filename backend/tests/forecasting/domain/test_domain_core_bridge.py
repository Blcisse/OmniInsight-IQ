"""CD1 gate 4: core bridge reuses the approved OIIQ utilities with explicit versions."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.ai.model_training import save_load_model
from src.app.services.forecasting_domain import core_bridge
from src.app.services.forecasting_domain.contracts import ArtifactRef


def test_bridge_wraps_only_approved_core_modules():
    assert core_bridge.APPROVED_CORE_MODULES == (
        "src.ai.model_training.save_load_model",
        "src.ai.model_training.evaluate_model",
        "src.ai.model_training.dataset_loader",
    )
    public = {n for n in dir(core_bridge) if not n.startswith("_")}
    for banned in ("train_test_split_df", "build_preprocess_pipeline", "get_forecast_accuracy", "run_forecast"):
        assert banned not in public


def test_regression_metrics_match_manual():
    y = np.array([1.0, 2.0, 3.0, 4.0])
    p = np.array([1.5, 2.0, 2.0, 5.0])
    m = core_bridge.regression_metrics(y, p)
    assert m["mae"] == pytest.approx(np.mean(np.abs(y - p)))
    assert m["rmse"] == pytest.approx(np.sqrt(np.mean((y - p) ** 2)))
    assert "r2" in m


def test_rank_models_lower_error_first():
    ranking = core_bridge.rank_models({"a": {"mae": 3.0}, "b": {"mae": 1.0}, "c": {"mae": 2.0}})
    assert ranking["best"] == "b"
    assert [n for n, _ in ranking["ranking"]] == ["b", "c", "a"]
    with pytest.raises(ValueError):
        core_bridge.rank_models({"a": {"r2": 0.5}}, primary_metric="r2")


def test_load_tabular_uses_core_loader(tmp_path):
    path = tmp_path / "t.csv"
    pd.DataFrame({"x": [1, 2]}).to_csv(path, index=False)
    assert core_bridge.load_tabular(path)["x"].tolist() == [1, 2]
    with pytest.raises(FileNotFoundError):
        core_bridge.load_tabular(tmp_path / "missing.csv")


def test_save_uses_core_layout_and_refuses_reserved_metadata(tmp_path):
    ref = ArtifactRef(name="thing", version="v1")
    core_bridge.save_artifact({"k": 1}, tmp_path, ref, metadata={"extra": True})
    assert (tmp_path / "thing" / "v1" / "model.joblib").is_file()
    # Core loader returns the same object when given the explicit version.
    assert save_load_model.load_model(tmp_path, "thing", version="v1") == {"k": 1}
    assert core_bridge.load_artifact(tmp_path, ref) == {"k": 1}
    with pytest.raises(ValueError):
        core_bridge.save_artifact({}, tmp_path, ArtifactRef(name="thing", version="v2"), metadata={"version": "x"})


def test_explicit_version_never_resolves_to_latest(tmp_path):
    core_bridge.save_artifact("old", tmp_path, ArtifactRef(name="m", version="v1"))
    core_bridge.save_artifact("new", tmp_path, ArtifactRef(name="m", version="v2"))
    assert core_bridge.load_artifact(tmp_path, ArtifactRef(name="m", version="v1")) == "old"
    assert core_bridge.list_artifact_versions(tmp_path, "m") == ["v1", "v2"]
    assert core_bridge.list_artifact_versions(tmp_path, "absent") == []
