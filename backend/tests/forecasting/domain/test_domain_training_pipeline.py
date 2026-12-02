"""CD3: generic training pipeline, pinned artifacts, immutability and reproducibility (toy panel)."""
from __future__ import annotations

import json

import joblib
import numpy as np
import pandas as pd
import pytest

from src.app.services.forecasting_domain import core_bridge
from src.app.services.forecasting_domain.config import config_hash, parse_experiment_config
from src.app.services.forecasting_domain.contracts import ForecastTask, PartitionName
from src.app.services.forecasting_domain.data.partitioning import HoldoutAccessError, PartitionedData
from src.app.services.forecasting_domain.evaluation import ArtifactProvenanceError, run_baseline_evaluation
from src.app.services.forecasting_domain.features import (
    CalendarFeatures,
    CategoricalCodeEncoder,
    FeaturePipeline,
    LagFeatures,
    RollingFeatures,
)
from src.app.services.forecasting_domain.inference import forecast_pinned, load_trained_model, predict
from src.app.services.forecasting_domain.models import build_default_registry
from src.app.services.forecasting_domain.preparation import prepare_dataset
from src.app.services.forecasting_domain.records import (
    ImmutableRecordError,
    RunConfigurationError,
    compare_records,
    write_immutable_record,
)
from src.app.services.forecasting_domain.training import run_training, training_matrix

from ..conftest import make_panel, panel_spec

MODELS = [
    {"name": "random_forest", "seed": 42, "artifact_version": "t1", "params": {"n_estimators": 15, "max_depth": 5}},
    {"name": "hist_gradient_boosting", "seed": 42, "artifact_version": "t1", "params": {"max_iter": 25}},
    {"name": "ridge", "seed": 42, "artifact_version": "t1", "params": {"alpha": 1.0}},
]
CONFIG = {
    "experiment_id": "toy_baseline",
    "task": {"horizon_days": 7},
    "partitions": {"gap_days": 7, "baseline_eval_days": 28, "recent_diagnostic_days": 21,
                   "recent_holdout_days": 21, "min_train_days": 100},
    "features": {"target_lags_days": [7, 14], "rolling_windows_days": [7], "rolling_statistics": ["mean"],
                 "calendar_features": ["day_of_week"]},
    "models": MODELS,
    "implementation": {"name": "toy", "params": {}},
}


def _config(**patch):
    return parse_experiment_config({**CONFIG, **patch})


def _prepared(config):
    task: ForecastTask = config.task
    pipe = FeaturePipeline(
        [
            CalendarFeatures("ts", ["day_of_week"]),
            LagFeatures("y", entity_keys=["entity_id"], time_column="ts", lags_days=[7, 14], task=task),
            RollingFeatures("y", entity_keys=["entity_id"], time_column="ts", windows_days=[7],
                            statistics=["mean"], task=task),
            CategoricalCodeEncoder(["entity_id", "segment"]),
        ],
        time_column="ts",
    )
    return prepare_dataset(make_panel(n_entities=4), spec=panel_spec(), task=task, layout=config.partitions,
                           pipeline=pipe)


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    cfg = _config()
    prepared = _prepared(cfg)
    mdir = tmp_path_factory.mktemp("models")
    tr = run_training(prepared, cfg, registry=build_default_registry(), models_dir=mdir, config_hash=config_hash(cfg))
    ev = run_baseline_evaluation(prepared, cfg, models_dir=mdir, config_hash=config_hash(cfg))
    return cfg, prepared, mdir, tr, ev


def test_all_models_share_identical_training_inputs(run):
    cfg, prepared, _, tr, _ = run
    assert [t.spec.instance_label for t in tr.trained] == ["random_forest", "hist_gradient_boosting", "ridge"]
    assert {t.n_train_rows for t in tr.trained} == {len(tr.matrix.X)}
    assert {t.feature_names for t in tr.trained} == {tuple(prepared.model_feature_names)}
    assert {t.categorical_features for t in tr.trained} == {("entity_id_code", "segment_code")}
    assert {t.fit_window for t in tr.trained} == {prepared.partition_spec.window("train")}
    assert all(t.feature_pipeline is prepared.pipeline for t in tr.trained)


