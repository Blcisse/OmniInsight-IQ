"""CD4 end-to-end: read-only drift diagnostics of the retail baseline on the controlled shift.

The generator's known shift parameters are used only in post-diagnostic validation
assertions below — never as diagnostic inputs.
"""
from __future__ import annotations

import hashlib
import json

import pytest

from src.app.services.forecasting_domain.records import compare_records
from src.app.services.forecasting_retail import run as cli

from ..conftest import REPO_ROOT

DRIFT_CONFIG = REPO_ROOT / "domains" / "forecasting" / "configs" / "retail" / "drift.json"
COMMITTED = REPO_ROOT / "domains" / "forecasting" / "results" / "retail_baseline" / "diagnostics" / "retail_baseline_drift-drift-v1"
LABELS = ["random_forest", "hist_gradient_boosting", "ridge"]


def _hashes(paths):
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}


@pytest.fixture(scope="module")
def drift(baseline_run, tmp_path_factory):
    protected = [p for p in baseline_run["models_dir"].rglob("*") if p.is_file()]
    protected += [p for p in baseline_run["out"].iterdir() if p.is_file()]
    before = _hashes(protected)
    out = tmp_path_factory.mktemp("drift")
    result = cli.run_drift(DRIFT_CONFIG, models_dir=baseline_run["models_dir"], results_dir=baseline_run["results_dir"],
                           data_dir=baseline_run["data_dir"], output_dir=out)
    after = _hashes(protected)
    load = lambda name: json.loads((out / name).read_text())  # noqa: E731
    return {"result": result, "out": out, "before": before, "after": after, "summary": load(cli.DRIFT_SUMMARY),
            "metrics": load(cli.DRIFT_METRICS), "features": load(cli.FEATURE_DRIFT), "baseline": baseline_run}


def test_baseline_is_completely_preserved(drift):
    assert drift["before"] == drift["after"] and len(drift["before"]) == 6 + 5  # 3 models x 2 files + 5 records
    integ = drift["summary"]["integrity"]
    assert integ["artifacts_unchanged"] and integ["protected_records_unchanged"] and integ["models_not_refitted"]
    assert integ["artifact_sha256_before"] == integ["artifact_sha256_after"]
    assert integ["reference_metrics_consistent_with_baseline_record"]["max_abs_difference"] < 1e-9


def test_holdout_isolated_and_partitions_correct(drift):
    s = drift["summary"]
    assert s["integrity"]["holdout_accessed"] is False
    assert s["integrity"]["partitions_read"] == ["baseline_eval", "recent_diagnostic"]
    assert s["identity"]["reference_window"] == {"name": "baseline_eval", "start": "2025-06-05", "end": "2025-08-27"}
    assert s["identity"]["recent_window"] == {"name": "recent_diagnostic", "start": "2025-09-04", "end": "2025-10-29"}
    for p in drift["metrics"]["performance"]:
        assert p["reference"]["n_observations"] == 16_800 and p["recent"]["n_observations"] == 11_200
        assert p["recent"]["period_end"] < "2025-11-06"


def test_all_three_models_evaluated_under_equivalent_conditions(drift):
    perf = {p["model_label"]: p for p in drift["metrics"]["performance"]}
    assert sorted(perf) == sorted(LABELS)
    assert len({(p["reference"]["n_observations"], p["recent"]["n_observations"]) for p in perf.values()}) == 1
    assert {m["artifact_version"] for m in drift["summary"]["models"]} == {"baseline-v1"}


def test_reference_period_matches_the_cd3_baseline(drift):
    baseline = json.loads((drift["baseline"]["out"] / cli.BASELINE_RECORD).read_text())
    for p in drift["metrics"]["performance"]:
        stored = baseline["metrics"]["baseline_eval"][p["model_label"]]
        assert p["reference"]["mae"] == pytest.approx(stored["mae"], abs=1e-9)
        assert p["reference"]["bias"] == pytest.approx(stored["bias"], abs=1e-9)


