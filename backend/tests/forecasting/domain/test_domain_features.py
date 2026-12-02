"""CD2: leakage-safe temporal features, train-only fitting and feature availability."""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from src.app.services.forecasting_domain.config import PartitionLayout
from src.app.services.forecasting_domain.contracts import ForecastTask, PartitionWindow
from src.app.services.forecasting_domain.data.validation import validate_dataset
from src.app.services.forecasting_domain.features import (
    UNKNOWN_CODE,
    CalendarFeatures,
    CategoricalCodeEncoder,
    FeaturePipeline,
    LagFeatures,
    LeakageError,
    NotFittedError,
    RollingFeatures,
    assert_features_available,
    model_feature_definitions,
)
from src.app.services.forecasting_domain.preparation import prepare_dataset

from ..conftest import make_panel, panel_spec

TASK = ForecastTask()  # horizon 7, min lag 7
KEYS = ["entity_id"]
LAGS = [7, 14, 28]
WINDOWS = [7, 28]
STATS = ["mean", "std", "min", "max"]


def _frame(**kw):
    return validate_dataset(make_panel(**kw), panel_spec()).frame


def _lags(frame, source="y"):
    return LagFeatures(source, entity_keys=KEYS, time_column="ts", lags_days=LAGS, task=TASK).fit(frame).transform(frame)


def _rolls(frame, source="y"):
    t = RollingFeatures(source, entity_keys=KEYS, time_column="ts", windows_days=WINDOWS, statistics=STATS, task=TASK)
    return t.fit(frame).transform(frame)


def _lookup(frame, source="y"):
    return {(e, t): v for e, t, v in zip(frame["entity_id"], frame["ts"], frame[source])}


# Reference recomputation ----------------------------------------------------------
def test_lags_match_independent_history_lookup():
    frame = _frame()
    out = _lags(frame)
    table = _lookup(frame)
    rng = np.random.default_rng(3)
    for i in rng.choice(len(out), 300, replace=False):
        e, t = out.at[i, "entity_id"], out.at[i, "ts"]
        for k in LAGS:
            expected = table.get((e, t - pd.Timedelta(days=k)), np.nan)
            got = out.at[i, f"y_lag_{k}d"]
            assert (np.isnan(expected) and np.isnan(got)) or got == expected


def test_rolling_matches_independent_historical_window():
    frame = _frame()
    out = _rolls(frame)
    table = _lookup(frame)
    rng = np.random.default_rng(4)
    for i in rng.choice(len(out), 200, replace=False):
        e, t = out.at[i, "entity_id"], out.at[i, "ts"]
        for w in WINDOWS:
            days = [t - pd.Timedelta(days=TASK.min_lag_days + j) for j in range(w)]  # t-7 back to t-7-w+1
            vals = np.array([table.get((e, d), np.nan) for d in days])
            col = lambda s: out.at[i, f"y_roll_{s}_{w}d_off7d"]
            if np.isnan(vals).any():
                assert np.isnan(col("mean"))
                continue
            assert col("mean") == pytest.approx(vals.mean())
            assert col("std") == pytest.approx(vals.std(ddof=1))
            assert col("min") == pytest.approx(vals.min()) and col("max") == pytest.approx(vals.max())


# Leakage -----------------------------------------------------------------------------
def test_future_targets_never_reach_features():
    """Perturb every target after a cutoff: features up to cutoff + min_lag must not change."""
    frame = _frame()
    cutoff = pd.Timestamp("2024-07-01")
    perturbed = frame.copy()
    future = perturbed["ts"] > cutoff
    perturbed.loc[future, "y"] = np.random.default_rng(9).normal(1000, 50, int(future.sum()))
    a = _rolls(_lags(frame))
    b = _rolls(_lags(perturbed))
    feature_cols = [c for c in a.columns if c.startswith("y_")]
    safe = a["ts"] <= cutoff + pd.Timedelta(days=TASK.min_lag_days)
    pd.testing.assert_frame_equal(a.loc[safe, feature_cols], b.loc[safe, feature_cols])
    # and the perturbation is visible right after that boundary (the test has power)
    first_affected = a["ts"] == cutoff + pd.Timedelta(days=TASK.min_lag_days + 1)
    assert not a.loc[first_affected, "y_lag_7d"].equals(b.loc[first_affected, "y_lag_7d"])


def test_features_never_cross_entities():
    frame = _frame()
    perturbed = frame.copy()
    perturbed.loc[perturbed["entity_id"] == "E0", "y"] += 500.0
    a, b = _rolls(_lags(frame)), _rolls(_lags(perturbed))
    other = a["entity_id"] != "E0"
    cols = [c for c in a.columns if c.startswith("y_")]
    pd.testing.assert_frame_equal(a.loc[other, cols], b.loc[other, cols])
    assert not a.loc[~other, "y_lag_7d"].equals(b.loc[~other, "y_lag_7d"])


def test_missing_dates_are_not_silently_shifted():
    frame = _frame()
    dropped = pd.Timestamp("2024-03-10")
    holes = frame[~((frame["entity_id"] == "E1") & (frame["ts"] == dropped))].reset_index(drop=True)
    out = _lags(holes)
    row = out[(out["entity_id"] == "E1") & (out["ts"] == dropped + pd.Timedelta(days=7))]
    assert row["y_lag_7d"].isna().all()  # the true t-7 value is missing → NaN, not the t-8 value
    neighbour = out[(out["entity_id"] == "E1") & (out["ts"] == dropped + pd.Timedelta(days=8))]
    assert neighbour["y_lag_7d"].iloc[0] == _lookup(holes)[("E1", dropped + pd.Timedelta(days=1))]