def test_training_rows_come_from_train_only_with_warmup_excluded(run):
    _, prepared, _, tr, _ = run
    train_w = prepared.partition_spec.window("train")
    times = tr.matrix.keys["ts"]
    assert times.min() >= pd.Timestamp(train_w.start) and times.max() <= pd.Timestamp(train_w.end)
    assert tr.matrix.excluded_rows == 4 * 14  # max(lag 14, offset 7 + window 7 - 1) days per entity
    assert tr.matrix.X.notna().all().all()
    full = training_matrix(prepared, exclude_incomplete=False)
    assert len(full.X) == tr.matrix.partition_rows and full.excluded_rows == 0


def test_feature_pipeline_and_horizon_guards_still_enforced(run):
    _, prepared, _, _, _ = run
    assert prepared.pipeline.fit_window.name == PartitionName.TRAIN
    lag = prepared.pipeline.transformers[1]
    assert min(lag.lags_days) >= prepared.task.min_lag_days == 7


def test_holdout_never_touched(run, monkeypatch):
    cfg, prepared, mdir, tr, ev = run
    assert not prepared.partitions.holdout_accessed
    assert tr.record["holdout_accessed"] is False and ev.record["integrity_checks"]["holdout_accessed"] is False
    assert ev.record["run_record"]["holdout_accessed"] is False
    assert {e["partition"] for e in ev.record["run_record"]["evaluations"]} == {"train", "baseline_eval"}

    def _boom(*a, **k):
        raise AssertionError("holdout requested during CD3")

    monkeypatch.setattr(PartitionedData, "release_holdout_for_final_verification", _boom)
    run_baseline_evaluation(prepared, cfg, models_dir=mdir, config_hash=config_hash(cfg))
    with pytest.raises(HoldoutAccessError):
        prepared.partitions.get("recent_holdout")


def test_evaluation_uses_baseline_eval_and_real_predictions(run):
    _, prepared, _, _, ev = run
    be = prepared.partitions.baseline_eval
    assert len(ev.forecast.frame) == len(be)
    pd.testing.assert_frame_equal(ev.forecast.frame[["entity_id", "ts", "y"]], be[["entity_id", "ts", "y"]])
    for res in ev.results:
        recomputed = np.mean(np.abs(ev.forecast.predictions(res.model_label) - be["y"].to_numpy()))
        assert res.metrics.mae == pytest.approx(recomputed)
    assert ev.comparison.selected_model == ev.comparison.rows[0].model_label
    assert len({r.mae for r in ev.comparison.rows}) == 3  # distinct, genuinely computed values


def test_artifacts_hold_fitted_preprocessing_and_load_without_refit(run):
    cfg, prepared, mdir, tr, _ = run
    for spec in cfg.models:
        ref = spec.artifact_ref()
        digest = core_bridge.artifact_digest(mdir, ref)
        loaded = load_trained_model(mdir, ref)
        assert loaded.feature_pipeline.fit_window == prepared.pipeline.fit_window
        assert loaded.feature_pipeline.transformers[-1].vocabulary_ == prepared.pipeline.transformers[-1].vocabulary_
        state = joblib.hash(loaded)
        X = prepared.partitions.baseline_eval
        p1, p2 = predict(loaded, X), predict(loaded, X)
        np.testing.assert_array_equal(p1, p2)
        assert joblib.hash(loaded) == state  # predicting never mutates the model
        assert core_bridge.artifact_digest(mdir, ref) == digest
        pinned = forecast_pinned(mdir, ref, X, key_columns=["entity_id", "ts"], postprocessing="clip_non_negative")
        np.testing.assert_array_equal(pinned["prediction_raw"].to_numpy(), p1)
        assert (pinned["prediction"] >= 0).all()
        if spec.name == "ridge":
            assert "pre" in loaded.model.estimator_.named_steps  # preprocessing persisted with the estimator


def test_baseline_artifacts_cannot_be_overwritten(run):
    cfg, prepared, mdir, _, _ = run
    with pytest.raises(core_bridge.ArtifactExistsError):
        run_training(prepared, cfg, registry=build_default_registry(), models_dir=mdir, config_hash=config_hash(cfg))


