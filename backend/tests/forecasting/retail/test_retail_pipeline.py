"""CD2: retail scenario, partitions, holdout isolation and leakage-safe retail features."""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from src.app.services.forecasting_domain.config import ConfigError, parse_experiment_config
from src.app.services.forecasting_domain.contracts import EvaluationStage, PartitionName
from src.app.services.forecasting_domain.data.partitioning import HoldoutAccessError
from src.app.services.forecasting_retail.dataset import to_validated_retail
from src.app.services.forecasting_retail.run import main as run_main
from src.app.services.forecasting_retail.scenarios import RetailScenario, ShiftAlignmentError

EXPECTED_WINDOWS = {
    "train": ("2023-01-01", "2025-05-28", 879, 175_800),
    "baseline_eval": ("2025-06-05", "2025-08-27", 84, 16_800),
    "recent_diagnostic": ("2025-09-04", "2025-10-29", 56, 11_200),
    "recent_holdout": ("2025-11-06", "2025-12-31", 56, 11_200),
}


def test_partition_boundaries_and_gaps(prepared):
    summary = {s["partition"]: s for s in prepared.partitions.summary()}
    for name, (start, end, days, rows) in EXPECTED_WINDOWS.items():
        s = summary[name]
        assert (s["start"], s["end"], s["days"], s["rows"]) == (start, end, days, rows)
    spec = prepared.partition_spec
    assert spec.gap_between("train", "baseline_eval") == 7
    assert spec.gap_between("baseline_eval", "recent_diagnostic") == 7
    assert spec.gap_between("recent_diagnostic", "recent_holdout") == 7
    assert prepared.partitions.gap_rows == 3 * 7 * 200
    assert sum(s["rows"] for s in summary.values()) + prepared.partitions.gap_rows == 219_200


def test_shift_aligns_with_recent_partitions(prepared, scenario):
    start = scenario.params.generator.shift.start_date
    assert prepared.partition_spec.window("baseline_eval").end < start
    assert start == prepared.partition_spec.window("recent_diagnostic").start


def test_misaligned_shift_is_rejected(scenario, validated):
    params = scenario.config.implementation.params
    bad = dict(params, generator=dict(params["generator"], shift=dict(params["generator"]["shift"], start_date="2025-07-01")))
    cfg = parse_experiment_config(dict(scenario.config.model_dump(mode="json"), implementation={"name": "retail", "params": bad}))
    with pytest.raises(ShiftAlignmentError):
        RetailScenario.from_config(cfg).prepare(validated, synthetic=True)


def test_holdout_isolated_in_retail_preparation(prepared):
    parts = prepared.partitions
    with pytest.raises(HoldoutAccessError):
        parts.get(PartitionName.RECENT_HOLDOUT)
    assert not parts.holdout_accessed
    for frame in parts.development_partitions().values():
        assert frame["date"].max() < pd.Timestamp("2025-11-06")
    assert "PreparedDataset" in type(prepared).__name__ and not hasattr(prepared, "frame")


def test_feature_pipeline_fitted_on_train_only(prepared):
    pipe = prepared.pipeline
    assert pipe.fit_window == prepared.partition_spec.window("train")
    assert pipe.fit_rows == 175_800
    encoder = pipe.transformers[-1]
    assert sorted(encoder.vocabulary_["store_id"]) == [f"S{i:02d}" for i in range(1, 11)]


def test_model_features_are_leakage_safe(prepared):
    names = prepared.model_feature_names
    assert "units_sold" not in names and "date" not in names
    assert {"units_sold_lag_7d", "units_sold_roll_mean_28d_off7d", "price", "promo", "discount_depth",
            "is_holiday", "store_id_code", "product_id_code"} <= set(names)
    assert all(f.model_safe for f in prepared.model_features)
    assert prepared.pipeline.required_history_days == 97


