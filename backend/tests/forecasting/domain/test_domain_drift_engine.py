"""CD4: read-only drift engine — integrity, isolation, metrics and classification (toy panel)."""
from __future__ import annotations

import copy
import json

import numpy as np
import pytest
from pydantic import ValidationError

from src.app.services.forecasting_domain import core_bridge
from src.app.services.forecasting_domain.config import DriftConfig, config_hash
from src.app.services.forecasting_domain.data.partitioning import PartitionedData
from src.app.services.forecasting_domain.drift import (
    BaselineMismatchError,
    CLASSIFICATION_RULES,
    DriftDiagnosticError,
    FeatureDrift,
    PerformanceDrift,
    classify_model,
    run_drift_diagnostics,
)
from src.app.services.forecasting_domain.evaluation import run_baseline_evaluation
from src.app.services.forecasting_domain.models import BaseForecastModel, build_default_registry
from src.app.services.forecasting_domain.records import compare_records
from src.app.services.forecasting_domain.training import run_training

from .test_domain_training_pipeline import _config, _prepared

DRIFT = {"diagnostic_id": "toy_drift", "diagnostic_version": "d1", "baseline_config": "unused.json",
         "baseline_version": "t1", "segmentation": {"segment_columns": ["segment"], "min_segment_size": 20},
         "thresholds": {"min_samples": 20}, "seasonal_features": ["cal_day_of_week"]}


def _drift(**patch):
    return DriftConfig.model_validate({**DRIFT, **patch})


@pytest.fixture(scope="module")
def baseline(tmp_path_factory):
    cfg = _config()
    prepared = _prepared(cfg)
    mdir = tmp_path_factory.mktemp("models")
    rdir = tmp_path_factory.mktemp("records")
    run_training(prepared, cfg, registry=build_default_registry(), models_dir=mdir, config_hash=config_hash(cfg))
    ev = run_baseline_evaluation(prepared, cfg, models_dir=mdir, config_hash=config_hash(cfg))
    record_path = rdir / "baseline_record.json"
    record_path.write_text(json.dumps(ev.record, default=str))
    record = json.loads(record_path.read_text())
    return cfg, prepared, mdir, record, [record_path]


def _run(baseline, drift=None, **kw):
    cfg, prepared, mdir, record, protected = baseline
    return run_drift_diagnostics(prepared, cfg, drift or _drift(), models_dir=mdir, config_hash=config_hash(cfg),
                                 baseline_record=kw.get("record", record), protected_files=protected)


def test_runs_read_only_and_verifies_integrity(baseline, monkeypatch):
    cfg, prepared, mdir, _, protected = baseline
    digests = {m.instance_label: core_bridge.artifact_digest(mdir, m.artifact_ref()) for m in cfg.models}
    file_bytes = protected[0].read_bytes()

    def _no_fit(*a, **k):
        raise AssertionError("fit called during diagnostics")

    monkeypatch.setattr(BaseForecastModel, "fit", _no_fit)
    monkeypatch.setattr(PartitionedData, "release_holdout_for_final_verification", _no_fit)
    run = _run(baseline)
    integ = run.summary["integrity"]
    assert integ["artifacts_unchanged"] and integ["protected_records_unchanged"] and integ["models_not_refitted"]
    assert integ["artifact_sha256_before"] == integ["artifact_sha256_after"]
    assert integ["loaded_model_hash_before"] == integ["loaded_model_hash_after"]
    assert integ["holdout_accessed"] is False and integ["partitions_read"] == ["baseline_eval", "recent_diagnostic"]
    assert integ["reference_metrics_consistent_with_baseline_record"]["max_abs_difference"] < 1e-9
    assert {m.instance_label: core_bridge.artifact_digest(mdir, m.artifact_ref()) for m in cfg.models} == digests
    assert protected[0].read_bytes() == file_bytes and not prepared.partitions.holdout_accessed


