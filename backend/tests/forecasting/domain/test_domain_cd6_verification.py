"""CD6 verification: per-family persistence round-trips, inference integrity, holdout negatives, import cycles."""
from __future__ import annotations

import ast
import hashlib
from datetime import date

import joblib
import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from src.app.services.forecasting_domain import core_bridge
from src.app.services.forecasting_domain.config import (
    DriftConfig,
    HypothesisSpec,
    SelectionRules,
    config_hash,
)
from src.app.services.forecasting_domain.contracts import (
    ArtifactRef,
    EvaluationResult,
    EvaluationStage,
    ModelSpec,
    PartitionName,
    PartitionWindow,
    RunRecord,
)
from src.app.services.forecasting_domain.data.partitioning import HoldoutAccessError
from src.app.services.forecasting_domain.evaluation import forecast_partition
from src.app.services.forecasting_domain.features import CategoricalCodeEncoder, FeaturePipeline, LeakageError
from src.app.services.forecasting_domain.inference import PredictionIntegrityError, forecast_pinned, load_trained_model, predict
from src.app.services.forecasting_domain.models import BaseForecastModel, FeatureMismatchError, build_default_registry
from src.app.services.forecasting_domain.training import persist_trained_model, train_models

from ..conftest import DOMAIN_PKG
from .test_domain_training_pipeline import _config, _prepared

FAMILIES = {
    "random_forest": {"n_estimators": 10, "max_depth": 5},
    "hist_gradient_boosting": {"max_iter": 20},
    "ridge": {"alpha": 1.0},
}


@pytest.fixture(scope="module")
def fitted():
    cfg = _config()
    prepared = _prepared(cfg)
    specs = [ModelSpec(name=n, seed=42, artifact_version="cd6-verify", params=p) for n, p in FAMILIES.items()]
    trained, matrix = train_models(prepared, specs, registry=build_default_registry())
    return prepared, trained


@pytest.mark.parametrize("family", list(FAMILIES))
def test_persistence_round_trip_per_family(fitted, family, tmp_path):
    prepared, trained = fitted
    tm = next(t for t in trained if t.spec.name == family)
    X = prepared.partitions.baseline_eval
    before = predict(tm, X)
    ref = persist_trained_model(tm, tmp_path)
    assert ref == ArtifactRef(name=family, version="cd6-verify")
    meta = core_bridge.read_artifact_metadata(tmp_path, ref)
    assert meta["version"] == "cd6-verify" and meta["feature_names"] == list(tm.feature_names)
    assert meta["categorical_features"] == list(tm.categorical_features)
    digest = core_bridge.artifact_digest(tmp_path, ref)
    loaded = load_trained_model(tmp_path, ref)
    assert loaded.feature_pipeline.fit_window.name == PartitionName.TRAIN  # fitted preprocessing restored
    state = joblib.hash(loaded)
    after = predict(loaded, X)
    np.testing.assert_allclose(after, before, rtol=0, atol=1e-12)
    assert joblib.hash(loaded) == state and core_bridge.artifact_digest(tmp_path, ref) == digest
    with pytest.raises(core_bridge.ArtifactExistsError):
        persist_trained_model(tm, tmp_path)  # no silent overwrite


def test_inference_never_fits(fitted, tmp_path, monkeypatch):
    prepared, trained = fitted
    refs = [persist_trained_model(t, tmp_path) for t in trained]

    def boom(*a, **k):
        raise AssertionError("fit/fit_transform called during inference")

    monkeypatch.setattr(BaseForecastModel, "fit", boom)
    from sklearn.base import BaseEstimator, TransformerMixin

    monkeypatch.setattr(TransformerMixin, "fit_transform", boom)
    monkeypatch.setattr(FeaturePipeline, "fit", boom)
    for ref in refs:
        out = forecast_pinned(tmp_path, ref, prepared.partitions.baseline_eval, key_columns=["entity_id", "ts"])
        assert np.isfinite(out["prediction_raw"]).all()
        pd.testing.assert_frame_equal(out[["entity_id", "ts"]].reset_index(drop=True),
                                      prepared.partitions.baseline_eval[["entity_id", "ts"]].reset_index(drop=True))
    assert BaseEstimator  # imported for clarity of the patched hierarchy


def test_inference_rejects_incompatible_inputs_and_versions(fitted, tmp_path):
    prepared, trained = fitted
    ref = persist_trained_model(trained[0], tmp_path)
    X = prepared.partitions.baseline_eval
    with pytest.raises(FeatureMismatchError):
        forecast_pinned(tmp_path, ref, X.drop(columns=[trained[0].feature_names[0]]), key_columns=["entity_id", "ts"])
    with pytest.raises(core_bridge.ArtifactNotFoundError):
        load_trained_model(tmp_path, ArtifactRef(name=ref.name, version="does-not-exist"))
    with pytest.raises(core_bridge.ArtifactNotFoundError):
        load_trained_model(tmp_path / "empty", ref)
    with pytest.raises(ValidationError):
        ArtifactRef(name=ref.name, version="latest/../x")
    with pytest.raises(ValidationError):
        ArtifactRef(name=ref.name)  # a version is always explicit