def test_short_lags_rejected_and_horizon_configurable():
    with pytest.raises(LeakageError):
        LagFeatures("y", entity_keys=KEYS, time_column="ts", lags_days=[1, 7], task=TASK)
    long_task = ForecastTask(horizon_days=14)
    with pytest.raises(LeakageError):
        LagFeatures("y", entity_keys=KEYS, time_column="ts", lags_days=[7], task=long_task)
    t = RollingFeatures("y", entity_keys=KEYS, time_column="ts", windows_days=[7], statistics=["mean"], task=long_task)
    assert t.offset_days == 14 and t.required_history_days == 20
    frame = _frame()
    out = t.fit(frame).transform(frame)
    table = _lookup(frame)
    row = out.iloc[100]
    expected = np.mean([table[(row["entity_id"], row["ts"] - pd.Timedelta(days=14 + j))] for j in range(7)])
    assert row["y_roll_mean_7d_off14d"] == pytest.approx(expected)


def test_feature_generation_is_reproducible():
    a = _rolls(_lags(_frame()))
    b = _rolls(_lags(_frame()))
    pd.testing.assert_frame_equal(a, b)


def test_calendar_features():
    frame = _frame()
    out = CalendarFeatures("ts", ["day_of_week", "is_weekend", "month", "day_of_year_sin"]).transform(frame)
    first = out.iloc[0]  # 2024-01-01 is a Monday
    assert first["cal_day_of_week"] == 0 and first["cal_is_weekend"] == 0 and first["cal_month"] == 1
    assert first["cal_day_of_year_sin"] == pytest.approx(0.0)
    with pytest.raises(ValueError):
        CalendarFeatures("ts", ["moon_phase"])


# Train-only fitting --------------------------------------------------------------------
def test_categorical_encoder_learns_from_train_only():
    frame = _frame(n_entities=4)
    late = frame["ts"] >= pd.Timestamp("2024-09-01")
    frame.loc[late & (frame["entity_id"] == "E3"), "segment"] = "seg_new"
    train = PartitionWindow(name="train", start=date(2024, 1, 1), end=date(2024, 8, 1))
    pipe = FeaturePipeline([CategoricalCodeEncoder(["segment"])], time_column="ts").fit(frame, fit_window=train)
    enc = pipe.transformers[0]
    assert enc.vocabulary_ == {"segment": {"seg_a": 0, "seg_b": 1}}
    out = pipe.transform(frame)
    assert (out.loc[out["segment"] == "seg_new", "segment_code"] == UNKNOWN_CODE).all()
    # changing evaluation-period values does not change the fitted state
    altered = frame.copy()
    altered.loc[altered["ts"] > pd.Timestamp("2024-08-01"), "segment"] = "seg_zzz"
    pipe2 = FeaturePipeline([CategoricalCodeEncoder(["segment"])], time_column="ts").fit(altered, fit_window=train)
    assert pipe2.transformers[0].vocabulary_ == enc.vocabulary_
    assert pipe.fit_window == train and pipe.fit_rows == int((frame["ts"] <= pd.Timestamp("2024-08-01")).sum())


def test_pipeline_refuses_fitting_outside_train():
    frame = _frame()
    pipe = FeaturePipeline([CategoricalCodeEncoder(["segment"])], time_column="ts")
    with pytest.raises(NotFittedError):
        pipe.transform(frame)
    for name in ("baseline_eval", "recent_diagnostic", "recent_holdout"):
        window = PartitionWindow(name=name, start=date(2024, 6, 1), end=date(2024, 8, 1))
        with pytest.raises(LeakageError):
            pipe.fit(frame, fit_window=window)
    with pytest.raises(NotFittedError):
        CategoricalCodeEncoder(["segment"]).transform(frame)


def test_duplicate_feature_names_rejected():
    lag = lambda: LagFeatures("y", entity_keys=KEYS, time_column="ts", lags_days=[7], task=TASK)
    with pytest.raises(ValueError):
        FeaturePipeline([lag(), lag()], time_column="ts")


# Availability guard ----------------------------------------------------------------------
def _pipeline():
    return FeaturePipeline(
        [
            CalendarFeatures("ts", ["day_of_week"]),
            LagFeatures("y", entity_keys=KEYS, time_column="ts", lags_days=[7], task=TASK),
            LagFeatures("x_obs", entity_keys=KEYS, time_column="ts", lags_days=[7], task=TASK),
            CategoricalCodeEncoder(["segment"]),
        ],
        time_column="ts",
    )


def test_model_features_exclude_unavailable_values():
    spec = panel_spec()
    pipe = _pipeline()
    names = [f.name for f in model_feature_definitions(spec, pipe)]
    assert names == ["x_known", "cal_day_of_week", "y_lag_7d", "x_obs_lag_7d", "segment_code"]
    for bad in ("y", "x_obs", "ts", "entity_id", "not_declared"):
        with pytest.raises(LeakageError):
            assert_features_available(spec, ["x_known", bad], pipe)


def test_prepare_dataset_end_to_end_generic():
    layout = PartitionLayout(gap_days=7, baseline_eval_days=28, recent_diagnostic_days=21, recent_holdout_days=21,
                             min_train_days=100)
    prepared = prepare_dataset(make_panel(), spec=panel_spec(), task=TASK, layout=layout, pipeline=_pipeline())
    s = prepared.summary()
    assert s["rows"] == 1200 and s["feature_warmup_days"] == 7
    assert prepared.pipeline.fit_window == prepared.partition_spec.window("train")
    assert set(prepared.model_feature_names) <= set(prepared.partitions.train.columns)
    assert len(prepared.data_fingerprint) == 64