def test_retail_target_features_use_only_history_older_than_horizon(scenario, synthetic):
    """Perturb targets after a cutoff and recompute: features up to cutoff+7 days are unchanged."""
    small = synthetic.frame[synthetic.frame["store_id"].isin(["S01", "S02"]) &
                            synthetic.frame["product_id"].isin(["P001", "P002", "P003"])]
    cutoff = pd.Timestamp("2024-06-30")
    perturbed = small.copy()
    perturbed.loc[perturbed["date"] > cutoff, "units_sold"] = 10_000

    def featurise(frame):
        v = to_validated_retail(frame)
        pipe = scenario.feature_pipeline(v.spec)
        from src.app.services.forecasting_domain.contracts import PartitionWindow

        pipe.fit(v.frame, fit_window=PartitionWindow(name="train", start=date(2023, 1, 1), end=date(2024, 6, 1)))
        return pipe.transform(v.frame)

    a, b = featurise(small), featurise(perturbed)
    target_cols = [c for c in a.columns if c.startswith("units_sold_")]
    safe = a["date"] <= cutoff + pd.Timedelta(days=7)
    pd.testing.assert_frame_equal(a.loc[safe, target_cols], b.loc[safe, target_cols])
    assert not a.loc[~safe, "units_sold_lag_7d"].equals(b.loc[~safe, "units_sold_lag_7d"])


def test_retail_lag_reference_values(prepared, validated):
    train = prepared.partitions.train
    lookup = validated.frame.set_index(["store_id", "product_id", "date"])["units_sold"]
    rng = np.random.default_rng(11)
    for i in rng.choice(len(train), 200, replace=False):
        row = train.iloc[i]
        for k in (7, 28):
            key = (row["store_id"], row["product_id"], row["date"] - pd.Timedelta(days=k))
            expected = lookup.get(key, np.nan)
            got = row[f"units_sold_lag_{k}d"]
            assert (np.isnan(expected) and np.isnan(got)) or got == expected


def test_retail_calendar_features(prepared):
    train = prepared.partitions.train
    bf = train[train["date"] == pd.Timestamp("2024-11-29")].iloc[0]
    assert bf["is_holiday"] == 1 and bf["is_major_shopping_day"] == 1 and bf["days_to_next_holiday"] == 0
    xmas = train[train["date"] == pd.Timestamp("2024-12-25")].iloc[0]
    assert xmas["is_reduced_trading_day"] == 1
    season = train[train["date"] == pd.Timestamp("2024-12-18")].iloc[0]
    assert season["is_christmas_season"] == 1 and season["is_holiday"] == 0


def test_observed_exogenous_mode_uses_only_lagged_price_and_promo(scenario, synthetic):
    params = dict(scenario.config.implementation.params, exogenous_known_in_advance=False)
    cfg = parse_experiment_config(dict(scenario.config.model_dump(mode="json"), implementation={"name": "retail", "params": params}))
    sc = RetailScenario.from_config(cfg)
    v = to_validated_retail(synthetic.frame, exogenous_known_in_advance=False)
    prepared = sc.prepare(v, synthetic=True)
    names = set(prepared.model_feature_names)
    assert {"price", "promo", "regular_price", "discount_depth"}.isdisjoint(names)
    assert {"price_lag_7d", "promo_lag_7d", "regular_price_lag_7d"} <= names


def test_scenario_rejects_wrong_or_invalid_implementation(scenario):
    base = scenario.config.model_dump(mode="json")
    with pytest.raises(ConfigError):
        RetailScenario.from_config(parse_experiment_config(dict(base, implementation={"name": "energy", "params": {}})))
    with pytest.raises(ConfigError):
        RetailScenario.from_config(parse_experiment_config(dict(base, implementation={"name": "retail", "params": {"x": 1}})))


def test_cli_generate_and_prepare(tmp_path, capsys, prepared):
    from ..conftest import BASELINE_CONFIG

    assert run_main(["--config", str(BASELINE_CONFIG), "--stage", "generate", "--output-dir", str(tmp_path)]) == 0
    import json

    generated = json.loads(capsys.readouterr().out)
    assert generated["data_fingerprint"] == prepared.data_fingerprint
    data_path = tmp_path / "retail_data.csv"
    assert run_main(["--config", str(BASELINE_CONFIG), "--stage", "prepare", "--data", str(data_path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["data_fingerprint"] == prepared.data_fingerprint
    assert out["partitions"] == prepared.partitions.summary()
