"""CD2: four-way chronological partitioning, gaps, non-overlap and holdout isolation."""
from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest

from src.app.services.forecasting_domain.config import PartitionLayout
from src.app.services.forecasting_domain.contracts import (
    PARTITION_ORDER,
    EvaluationStage,
    ForecastTask,
    PartitionName,
)
from src.app.services.forecasting_domain.data.partitioning import (
    HoldoutAccessError,
    PartitionError,
    apply_partitions,
    assign_partition_labels,
    plan_partitions,
)
from src.app.services.forecasting_domain.data.validation import validate_dataset

from ..conftest import make_panel, panel_spec

LAYOUT = PartitionLayout(gap_days=7, baseline_eval_days=28, recent_diagnostic_days=21, recent_holdout_days=21, min_train_days=100)
START, END = date(2024, 1, 1), date(2025, 2, 3)


def test_plan_is_chronological_with_exact_gaps():
    spec = plan_partitions(START, END, LAYOUT, ForecastTask())
    w = {p: spec.window(p) for p in PARTITION_ORDER}
    assert w[PartitionName.TRAIN].start == START and w[PartitionName.RECENT_HOLDOUT].end == END
    assert w[PartitionName.RECENT_HOLDOUT].days == 21
    assert w[PartitionName.RECENT_DIAGNOSTIC].days == 21
    assert w[PartitionName.BASELINE_EVAL].days == 28
    for a, b in zip(PARTITION_ORDER, PARTITION_ORDER[1:]):
        assert w[a].end < w[b].start
        assert spec.gap_between(a, b) == 7
    total = sum(x.days for x in spec.windows) + 3 * 7
    assert total == (END - START).days + 1


def test_gap_follows_larger_horizon():
    task = ForecastTask(horizon_days=10)
    with pytest.raises(PartitionError):
        plan_partitions(START, END, LAYOUT, task)
    spec = plan_partitions(START, END, LAYOUT.model_copy(update={"gap_days": 10}), task)
    assert spec.gap_between("train", "baseline_eval") == 10


def test_insufficient_history_rejected():
    with pytest.raises(PartitionError, match="insufficient history"):
        plan_partitions(START, END, LAYOUT, ForecastTask(), required_history_days=250)
    with pytest.raises(PartitionError):
        plan_partitions(START, START + timedelta(days=60), LAYOUT, ForecastTask())
    with pytest.raises(PartitionError):
        plan_partitions(END, START, LAYOUT, ForecastTask())


def test_plan_is_reproducible():
    a = plan_partitions(START, END, LAYOUT, ForecastTask())
    b = plan_partitions(START, END, LAYOUT, ForecastTask())
    assert a == b and a.model_dump_json() == b.model_dump_json()


def _partitioned():
    v = validate_dataset(make_panel(), panel_spec())
    spec = plan_partitions(v.report.time_min, v.report.time_max, LAYOUT, ForecastTask())
    return v, spec, apply_partitions(v.frame, spec, "ts")


def test_rows_land_in_exactly_one_partition_or_gap():
    v, spec, parts = _partitioned()
    labels = assign_partition_labels(v.frame["ts"], spec)
    assert set(labels.unique()) == {"train", "baseline_eval", "recent_diagnostic", "recent_holdout", "gap"}
    sizes = {s["partition"]: s["rows"] for s in parts.summary()}
    assert sum(sizes.values()) + parts.gap_rows == len(v.frame)
    assert parts.gap_rows == 3 * 7 * 3  # three gaps x seven days x three entities
    # every entity is present in every partition, chronologically separated
    for frame, nxt in [(parts.train, parts.baseline_eval), (parts.baseline_eval, parts.recent_diagnostic)]:
        assert set(frame["entity_id"]) == set(nxt["entity_id"]) == {"E0", "E1", "E2"}
        assert frame["ts"].max() + pd.Timedelta(days=7) < nxt["ts"].min()
    times = [set(f["ts"]) for f in parts.development_partitions().values()]
    assert not (times[0] & times[1]) and not (times[1] & times[2]) and not (times[0] & times[2])


def test_holdout_is_guarded_and_access_is_logged():
    _, spec, parts = _partitioned()
    with pytest.raises(HoldoutAccessError):
        parts.get("recent_holdout")
    assert PartitionName.RECENT_HOLDOUT not in parts.development_partitions()
    assert not hasattr(parts, "holdout") and not hasattr(parts, "recent_holdout")
    for stage in (EvaluationStage.BASELINE, EvaluationStage.DIAGNOSTIC, EvaluationStage.OPTIMIZATION):
        with pytest.raises(HoldoutAccessError):
            parts.release_holdout_for_final_verification(stage=stage, reason="tuning")
    assert not parts.holdout_accessed
    with pytest.raises(HoldoutAccessError):
        parts.release_holdout_for_final_verification(stage=EvaluationStage.FINAL_VERIFICATION, reason=" ")
    hold = parts.release_holdout_for_final_verification(stage=EvaluationStage.FINAL_VERIFICATION, reason="final check")
    assert hold["ts"].min() == pd.Timestamp(spec.window("recent_holdout").start)
    assert parts.holdout_accessed and parts.holdout_access_log[0]["reason"] == "final check"
    hold.loc[:, "y"] = -1  # a released copy cannot alter the stored holdout
    again = parts.release_holdout_for_final_verification(stage=EvaluationStage.FINAL_VERIFICATION, reason="re-read")
    assert (again["y"] >= 0).all()


def test_rows_outside_the_plan_are_rejected():
    v, spec, _ = _partitioned()
    extra = v.frame.iloc[[0]].assign(ts=pd.Timestamp("2023-06-01"))
    with pytest.raises(PartitionError, match="outside"):
        apply_partitions(pd.concat([extra, v.frame]), spec, "ts")