def test_artifacts_from_another_run_are_refused(run, tmp_path):
    cfg, prepared, mdir, _, _ = run
    other = _config(description="materially different run")  # different config hash, same versions
    with pytest.raises(ArtifactProvenanceError):
        run_baseline_evaluation(prepared, other, models_dir=mdir, config_hash=config_hash(other))


def test_run_configuration_rules(tmp_path):
    mixed = _config(models=[MODELS[0], {**MODELS[1], "artifact_version": "t2"}])
    with pytest.raises(RunConfigurationError):
        run_training(_prepared(mixed), mixed, registry=build_default_registry(), models_dir=tmp_path,
                     config_hash=config_hash(mixed))
    none = _config(models=[])
    with pytest.raises(RunConfigurationError):
        run_training(_prepared(none), none, registry=build_default_registry(), models_dir=tmp_path,
                     config_hash=config_hash(none))
    bad = _config(models=[{**MODELS[2], "params": {"alpha": -5}}])
    with pytest.raises(ValueError):
        run_training(_prepared(bad), bad, registry=build_default_registry(), models_dir=tmp_path,
                     config_hash=config_hash(bad))
    assert not any(tmp_path.iterdir())  # invalid configs fail before anything is written


def test_records_contain_required_metadata(run):
    cfg, _, _, tr, ev = run
    ident = ev.record["identity"]
    for key in ("run_id", "config_hash", "data_fingerprint", "partition_fingerprint", "feature_fingerprint",
                "partition_spec", "models", "seeds", "model_features", "horizon_days"):
        assert key in ident
    assert ident == tr.record["identity"]
    rr = ev.record["run_record"]
    assert rr["config_hash"] == config_hash(cfg) and rr["library_versions"]["scikit-learn"] == "1.7.1"
    assert [a["version"] for a in ev.record["artifacts"]] == ["t1", "t1", "t1"]
    assert all(len(a["sha256"]) == 64 for a in ev.record["artifacts"])
    assert ev.record["metrics"]["selected_model"] == ev.comparison.selected_model
    assert "started_at" in ev.record["execution"] and "started_at" not in json.dumps(ident)


def test_repeated_experiment_is_reproducible(run, tmp_path):
    cfg, _, _, tr, ev = run
    prepared2 = _prepared(cfg)
    assert prepared2.data_fingerprint == run[1].data_fingerprint
    assert prepared2.partition_fingerprint == run[1].partition_fingerprint
    assert prepared2.feature_fingerprint == run[1].feature_fingerprint
    tr2 = run_training(prepared2, cfg, registry=build_default_registry(), models_dir=tmp_path,
                       config_hash=config_hash(cfg))
    ev2 = run_baseline_evaluation(prepared2, cfg, models_dir=tmp_path, config_hash=config_hash(cfg))
    assert compare_records(tr.record, tr2.record, 1e-9) == []
    assert compare_records(ev.record, ev2.record, 1e-9) == []
    for label in ev.forecast.model_labels:
        np.testing.assert_allclose(ev.forecast.raw(label), ev2.forecast.raw(label), rtol=0, atol=1e-9)


def test_immutable_record_writer(tmp_path):
    path = tmp_path / "r.json"
    rec = {"identity": {"a": 1}, "metrics": {"m": {"mae": 1.0}}, "execution": {"t": "x"}}
    assert write_immutable_record(path, rec, tol=1e-9) == "written"
    later = {**rec, "execution": {"t": "y"}, "metrics": {"m": {"mae": 1.0 + 1e-12}}}
    assert write_immutable_record(path, later, tol=1e-9) == "verified"  # timestamps may differ
    assert json.loads(path.read_text())["execution"]["t"] == "x"  # never rewritten
    with pytest.raises(ImmutableRecordError):
        write_immutable_record(path, {**rec, "metrics": {"m": {"mae": 2.0}}}, tol=1e-9)
    with pytest.raises(ImmutableRecordError):
        write_immutable_record(path, {**rec, "identity": {"a": 2}}, tol=1e-9)