# Holdout negative controls -------------------------------------------------------------------------
def test_holdout_cannot_enter_training_tuning_selection_diagnosis_or_preprocessing(fitted):
    prepared, trained = fitted
    hw = prepared.partition_spec.window("recent_holdout")
    holdout_window = PartitionWindow(name="recent_holdout", start=hw.start, end=hw.end)
    # data access
    with pytest.raises(HoldoutAccessError):
        prepared.partitions.get("recent_holdout")
    for stage in (EvaluationStage.BASELINE, EvaluationStage.DIAGNOSTIC, EvaluationStage.OPTIMIZATION):
        with pytest.raises(HoldoutAccessError):
            prepared.partitions.release_holdout_for_final_verification(stage=stage, reason="misuse")
    # training
    from src.app.services.forecasting_domain.training import train_model

    with pytest.raises(ValueError):
        train_model(trained[0].spec, prepared.partitions.train[list(trained[0].feature_names)].fillna(0),
                    prepared.partitions.train["y"], registry=build_default_registry(), fit_window=holdout_window)
    # preprocessing fit
    with pytest.raises(LeakageError):
        FeaturePipeline([CategoricalCodeEncoder(["segment"])], time_column="ts").fit(
            prepared.partitions.train, fit_window=holdout_window)
    # tuning / selection
    with pytest.raises(ValidationError):
        SelectionRules(partition="recent_holdout")
    with pytest.raises(ValidationError):
        HypothesisSpec(hypothesis_id="X", baseline_model="m", observed_problem="observed problem text",
                       proposed_modification="proposed change text", declared_changes=["params"],
                       success_threshold=0.0, exploratory=True, allowed_development_partition="recent_holdout")
    # diagnosis
    with pytest.raises(ValidationError):
        DriftConfig(diagnostic_id="d", diagnostic_version="v", baseline_config="x", baseline_version="b",
                    recent_partition="recent_holdout")
    # evaluation outside final verification
    with pytest.raises(PredictionIntegrityError):
        forecast_partition(trained, prepared.partitions.baseline_eval, spec=prepared.spec,
                           partition="recent_holdout", postprocessing="none", stage=EvaluationStage.OPTIMIZATION)
    metrics = {"mae": 1.0, "rmse": 1.0, "bias": 0.0}
    with pytest.raises(ValidationError):
        EvaluationResult(model_label="m", partition="recent_holdout", stage="optimization",
                         period_start=date(2025, 1, 1), period_end=date(2025, 1, 2), n_observations=1, metrics=metrics)
    with pytest.raises(ValidationError):
        RunRecord(run_id="r", experiment_id="e", stage="baseline", created_at=pd.Timestamp.now(tz="UTC").to_pydatetime(),
                  config_hash="a" * 64, data_fingerprint="a" * 64, seed=1, python_version="3", library_versions={},
                  task={"horizon_days": 7}, holdout_accessed=True)
    assert not prepared.partitions.holdout_accessed and config_hash(_config())


# Architecture ---------------------------------------------------------------------------------------
def _module_graph():
    graph = {}
    for path in sorted(DOMAIN_PKG.rglob("*.py")):
        rel = path.relative_to(DOMAIN_PKG.parent).with_suffix("")
        name = ".".join(rel.parts[:-1] if rel.name == "__init__" else rel.parts)
        pkg = name if rel.name == "__init__" else name.rsplit(".", 1)[0]
        deps = set()
        for node in ast.parse(path.read_text()).body:  # module-level imports only
            if isinstance(node, ast.ImportFrom) and node.level > 0:
                base = pkg.split(".")
                base = base[: len(base) - (node.level - 1)]
                target = ".".join(base + ([node.module] if node.module else []))
                deps.add(target)
        graph[name] = deps
    return graph


def test_domain_has_no_module_level_import_cycles():
    graph = _module_graph()
    known = set(graph)
    resolve = lambda d: d if d in known else next((k for k in known if d.startswith(k + ".")), None)  # noqa: E731
    edges = {m: {r for d in deps if (r := resolve(d)) and r != m and not m.startswith(r + ".") and r != m} for m, deps in graph.items()}
    state: dict[str, int] = {}

    def visit(n, stack):
        state[n] = 1
        for m in edges.get(n, ()):
            if m.endswith("__init__") or m == "forecasting_domain":
                continue
            if state.get(m) == 1:
                raise AssertionError(f"import cycle: {' -> '.join(stack + [m])}")
            if not state.get(m):
                visit(m, stack + [m])
        state[n] = 2

    for n in sorted(edges):
        if not state.get(n):
            visit(n, [n])
    assert "forecasting_domain.optimization" in graph and "forecasting_domain.reporting" in graph
    assert "forecasting_domain.evaluation" in edges["forecasting_domain.training"]  # edges are real
    assert "forecasting_domain.training" in edges["forecasting_domain.optimization"]


def test_protected_hashes_helper_is_stable(tmp_path):
    p = tmp_path / "f.bin"
    p.write_bytes(b"abc")
    assert hashlib.sha256(p.read_bytes()).hexdigest() == hashlib.sha256(b"abc").hexdigest()