def test_holdout_cannot_be_configured():
    for part in ("recent_holdout",):
        with pytest.raises(ValidationError):
            _drift(recent_partition=part)
    with pytest.raises(ValidationError):
        _drift(reference_partition="recent_diagnostic", recent_partition="baseline_eval")


def test_performance_metrics_and_changes_are_correct(baseline):
    _, prepared, _, _, _ = baseline
    run = _run(baseline)
    for perf in run.drift_metrics["performance"]:
        ref, rec = perf["reference"], perf["recent"]
        assert ref["partition"] == "baseline_eval" and rec["partition"] == "recent_diagnostic"
        assert ref["n_observations"] == len(prepared.partitions.baseline_eval)
        assert rec["n_observations"] == len(prepared.partitions.recent_diagnostic)
        assert perf["mae"]["absolute_change"] == pytest.approx(rec["mae"] - ref["mae"])
        assert perf["mae"]["relative_change"] == pytest.approx((rec["mae"] - ref["mae"]) / ref["mae"])
        assert perf["bias"]["bias_delta"] == pytest.approx(rec["bias"] - ref["bias"])
        assert perf["bias"]["abs_bias_change"] == pytest.approx(abs(rec["bias"]) - abs(ref["bias"]))
    windows = run.identity["reference_window"], run.identity["recent_window"]
    assert windows[0]["end"] < windows[1]["start"]  # chronological, gap preserved


def test_residual_sign_and_segments(baseline):
    run = _run(baseline)
    for res, perf in zip(run.drift_metrics["residuals"], run.drift_metrics["performance"]):
        assert res["recent_summary"]["mean"] == pytest.approx(perf["recent"]["bias"])  # residual = pred - actual
        assert res["ks"]["n_reference"] == perf["reference"]["n_observations"]
    dims = {s["dimension"] for s in run.drift_metrics["segments"]}
    assert {"entity_id", "segment", "time_period"} <= dims


def test_classification_is_deterministic_and_transparent(baseline):
    a, b = _run(baseline), _run(baseline)
    assert compare_records(a.summary, b.summary, 1e-9) == []
    assert a.feature_drift == b.feature_drift
    allowed = {c for c, _ in CLASSIFICATION_RULES}
    for model in a.summary["models"]:
        assert model["classification"] in allowed
        assert {i["name"] for i in model["indicators"]} == {
            "mae_deterioration", "rmse_deterioration", "bias_magnitude_worsened",
            "residual_distribution_shift", "feature_distribution_shift"}
        assert all(i["rule"] for i in model["indicators"])
    assert a.summary["classification_rules"][0]["classification"] == "inconclusive_insufficient_evidence"


def test_insufficient_samples_are_inconclusive(baseline):
    run = _run(baseline, _drift(thresholds={"min_samples": 10_000}))
    assert {m["classification"] for m in run.summary["models"]} == {"inconclusive_insufficient_evidence"}


def test_seasonal_inputs_do_not_count_toward_feature_indicator(baseline):
    run = _run(baseline)
    feats = {f["feature"]: f for f in run.feature_drift["features"]}
    assert feats["cal_day_of_week"]["seasonal"] and not feats["cal_day_of_week"]["counts_toward_indicator"]
    assert feats["entity_id_code"]["kind"] == "categorical" and feats["entity_id_code"]["ks"] is None


def _perf(mae_rel, bias_change):
    pm = dict(partition="baseline_eval", n_observations=500, period_start="2024-01-01", period_end="2024-02-01",
              mae=10.0, rmse=12.0, bias=0.0, normalized_bias=0.0, r2=0.5)
    mc = dict(reference=10.0, recent=10.0 * (1 + mae_rel), absolute_change=10.0 * mae_rel,
              relative_change=mae_rel, relative_change_defined=True)
    bc = dict(reference_bias=0.0, recent_bias=1.0, bias_delta=1.0, reference_abs_bias=0.0, recent_abs_bias=1.0,
              abs_bias_change=1.0, reference_normalized_bias=0.0, recent_normalized_bias=bias_change,
              abs_normalized_bias_change=bias_change, direction_changed=False, magnitude_worsened=bias_change > 0)
    return PerformanceDrift(model_label="m", reference=pm, recent={**pm, "partition": "recent_diagnostic"},
                            mae=mc, rmse={**mc}, bias=bc)


