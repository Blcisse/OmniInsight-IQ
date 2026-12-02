"""CD1 gate 1: Pydantic contract validity and rejection of invalid inputs."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from src.app.services.forecasting_domain.contracts import (
    ArtifactRef,
    DatasetSpec,
    EvaluationResult,
    EvaluationStage,
    FeatureAvailability,
    FeatureDefinition,
    FeatureKind,
    ForecastTask,
    MetricSet,
    ModelSpec,
    PartitionName,
    PartitionSpec,
    PartitionWindow,
    RunRecord,
)

SHA = "a" * 64


def _spec(**overrides):
    base = dict(
        name="demo_panel",
        entity_keys=["entity_id"],
        time_column="ts",
        target_column="y",
        features=[FeatureDefinition(name="x1", availability=FeatureAvailability.KNOWN_IN_ADVANCE)],
    )
    base.update(overrides)
    return DatasetSpec(**base)


def _windows(gap=7):
    d = date
    return [
        PartitionWindow(name="train", start=d(2024, 1, 1), end=d(2024, 6, 30)),
        PartitionWindow(name="baseline_eval", start=d(2024, 7, 1 + gap), end=d(2024, 8, 31)),
        PartitionWindow(name="recent_diagnostic", start=d(2024, 9, 1 + gap), end=d(2024, 10, 31)),
        PartitionWindow(name="recent_holdout", start=d(2024, 11, 1 + gap), end=d(2024, 12, 31)),
    ]


def _metrics():
    return MetricSet(mae=1.0, rmse=1.5, bias=0.2)


# DatasetSpec ---------------------------------------------------------------
def test_dataset_spec_valid_and_properties():
    spec = _spec(entity_keys=["a", "b"])
    assert spec.entity_keys == ("a", "b")
    assert spec.required_columns == ("a", "b", "ts", "y", "x1")
    assert spec.feature("x1").model_safe
    with pytest.raises(KeyError):
        spec.feature("nope")


@pytest.mark.parametrize(
    "overrides",
    [
        {"entity_keys": []},
        {"target_column": "ts"},
        {"features": [FeatureDefinition(name="y", availability="static")]},
        {"name": "Bad Name"},
        {"frequency": "H"},
        {"unexpected": 1},
    ],
)
def test_dataset_spec_rejects_invalid(overrides):
    with pytest.raises(ValidationError):
        _spec(**overrides)


def test_feature_definition_safety_flags():
    assert not FeatureDefinition(name="z", availability="observed").model_safe
    assert FeatureDefinition(name="z", availability="lagged", kind=FeatureKind.CATEGORICAL).model_safe
    with pytest.raises(ValidationError):
        FeatureDefinition(name="z", availability="sometimes")


def test_contracts_are_immutable():
    spec = _spec()
    with pytest.raises(ValidationError):
        spec.name = "other"


# ForecastTask ----------------------------------------------------------------
def test_forecast_task_defaults_to_seven_day_horizon_and_lag():
    task = ForecastTask()
    assert task.horizon_days == 7 and task.min_lag_days == 7 and task.required_gap_days == 7


def test_forecast_task_lag_floor_follows_larger_horizon():
    task = ForecastTask(horizon_days=14)
    assert task.min_lag_days == 14 and task.required_gap_days == 14
    assert ForecastTask(horizon_days=3).min_lag_days == 7  # approved 7-day floor


@pytest.mark.parametrize("kwargs", [{"horizon_days": 0}, {"horizon_days": 7, "min_lag_days": 6}, {"horizon_days": 14, "min_lag_days": 7}])
def test_forecast_task_rejects_invalid(kwargs):
    with pytest.raises(ValidationError):
        ForecastTask(**kwargs)


# PartitionSpec -----------------------------------------------------------------
def test_partition_spec_valid():
    spec = PartitionSpec(windows=_windows(), gap_days=7)
    assert spec.window("train").days == 182
    assert spec.gap_between("train", "baseline_eval") == 7
    assert spec.start == date(2024, 1, 1) and spec.end == date(2024, 12, 31)


def test_partition_spec_rejects_small_gap_overlap_and_order():
    with pytest.raises(ValidationError):
        PartitionSpec(windows=_windows(gap=6), gap_days=7)
    w = _windows()
    overlapping = [w[0], PartitionWindow(name="baseline_eval", start=date(2024, 6, 30), end=date(2024, 8, 31)), w[2], w[3]]
    with pytest.raises(ValidationError):
        PartitionSpec(windows=overlapping, gap_days=7)
    with pytest.raises(ValidationError):
        PartitionSpec(windows=[w[1], w[0], w[2], w[3]], gap_days=7)
    with pytest.raises(ValidationError):
        PartitionSpec(windows=w[:3], gap_days=7)
    with pytest.raises(ValidationError):
        PartitionSpec(windows=w, gap_days=3)  # below the 7-day floor
    with pytest.raises(ValidationError):
        PartitionWindow(name="train", start=date(2024, 2, 1), end=date(2024, 1, 1))


def test_partition_spec_task_compatibility():
    spec = PartitionSpec(windows=_windows(), gap_days=7)
    spec.assert_compatible(ForecastTask(horizon_days=7))
    with pytest.raises(ValueError):
        spec.assert_compatible(ForecastTask(horizon_days=10))


# Models & artifacts ------------------------------------------------------------
def test_model_spec_and_artifact_ref():
    spec = ModelSpec(name="some_model", params={"depth": 3}, seed=1, artifact_version="2026.12.01-a")
    assert spec.instance_label == "some_model"
    assert spec.artifact_ref() == ArtifactRef(name="some_model", version="2026.12.01-a")
    with pytest.raises(ValueError):
        ModelSpec(name="some_model").artifact_ref()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "Bad-Name"},
        {"name": "ok", "params": {"bad": object()}},
        {"name": "ok", "params": {"nan": float("nan")}},
        {"name": "ok", "artifact_version": "../escape"},
        {"name": "ok", "seed": -1},
    ],
)
def test_model_spec_rejects_invalid(kwargs):
    with pytest.raises(ValidationError):
        ModelSpec(**kwargs)


def test_artifact_ref_requires_version():
    with pytest.raises(ValidationError):
        ArtifactRef(name="m")
    with pytest.raises(ValidationError):
        ArtifactRef(name="m", version="")


# Metrics, evaluation, run record -------------------------------------------------
def test_metric_set_validation():
    _metrics()
    with pytest.raises(ValidationError):
        MetricSet(mae=2.0, rmse=1.0, bias=0.0)  # rmse < mae is impossible
    with pytest.raises(ValidationError):
        MetricSet(mae=-1.0, rmse=1.0, bias=0.0)
    with pytest.raises(ValidationError):
        MetricSet(mae=1.0, rmse=1.0, bias=float("inf"))


def _evaluation(partition, stage):
    return EvaluationResult(
        model_label="m",
        partition=partition,
        stage=stage,
        period_start=date(2024, 1, 1),
        period_end=date(2024, 1, 31),
        n_observations=10,
        metrics=_metrics(),
    )


def test_evaluation_result_blocks_holdout_outside_final_verification():
    _evaluation(PartitionName.BASELINE_EVAL, EvaluationStage.BASELINE)
    _evaluation(PartitionName.RECENT_HOLDOUT, EvaluationStage.FINAL_VERIFICATION)
    for stage in (EvaluationStage.BASELINE, EvaluationStage.DIAGNOSTIC, EvaluationStage.OPTIMIZATION):
        with pytest.raises(ValidationError):
            _evaluation(PartitionName.RECENT_HOLDOUT, stage)


def _record(**overrides):
    base = dict(
        run_id="run-1",
        experiment_id="exp",
        stage=EvaluationStage.BASELINE,
        created_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
        config_hash=SHA,
        data_fingerprint=SHA,
        seed=42,
        python_version="3.13",
        library_versions={"numpy": "2.0.0"},
        task=ForecastTask(),
        partition_spec=PartitionSpec(windows=_windows(), gap_days=7),
    )
    base.update(overrides)
    return RunRecord(**base)


def test_run_record_valid_and_audits_holdout():
    assert _record().holdout_accessed is False
    holdout_eval = _evaluation(PartitionName.RECENT_HOLDOUT, EvaluationStage.FINAL_VERIFICATION)
    with pytest.raises(ValidationError):
        _record(stage=EvaluationStage.FINAL_VERIFICATION, evaluations=[holdout_eval])
    _record(stage=EvaluationStage.FINAL_VERIFICATION, evaluations=[holdout_eval], holdout_accessed=True)
    with pytest.raises(ValidationError):
        _record(holdout_accessed=True)  # baseline stage may not touch the holdout


@pytest.mark.parametrize(
    "overrides",
    [
        {"config_hash": "xyz"},
        {"created_at": datetime(2026, 12, 2)},
        {"artifacts": [ArtifactRef(name="m", version="v1"), ArtifactRef(name="m", version="v1")]},
        {"run_id": "bad id"},
    ],
)
def test_run_record_rejects_invalid(overrides):
    with pytest.raises(ValidationError):
        _record(**overrides)
