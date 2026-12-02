"""CD2: generic dataset validation, quality reporting and fingerprinting."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.app.services.forecasting_domain.data.validation import (
    DatasetValidationError,
    dataset_fingerprint,
    validate_dataset,
)

from ..conftest import make_panel, panel_spec


def test_valid_panel_is_canonicalised_and_reported():
    raw = make_panel().sample(frac=1.0, random_state=1)  # shuffled input
    v = validate_dataset(raw, panel_spec())
    q = v.report
    assert q.ok and q.n_rows == 1200 and q.n_entities == 3 and q.n_timestamps == 400
    assert str(q.time_min) == "2024-01-01" and str(q.time_max) == "2025-02-03"
    assert q.panel_completeness == 1.0 and q.duplicate_key_rows == 0
    assert not q.input_chronologically_sorted and any("canonical order" in w for w in q.warnings)
    f = v.frame
    assert list(f.columns) == ["entity_id", "ts", "y", "x_known", "x_obs", "segment"]
    assert f.groupby("entity_id")["ts"].apply(lambda s: s.is_monotonic_increasing).all()
    assert f["y"].dtype == float and f["ts"].dtype == "datetime64[ns]"


def test_fingerprint_is_deterministic_order_invariant_and_sensitive():
    spec = panel_spec()
    a = validate_dataset(make_panel(), spec)
    b = validate_dataset(make_panel().iloc[::-1], spec)
    assert a.fingerprint == b.fingerprint == dataset_fingerprint(a.frame, spec)
    changed = make_panel()
    changed.loc[5, "y"] += 0.001
    assert validate_dataset(changed, spec).fingerprint != a.fingerprint
    assert validate_dataset(make_panel(seed=1), spec).fingerprint != a.fingerprint


def _expect_error(frame, fragment, **kwargs):
    with pytest.raises(DatasetValidationError) as exc:
        validate_dataset(frame, panel_spec(), **kwargs)
    assert fragment in str(exc.value)
    return exc.value.report


def test_missing_columns_and_empty_rejected():
    with pytest.raises(DatasetValidationError, match="missing required columns"):
        validate_dataset(make_panel().drop(columns=["y"]), panel_spec())
    with pytest.raises(DatasetValidationError, match="rows"):
        validate_dataset(make_panel().iloc[:0], panel_spec())
    with pytest.raises(TypeError):
        validate_dataset([1, 2], panel_spec())


def test_entity_key_problems_rejected():
    df = make_panel()
    df.loc[3, "entity_id"] = None
    report = _expect_error(df, "missing values")
    assert report.missing_values["entity_id"] == 1
    df = make_panel()
    df.loc[3, "entity_id"] = "  "
    _expect_error(df, "blank")


def test_timestamp_problems_rejected():
    df = make_panel().astype({"ts": object})
    df.loc[2, "ts"] = "not a date"
    report = _expect_error(df, "unparseable")
    assert report.invalid_values["ts"] == 1
    df = make_panel()
    df.loc[2, "ts"] = df.loc[2, "ts"] + pd.Timedelta(hours=5)
    _expect_error(df, "time-of-day")
    df = make_panel()
    df["ts"] = df["ts"].dt.tz_localize("UTC")
    _expect_error(df, "timezone-aware")


def test_target_problems_rejected():
    for value, fragment in [(None, "missing"), ("abc", "non-numeric"), (np.inf, "infinite"), (-1.0, "negative")]:
        df = make_panel().astype({"y": object})
        df.loc[7, "y"] = value
        _expect_error(df, fragment)


def test_feature_problems():
    df = make_panel().astype({"x_known": object})
    df.loc[1, "x_known"] = "oops"
    _expect_error(df, "non-numeric")
    df = make_panel()
    df.loc[1, "x_known"] = np.inf
    _expect_error(df, "infinite")
    df = make_panel()
    df.loc[1:4, "x_known"] = np.nan  # partial missing feature values are reported, not fatal
    v = validate_dataset(df, panel_spec())
    assert v.report.missing_values["x_known"] == 4 and any("x_known" in w for w in v.report.warnings)
    df = make_panel()
    df["x_known"] = np.nan  # a required feature that is entirely missing is fatal
    _expect_error(df, "x_known")


def test_duplicates_rejected():
    df = make_panel()
    df = pd.concat([df, df.iloc[[10]]], ignore_index=True)
    report = _expect_error(df, "share an entity/timestamp key")
    assert report.duplicate_key_rows == 2


def test_incomplete_panel_reported_and_optionally_rejected():
    df = make_panel().drop(index=[5, 6, 7])
    v = validate_dataset(df, panel_spec())
    assert v.report.panel_completeness < 1.0
    _expect_error(df, "incomplete", require_complete_panel=True)
