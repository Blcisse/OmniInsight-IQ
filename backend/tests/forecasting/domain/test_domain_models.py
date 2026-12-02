"""CD1 gates 3-4: registry, adapter protocol, training/inference entrypoints, explicit versions."""
from __future__ import annotations

import joblib
import numpy as np
import pytest

from src.app.services.forecasting_domain import core_bridge
from src.app.services.forecasting_domain.contracts import ArtifactRef, ModelSpec, PartitionWindow
from src.app.services.forecasting_domain.inference import load_trained_model, predict
from src.app.services.forecasting_domain.models import (
    BaseForecastModel,
    DuplicateModelError,
    FeatureMismatchError,
    ForecastModel,
    ModelNotFittedError,
    ModelRegistry,
    UnknownModelError,
    build_default_registry,
)
from src.app.services.forecasting_domain.training import persist_trained_model, train_model

from ..conftest import MeanModel


def test_registry_register_create_and_lookup(registry, mean_spec):
    assert "mean_model" in registry and len(registry) == 1
    assert registry.names() == ["mean_model"]
    assert registry.describe() == {"mean_model": "test-only mean predictor"}
    model = registry.create(mean_spec)
    assert isinstance(model, MeanModel) and isinstance(model, ForecastModel)
    assert model.spec is mean_spec and model.seed == 7


def test_registry_rejections(registry, mean_spec):
    with pytest.raises(DuplicateModelError):
        registry.register("mean_model", MeanModel)
    with pytest.raises(ValueError):
        registry.register("Bad Name", MeanModel)
    with pytest.raises(TypeError):
        registry.register("not_callable", 3)
    with pytest.raises(UnknownModelError):
        registry.create(ModelSpec(name="unknown_model"))
    registry.register("broken", lambda spec: object())
    with pytest.raises(TypeError):
        registry.create(ModelSpec(name="broken"))


def test_default_registry_is_fresh_with_approved_adapters():
    a, b = build_default_registry(), build_default_registry()
    assert a is not b
    assert a.names() == ["hist_gradient_boosting", "random_forest", "ridge"]


def test_base_adapter_is_abstract():
    with pytest.raises(TypeError):
        BaseForecastModel(ModelSpec(name="x"))


def test_adapter_input_validation(registry, mean_spec, toy_xy):
    X, y = toy_xy
    model = registry.create(mean_spec)
    with pytest.raises(ModelNotFittedError):
        model.predict(X)
    with pytest.raises(TypeError):
        model.fit(X.to_numpy(), y)
    with pytest.raises(ValueError):
        model.fit(X, y.iloc[:-1])
    y_bad = y.copy()
    y_bad.iloc[0] = np.nan
    with pytest.raises(ValueError):
        model.fit(X, y_bad)
    model.fit(X, y)
    with pytest.raises(FeatureMismatchError):
        model.predict(X[["b", "a"]])


def test_seeded_training_is_deterministic(registry, mean_spec, toy_xy):
    X, y = toy_xy
    p1 = train_model(mean_spec, X, y, registry=registry).model.predict(X)
    p2 = train_model(mean_spec, X, y, registry=registry).model.predict(X)
    np.testing.assert_array_equal(p1, p2)
    other = mean_spec.model_copy(update={"seed": 8})
    assert not np.array_equal(p1, train_model(other, X, y, registry=registry).model.predict(X))


def test_training_only_on_train_window(registry, mean_spec, toy_xy):
    from datetime import date

    X, y = toy_xy
    train_w = PartitionWindow(name="train", start=date(2024, 1, 1), end=date(2024, 3, 1))
    trained = train_model(mean_spec, X, y, registry=registry, fit_window=train_w)
    assert trained.fit_window == train_w and trained.n_train_rows == 50
    for name in ("baseline_eval", "recent_diagnostic", "recent_holdout"):
        with pytest.raises(ValueError):
            train_model(mean_spec, X, y, registry=registry, fit_window=PartitionWindow(name=name, start=train_w.start, end=train_w.end))


def test_persist_and_load_explicit_version(tmp_path, registry, mean_spec, toy_xy):
    X, y = toy_xy
    trained = train_model(mean_spec, X, y, registry=registry)
    ref = persist_trained_model(trained, tmp_path, metadata={"note": "unit"})
    assert ref == ArtifactRef(name="mean_v", version="v1")
    meta = core_bridge.read_artifact_metadata(tmp_path, ref)
    assert meta["version"] == "v1" and meta["feature_names"] == ["a", "b"] and meta["note"] == "unit"

    loaded = load_trained_model(tmp_path, ref)
    np.testing.assert_array_equal(predict(loaded, X), trained.model.predict(X))
    # Extra columns are ignored, column order follows training, missing columns rejected.
    np.testing.assert_array_equal(predict(loaded, X.assign(extra=1)[["b", "extra", "a"]]), predict(loaded, X))
    with pytest.raises(FeatureMismatchError):
        predict(loaded, X[["a"]])


def test_versions_are_immutable(tmp_path, registry, mean_spec, toy_xy):
    X, y = toy_xy
    trained = train_model(mean_spec, X, y, registry=registry)
    persist_trained_model(trained, tmp_path)
    with pytest.raises(core_bridge.ArtifactExistsError):
        persist_trained_model(trained, tmp_path)
    assert core_bridge.list_artifact_versions(tmp_path, "mean_v") == ["v1"]
    unversioned = train_model(ModelSpec(name="mean_model"), X, y, registry=registry)
    with pytest.raises(ValueError):
        persist_trained_model(unversioned, tmp_path)


def test_inference_never_refits(tmp_path, registry, mean_spec, toy_xy):
    X, y = toy_xy
    ref = persist_trained_model(train_model(mean_spec, X, y, registry=registry), tmp_path)
    loaded = load_trained_model(tmp_path, ref)
    before = joblib.hash(loaded)
    predict(loaded, X * 100)
    assert joblib.hash(loaded) == before
    artifact_file = tmp_path / "mean_v" / "v1" / "model.joblib"
    stamp = artifact_file.stat().st_mtime_ns
    predict(load_trained_model(tmp_path, ref), X)
    assert artifact_file.stat().st_mtime_ns == stamp


def test_load_requires_existing_explicit_version(tmp_path, registry, mean_spec, toy_xy):
    X, y = toy_xy
    persist_trained_model(train_model(mean_spec, X, y, registry=registry), tmp_path)
    with pytest.raises(core_bridge.ArtifactNotFoundError):
        load_trained_model(tmp_path, ArtifactRef(name="mean_v", version="v2"))
    core_bridge.save_artifact({"not": "a model"}, tmp_path, ArtifactRef(name="other", version="v1"))
    with pytest.raises(TypeError):
        load_trained_model(tmp_path, ArtifactRef(name="other", version="v1"))