def test_shift_produces_over_forecasting_and_residual_drift(drift):
    """Diagnostic evidence: every model over-forecasts the recent period and its residuals shift."""
    for model in drift["summary"]["models"]:
        ind = {i["name"]: i for i in model["indicators"]}
        assert ind["bias_magnitude_worsened"]["triggered"], model["model_label"]
        assert ind["residual_distribution_shift"]["triggered"], model["model_label"]
        assert ind["feature_distribution_shift"]["triggered"]
        assert model["classification"] in {"performance_deterioration_detected", "drift_indicators_detected"}
    for p in drift["metrics"]["performance"]:
        assert p["recent"]["bias"] > 2.0 and p["bias"]["magnitude_worsened"]  # positive = over-forecasting


def test_promotion_rows_carry_the_largest_bias_increase(drift):
    segs = [s for s in drift["metrics"]["segments"] if s["dimension"] == "promo"]
    for label in LABELS:
        by = {s["segment"]: s for s in segs if s["model_label"] == label}
        assert by["1.0"]["bias_recent"] > 3 * by["0.0"]["bias_recent"] > 0


def test_feature_drift_points_at_planned_inputs_not_just_the_calendar(drift):
    feats = {f["feature"]: f for f in drift["features"]["features"]}
    flagged = set(drift["summary"]["feature_drift_overview"]["flagged_non_seasonal"])
    assert {"regular_price", "price_vs_reference", "promo_roll_mean_28d_off7d"} <= flagged
    assert feats["cal_month"]["seasonal"] and not feats["cal_month"]["counts_toward_indicator"]
    assert feats["store_id_code"]["ks"] is None and feats["store_id_code"]["psi"]["psi"] < 0.01  # same entities
    for f in feats.values():
        assert f["psi"]["psi"] is None or f["psi"]["psi"] >= 0


def test_post_diagnostic_validation_against_known_generation_parameters(drift, scenario):
    """Isolated check (not a diagnostic input): detected direction matches the configured regime change."""
    shift = scenario.params.generator.shift
    assert str(shift.start_date) == drift["summary"]["identity"]["recent_window"]["start"]
    assert shift.demand_level_multiplier < 1 and shift.promo_lift_multiplier < 1  # less demand than learned
    assert all(p["recent"]["bias"] > 0 for p in drift["metrics"]["performance"])  # → over-forecasting observed
    assert shift.price_level_multiplier > 1
    feats = {f["feature"]: f for f in drift["features"]["features"]}
    assert feats["regular_price"]["recent_stats"]["mean"] > feats["regular_price"]["reference_stats"]["mean"]


def test_reproduces_committed_diagnostics(drift):
    assert COMMITTED.is_dir(), "committed CD4 diagnostics are missing"
    committed = json.loads((COMMITTED / cli.DRIFT_SUMMARY).read_text())
    assert compare_records(committed, drift["summary"], 1e-9) == []
    assert json.loads((COMMITTED / cli.FEATURE_DRIFT).read_text()) == drift["features"]
    assert (COMMITTED / cli.DRIFT_MARKDOWN).read_text() == (drift["out"] / cli.DRIFT_MARKDOWN).read_text()


def test_rerun_verifies_and_missing_baseline_is_a_blocker(drift, tmp_path, capsys):
    b = drift["baseline"]
    again = cli.run_drift(DRIFT_CONFIG, models_dir=b["models_dir"], results_dir=b["results_dir"],
                          data_dir=b["data_dir"], output_dir=drift["out"])
    assert again["diagnostic_summary_status"] == "verified"
    code = cli.main(["--config", str(DRIFT_CONFIG), "--stage", "drift", "--results-dir", str(tmp_path),
                     "--models-dir", str(b["models_dir"]), "--data-dir", str(b["data_dir"])])
    err = json.loads(capsys.readouterr().err)
    assert code == 2 and err["error"] == "FileNotFoundError" and "not rebuilt" in err["message"]