def _residual(sig):
    from src.app.services.forecasting_domain.drift import KSResult, ResidualDiagnostics

    ks = KSResult(status="ok", statistic=0.2 if sig else 0.01, p_value=1e-9 if sig else 0.5, n_reference=500,
                  n_recent=500)
    return ResidualDiagnostics(model_label="m", reference_summary={}, recent_summary={}, ks=ks,
                               ks_p_adjusted=ks.p_value, ks_significant=sig, period_mean_ks=ks, tail={})


def _feature(flagged, seasonal=False):
    from src.app.services.forecasting_domain.drift import PSIResult

    psi = PSIResult(status="ok", method="quantile_bins", psi=0.5 if flagged else 0.01, bins=(),
                    reference_fractions=(), recent_fractions=(), missing_rate_reference=0, missing_rate_recent=0)
    return FeatureDrift(feature="x", kind="numeric", seasonal=seasonal, psi=psi,
                        psi_band="major" if flagged else "stable", ks=None, ks_p_adjusted=None, ks_significant=False,
                        reference_stats={}, recent_stats={}, flagged=flagged,
                        counts_toward_indicator=flagged and not seasonal)


def test_feature_drift_and_performance_deterioration_are_distinct():
    cfg = _drift()
    cls, _ = classify_model(_perf(0.0, 0.0), _residual(False), [_feature(True)], cfg)
    assert cls == "drift_indicators_detected"  # input shift alone is not called degradation
    cls, _ = classify_model(_perf(0.25, 0.0), _residual(False), [_feature(False)], cfg)
    assert cls == "performance_deterioration_detected"  # degradation without marginal input shift
    cls, _ = classify_model(_perf(0.0, 0.0), _residual(False), [_feature(True, seasonal=True)], cfg)
    assert cls == "no_material_drift_detected"
    cls, inds = classify_model(_perf(0.0, 0.2), _residual(True), [], cfg)
    assert cls == "drift_indicators_detected"
    assert {i.name for i in inds if i.triggered} == {"bias_magnitude_worsened", "residual_distribution_shift"}
    undefined = _perf(0.0, 0.0).model_copy(update={"mae": _perf(0.0, 0.0).mae.model_copy(
        update={"relative_change": None, "relative_change_defined": False})})
    cls, inds = classify_model(undefined, _residual(False), [], cfg)
    assert cls == "no_material_drift_detected" and not inds[0].triggered  # undefined ratio never triggers


def test_mismatched_baseline_record_is_a_blocker(baseline):
    record = copy.deepcopy(baseline[3])
    record["identity"]["data_fingerprint"] = "0" * 64
    with pytest.raises(BaselineMismatchError):
        _run(baseline, record=record)
    record = copy.deepcopy(baseline[3])
    record["metrics"]["baseline_eval"]["ridge"]["mae"] += 0.5
    with pytest.raises(BaselineMismatchError):
        _run(baseline, record=record)
    with pytest.raises(BaselineMismatchError):
        _run(baseline, _drift(baseline_version="t9"))


def test_invalid_segment_or_seasonal_configuration(baseline):
    with pytest.raises(DriftDiagnosticError):
        _run(baseline, _drift(segmentation={"segment_columns": ["nope"]}))
    with pytest.raises(DriftDiagnosticError):
        _run(baseline, _drift(seasonal_features=["not_a_feature"]))


def test_markdown_summary_is_generated(baseline):
    md = _run(baseline).markdown
    assert md.startswith("# Drift diagnostic `toy_drift-d1`") and "## Limitations" in md
    assert np.isfinite(len(md))
