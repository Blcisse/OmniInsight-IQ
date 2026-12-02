"""CD4: drift statistics — relative changes, Holm, KS, PSI (numeric, discrete, categorical)."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from scipy import stats

from src.app.services.forecasting_domain.config import PSIConfig
from src.app.services.forecasting_domain.drift import (
    holm_adjust,
    ks_two_sample,
    psi_band,
    psi_categorical,
    psi_numeric,
    relative_change,
)

CFG = PSIConfig()


def test_relative_change_and_undefined_denominator():
    assert relative_change(10.0, 12.0, min_denominator=1e-9) == pytest.approx(0.2)
    assert relative_change(-2.0, -1.0, min_denominator=1e-9) == pytest.approx(0.5)
    assert relative_change(0.0, 5.0, min_denominator=1e-9) is None
    assert relative_change(1e-12, 5.0, min_denominator=1e-9) is None


def test_holm_adjustment():
    adj = holm_adjust({"a": 0.01, "b": 0.04, "c": 0.03, "d": None})
    assert adj["a"] == pytest.approx(0.03)  # 3 * 0.01
    assert adj["c"] == pytest.approx(0.06)  # 2 * 0.03
    assert adj["b"] == pytest.approx(0.06)  # max(1 * 0.04, previous) — monotone
    assert adj["d"] is None
    assert holm_adjust({"x": 0.9, "y": 0.8})["x"] == 1.0


def test_ks_identical_control_and_shifted_case():
    rng = np.random.default_rng(0)
    a = rng.normal(0, 1, 2000)
    same = ks_two_sample(a, a, min_samples=100)
    assert same.statistic == 0.0 and same.p_value == pytest.approx(1.0)
    null = ks_two_sample(a, rng.normal(0, 1, 2000), min_samples=100)
    assert null.p_value > 0.01
    shifted = ks_two_sample(a, rng.normal(0.5, 1, 2000), min_samples=100)
    ref = stats.ks_2samp(a, rng.normal(0.5, 1, 2000))
    assert shifted.p_value < 1e-10 and shifted.statistic > 0.15
    assert ref.statistic == pytest.approx(shifted.statistic, abs=0.05)
    assert shifted.n_reference == shifted.n_recent == 2000


def test_ks_insufficient_and_invalid_samples():
    res = ks_two_sample([1.0, 2.0], [1.0, 2.0, 3.0], min_samples=10)
    assert res.status == "insufficient" and res.statistic is None and res.p_value is None
    res = ks_two_sample(np.r_[np.full(200, np.nan), np.arange(50.0)], np.arange(200.0), min_samples=100)
    assert res.status == "insufficient" and res.n_reference == 50  # NaN/inf are dropped, then counted


def test_numeric_psi_matches_manual_computation_with_reference_bins():
    rng = np.random.default_rng(1)
    ref = pd.Series(rng.normal(0, 1, 5000))
    rec = pd.Series(rng.normal(0.3, 1, 5000))
    res = psi_numeric(ref, rec, CFG)
    inner = np.quantile(ref, np.linspace(0, 1, 11)[1:-1])
    r = np.bincount(np.searchsorted(inner, ref, side="left"), minlength=10) / 5000
    c = np.bincount(np.searchsorted(inner, rec, side="left"), minlength=10) / 5000
    manual = float(np.sum((c - r) * np.log(c / r)))
    assert res.method == "quantile_bins" and len(res.bins) == 10
    assert res.psi == pytest.approx(manual, rel=1e-6)
    assert res.reference_fractions == pytest.approx([0.1] * 10, abs=1e-3)  # reference defines deciles
    assert psi_numeric(ref, ref, CFG).psi == pytest.approx(0.0, abs=1e-12)


def test_bins_are_stable_and_derived_from_reference_only():
    rng = np.random.default_rng(2)
    ref = pd.Series(rng.uniform(0, 1, 3000))
    a = psi_numeric(ref, pd.Series(rng.uniform(0, 1, 3000)), CFG)
    b = psi_numeric(ref, pd.Series(rng.uniform(5, 6, 3000)), CFG)  # far outside the reference range
    assert a.bins == b.bins  # recent data never moves the edges
    assert b.recent_fractions[-1] == pytest.approx(1.0, abs=1e-3)  # all mass in the top reference bin
    assert np.isfinite(b.psi) and b.psi > 5  # empty bins are smoothed, result stays finite


def test_missing_values_form_their_own_bin():
    ref = pd.Series(np.r_[np.arange(100.0), [np.nan] * 0])
    rec = pd.Series(np.r_[np.arange(80.0), [np.nan] * 20])
    res = psi_numeric(ref, rec, CFG)
    assert res.bins[-1] == "__missing__"
    assert res.missing_rate_reference == 0.0 and res.missing_rate_recent == pytest.approx(0.2)
    assert res.recent_fractions[-1] == pytest.approx(0.2, abs=1e-3) and res.psi > 0.5
    empty = psi_numeric(pd.Series([np.nan] * 5), rec, CFG)
    assert empty.status == "insufficient" and empty.psi is None


def test_constant_and_low_cardinality_features():
    const = psi_numeric(pd.Series(np.ones(500)), pd.Series(np.ones(300)), CFG)
    assert const.method == "discrete_levels" and const.psi == pytest.approx(0.0, abs=1e-12)
    changed = psi_numeric(pd.Series(np.ones(500)), pd.Series(np.r_[np.ones(150), np.zeros(150)]), CFG)
    assert changed.unseen_levels == ("0.0",) and changed.unseen_fraction_recent == pytest.approx(0.5)
    assert np.isfinite(changed.psi) and changed.psi > 1
    binary = psi_numeric(pd.Series([0, 1] * 500), pd.Series([0] * 700 + [1] * 300), CFG)
    expected = (0.3 - 0.5) * np.log(0.3 / 0.5) + (0.7 - 0.5) * np.log(0.7 / 0.5)
    assert binary.method == "discrete_levels" and binary.psi == pytest.approx(expected, rel=1e-3)


def test_categorical_psi_unseen_missing_and_determinism():
    ref = pd.Series(["a"] * 50 + ["b"] * 50)
    rec = pd.Series(["a"] * 40 + ["b"] * 40 + ["c"] * 10 + [None] * 10)
    r1, r2 = psi_categorical(ref, rec, CFG), psi_categorical(ref.sample(frac=1, random_state=3), rec, CFG)
    assert r1 == r2  # order of observations is irrelevant
    assert r1.method == "categorical" and r1.bins == ("a", "b", "__missing__", "c")
    assert r1.unseen_levels == ("__missing__", "c") and r1.unseen_fraction_recent == pytest.approx(0.2)
    assert np.isfinite(r1.psi) and r1.psi > 0


def test_psi_bands():
    assert psi_band(0.05, moderate=0.1, major=0.25) == "stable"
    assert psi_band(0.1, moderate=0.1, major=0.25) == "moderate"
    assert psi_band(0.3, moderate=0.1, major=0.25) == "major"
    assert psi_band(None, moderate=0.1, major=0.25) == "undefined"
