"""CD5: controlled optimization engine — evidence, declared changes, selection, freeze, holdout, integrity."""
from __future__ import annotations

import copy
import json

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from src.app.services.forecasting_domain import core_bridge
from src.app.services.forecasting_domain.config import (
    DriftConfig,
    EvidenceCheck,
    OptimizationConfig,
    config_hash,
)
from src.app.services.forecasting_domain.data.partitioning import HoldoutAccessError, PartitionedData
from src.app.services.forecasting_domain.drift import run_drift_diagnostics
from src.app.services.forecasting_domain.evaluation import run_baseline_evaluation
from src.app.services.forecasting_domain.models import build_default_registry
from src.app.services.forecasting_domain.optimization import (
    EvidenceMismatchError,
    ExperimentFinalizedError,
    HoldoutContaminationError,
    OptimizationError,
    UndeclaredChangeError,
    check_evidence,
    classify_verification,
    compare_metrics,
    recency_weights,
    resolve_pointer,
    run_optimization,
)
from src.app.services.forecasting_domain.records import compare_records
from src.app.services.forecasting_domain.training import run_training

from .test_domain_training_pipeline import MODELS, _config, _prepared

HGB = MODELS[1]["params"]
EVIDENCE = [{"source": "diagnostic_summary", "pointer": "/metrics/performance/hist_gradient_boosting/mae/0",
             "op": ">", "value": 0}]


def _hyp(hid, changes, threshold=0.0):
    return {"hypothesis_id": hid, "baseline_model": "hist_gradient_boosting",
            "observed_problem": "toy observed problem for testing", "supporting_evidence": EVIDENCE,
            "proposed_modification": "toy proposed modification", "declared_changes": changes,
            "success_threshold": threshold}


def _opt(**patch):
    base = {
        "optimization_id": "toy_opt", "optimization_version": "o1", "baseline_config": "unused",
        "baseline_version": "t1", "baseline_model": "hist_gradient_boosting", "diagnostic_config": "unused",
        "selection": {"min_relative_improvement": 0.0, "max_rmse_relative_increase": 1.0},
        "experiments": [
            {"experiment_id": "e_loss", "hypothesis": _hyp("H1", ["params"]),
             "model": {"name": "hist_gradient_boosting", "seed": 42, "artifact_version": "o1",
                       "params": {**HGB, "loss": "poisson"}}},
            {"experiment_id": "e_drop", "hypothesis": _hyp("H2", ["feature_exclusions"]),
             "model": {"name": "hist_gradient_boosting", "seed": 42, "artifact_version": "o1", "params": HGB},
             "feature_exclusions": ["cal_day_of_week"]},
            {"experiment_id": "e_recent", "hypothesis": _hyp("H3", ["training_weighting"]),
             "model": {"name": "hist_gradient_boosting", "seed": 42, "artifact_version": "o1", "params": HGB},
             "training_weighting": "exponential_recency", "recency_half_life_days": 60},
            {"experiment_id": "e_iters", "hypothesis": _hyp("H4", ["params"]),  # toy baseline is under-fitted
             "model": {"name": "hist_gradient_boosting", "seed": 42, "artifact_version": "o1",
                       "params": {**HGB, "max_iter": 150}}},
        ],
    }
    base.update(patch)
    return OptimizationConfig.model_validate(base)


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    cfg = _config()
    root = tmp_path_factory.mktemp("opt")
    mdir = root / "models"
    prep = _prepared(cfg)
    run_training(prep, cfg, registry=build_default_registry(), models_dir=mdir, config_hash=config_hash(cfg))
    ev = run_baseline_evaluation(prep, cfg, models_dir=mdir, config_hash=config_hash(cfg))
    rec_dir = root / "records"
    rec_dir.mkdir()
    (rec_dir / "baseline_record.json").write_text(json.dumps(ev.record, default=str))
    baseline_record = json.loads((rec_dir / "baseline_record.json").read_text())
    dcfg = DriftConfig.model_validate({"diagnostic_id": "toy_drift", "diagnostic_version": "d1", "baseline_config": "x",
                                       "baseline_version": "t1", "thresholds": {"min_samples": 20},
                                       "segmentation": {"min_segment_size": 20}})
    dr = run_drift_diagnostics(prep, cfg, dcfg, models_dir=mdir, config_hash=config_hash(cfg),
                               baseline_record=baseline_record, protected_files=[rec_dir / "baseline_record.json"])
    diag = {"diagnostic_summary": json.loads(json.dumps(dr.summary, default=str)),
            "drift_metrics": json.loads(json.dumps(dr.drift_metrics, default=str)),
            "feature_drift": json.loads(json.dumps(dr.feature_drift, default=str))}
    protected = sorted(p for p in mdir.rglob("*") if p.is_file()) + [rec_dir / "baseline_record.json"]
    return {"cfg": cfg, "mdir": mdir, "root": root, "record": baseline_record, "diag": diag, "protected": protected}


def _run(ctx, ocfg, name, *, prepared=None, record=None, diag=None):
    prep = prepared or _prepared(ctx["cfg"])
    return prep, run_optimization(
        prep, baseline_config=ctx["cfg"], baseline_config_hash=config_hash(ctx["cfg"]), optimization_config=ocfg,
        diagnostic_records=diag or ctx["diag"], expected_diagnostic_run_id="toy_drift-d1",
        baseline_record=record or ctx["record"], registry=build_default_registry(), baseline_models_dir=ctx["mdir"],
        candidate_models_dir=ctx["root"] / f"cand_{name}", output_dir=ctx["root"] / f"out_{name}",
        protected_files=ctx["protected"])


@pytest.fixture(scope="module")
def selected_run(ctx):
    return _run(ctx, _opt(), "sel")


# Configuration and evidence ------------------------------------------------------------------
def test_pointer_resolution_and_evidence_checks(ctx):
    doc = {"a": {"b": [1, 2]}, "rows": [{"k": "x", "v": 3}, {"k": "y", "v": 4}]}
    assert resolve_pointer(doc, "/a/b/1") == 2
    assert resolve_pointer(doc, "/rows[k=y]/v") == 4
    with pytest.raises(KeyError):
        resolve_pointer(doc, "/rows[k=z]/v")
    ok = check_evidence(EvidenceCheck(**EVIDENCE[0]), ctx["diag"])
    assert ok["satisfied"] and ok["actual"] > 0
    bad = check_evidence(EvidenceCheck(source="diagnostic_summary", pointer=EVIDENCE[0]["pointer"], op="<", value=0),
                         ctx["diag"])
    assert not bad["satisfied"]
    with pytest.raises(EvidenceMismatchError):
        check_evidence(EvidenceCheck(source="drift_metrics", pointer="/nope", op="==", value=1), ctx["diag"])


@pytest.mark.parametrize("mutate", [
    lambda c: c["experiments"][0].update(model={**c["experiments"][0]["model"], "name": "ridge"}),  # other family
    lambda c: c["experiments"][0].update(model={**c["experiments"][0]["model"], "artifact_version": None}),
    lambda c: c["experiments"][0]["hypothesis"].update(supporting_evidence=[]),  # unsupported, not exploratory
    lambda c: c["experiments"][2].update(recency_half_life_days=None),
    lambda c: c["experiments"][1].update(experiment_id="e_loss"),  # duplicate id
    lambda c: c["experiments"][0]["hypothesis"].update(evaluation_metric="rmse"),
    lambda c: c["experiments"][0]["hypothesis"].update(allowed_development_partition="recent_holdout"),
])
def test_invalid_optimization_configs_rejected(mutate):
    raw = json.loads(_opt().model_dump_json())
    mutate(raw)
    with pytest.raises(ValidationError):
        OptimizationConfig.model_validate(raw)


def test_unsupported_evidence_stops_before_training(ctx):
    raw = json.loads(_opt().model_dump_json())
    raw["experiments"][0]["hypothesis"]["supporting_evidence"][0]["op"] = "<"
    with pytest.raises(EvidenceMismatchError):
        _run(ctx, OptimizationConfig.model_validate(raw), "bad_evidence")
    assert not (ctx["root"] / "cand_bad_evidence").exists()


def test_undeclared_changes_are_refused(ctx):
    raw = json.loads(_opt().model_dump_json())
    raw["experiments"][1]["model"]["seed"] = 7  # silent seed change alongside a feature exclusion
    with pytest.raises(UndeclaredChangeError):
        _run(ctx, OptimizationConfig.model_validate(raw), "undeclared")


# Training, partitions and selection ---------------------------------------------------------
def test_candidates_train_on_baseline_train_rows_only(selected_run):
    prep, run = selected_run
    for e in run.experiment_log["experiments"]:
        assert e["controls"]["training_window"]["name"] == "train"
        assert e["controls"]["training_rows"] == run.experiment_log["experiments"][0]["controls"]["training_rows"]
        assert e["status"] == "evaluated" and e["candidate_artifact"]["version"] == "o1"
    drop = next(e for e in run.experiment_log["experiments"] if e["experiment_id"] == "e_drop")
    assert drop["modified_variables"] == {"feature_exclusions": ["cal_day_of_week"]}
    assert "params" in drop["controls"]["unchanged"] and "seed" in drop["controls"]["unchanged"]


def test_selection_uses_baseline_eval_and_is_frozen_before_holdout(selected_run, ctx):
    prep, run = selected_run
    log, sel, fin = run.experiment_log, run.selection_record, run.final_verification
    assert log["development_partition"] == "baseline_eval"
    assert sel["holdout_accessed_before_freeze"] is False
    chosen = sel["metrics"]["selected_experiment"]
    assert chosen is not None  # the toy configuration guarantees a qualifying candidate
    maes = {e["experiment_id"]: e["development_metrics"]["mae"] for e in log["experiments"]
            if e["selection"]["decision"] in ("selected", "qualified_not_selected")}
    if chosen:
        assert maes[chosen] == min(maes.values())
        assert fin["holdout"]["accessed"] and len(prep.partitions.holdout_access_log) == 1
        assert fin["holdout"]["access_log"][0]["reason"].endswith(chosen)
        stored = json.loads((run.output_dir / "selection_record.json").read_text())
        import hashlib
        assert hashlib.sha256((run.output_dir / "selection_record.json").read_bytes()).hexdigest() == \
            fin["selection_record_sha256"]
        assert stored["metrics"]["selected_experiment"] == fin["metrics"]["selected_experiment"]
        assert fin["run_record"]["stage"] == "final_verification" and fin["run_record"]["holdout_accessed"] is True
    assert fin["metrics"]["outcome"] in {"verified_improvement", "no_verified_improvement", "regression",
                                         "inconclusive", "no_qualifying_candidate"}


def test_recent_diagnostic_targets_never_read(ctx, monkeypatch):
    calls = []
    original = PartitionedData.get

    def spy(self, name):
        calls.append(str(getattr(name, "value", name)))
        return original(self, name)

    monkeypatch.setattr(PartitionedData, "get", spy)
    _run(ctx, _opt(selection={"min_relative_improvement": 10.0}), "spy")
    assert "recent_diagnostic" not in calls and set(calls) == {"baseline_eval"}


def test_no_qualifying_candidate_preserves_holdout(ctx):
    prep, run = _run(ctx, _opt(selection={"min_relative_improvement": 10.0}), "none")
    assert run.selection_record["metrics"]["selected_experiment"] is None
    assert {e["selection"]["decision"] for e in run.experiment_log["experiments"]} == {"rejected"}
    assert run.final_verification["metrics"]["outcome"] == "no_qualifying_candidate"
    assert run.final_verification["holdout"]["accessed"] is False and not prep.partitions.holdout_accessed
    assert not (run.output_dir / "holdout_predictions.csv").exists()
    assert len(run.experiment_log["experiments"]) == 4  # unsuccessful experiments are preserved


def test_failed_experiment_is_recorded_not_hidden(ctx):
    raw = json.loads(_opt().model_dump_json())
    raw["experiments"][1]["feature_exclusions"] = ["not_a_feature"]
    prep, run = _run(ctx, OptimizationConfig.model_validate(raw), "failed")
    failed = next(e for e in run.experiment_log["experiments"] if e["experiment_id"] == "e_drop")
    assert failed["status"] == "training_failed" and "not_a_feature" in failed["error"]
    assert failed["selection"]["decision"] == "rejected"


# Holdout protection and integrity --------------------------------------------------------------
def test_holdout_contamination_stops_verification(ctx):
    prep = _prepared(ctx["cfg"])
    prep.partitions.release_holdout_for_final_verification(stage="final_verification", reason="earlier misuse")
    with pytest.raises(HoldoutContaminationError):
        _run(ctx, _opt(), "contaminated", prepared=prep)
    record = copy.deepcopy(ctx["record"])
    record["run_record"]["holdout_accessed"] = True
    with pytest.raises((HoldoutContaminationError, OptimizationError)):
        _run(ctx, _opt(), "contaminated2", record=record)


def test_finalized_run_cannot_be_rerun_or_modified_in_place(selected_run, ctx):
    _, run = selected_run
    with pytest.raises(ExperimentFinalizedError):
        run_optimization(
            _prepared(ctx["cfg"]), baseline_config=ctx["cfg"], baseline_config_hash=config_hash(ctx["cfg"]),
            optimization_config=_opt(selection={"min_relative_improvement": 0.5}),  # post-holdout change attempt
            diagnostic_records=ctx["diag"], expected_diagnostic_run_id="toy_drift-d1", baseline_record=ctx["record"],
            registry=build_default_registry(), baseline_models_dir=ctx["mdir"],
            candidate_models_dir=ctx["root"] / "cand_sel", output_dir=run.output_dir, protected_files=ctx["protected"])


def test_candidate_artifacts_are_immutable(ctx, selected_run):
    with pytest.raises(core_bridge.ArtifactExistsError):
        run_optimization(
            _prepared(ctx["cfg"]), baseline_config=ctx["cfg"], baseline_config_hash=config_hash(ctx["cfg"]),
            optimization_config=_opt(), diagnostic_records=ctx["diag"], expected_diagnostic_run_id="toy_drift-d1",
            baseline_record=ctx["record"], registry=build_default_registry(), baseline_models_dir=ctx["mdir"],
            candidate_models_dir=ctx["root"] / "cand_sel", output_dir=ctx["root"] / "out_other",
            protected_files=ctx["protected"])


def test_baseline_integrity_verified(selected_run, ctx):
    _, run = selected_run
    integ = run.final_verification["integrity"]
    assert integ["protected_sha256_before"] == integ["protected_sha256_after"] and integ["unchanged"]
    assert integ["baseline_artifact_digests_before"] == integ["baseline_artifact_digests_after"]


def test_mismatched_diagnostics_rejected(ctx):
    diag = copy.deepcopy(ctx["diag"])
    diag["diagnostic_summary"]["identity"]["data_fingerprint"] = "0" * 64
    with pytest.raises(OptimizationError):
        _run(ctx, _opt(), "baddiag", diag=diag)


def test_reproducible_into_separate_directories(ctx, selected_run):
    _, a = selected_run
    _, b = _run(ctx, _opt(), "repeat")
    for x, y in ((a.experiment_log, b.experiment_log), (a.selection_record, b.selection_record),
                 (a.final_verification, b.final_verification)):
        assert compare_records(x, y, 1e-9) == []
    pa = pd.read_csv(a.output_dir / "development_predictions.csv")
    pb = pd.read_csv(b.output_dir / "development_predictions.csv")
    pd.testing.assert_frame_equal(pa, pb)


# Helpers ------------------------------------------------------------------------------------------
def test_recency_weights_and_comparisons():
    w = recency_weights(pd.Series(pd.to_datetime(["2024-01-01", "2024-01-31", "2024-03-01"])), 30)
    assert w.mean() == pytest.approx(1.0) and w[2] > w[1] > w[0]
    assert w[2] / w[1] == pytest.approx(2 ** (30 / 30), rel=1e-6)
    from src.app.services.forecasting_domain.contracts import MetricSet

    cmp_ = compare_metrics(MetricSet(mae=10, rmse=12, bias=-1), MetricSet(mae=9, rmse=13, bias=0.5), min_denominator=1e-9)
    assert cmp_["mae"]["improvement_pct"] == pytest.approx(10.0)  # 100*(10-9)/10
    assert cmp_["rmse"]["improvement_pct"] == pytest.approx(-100 / 12)
    assert cmp_["abs_bias"]["improvement_pct"] == pytest.approx(50.0)
    zero = compare_metrics(MetricSet(mae=0, rmse=0, bias=0), MetricSet(mae=1, rmse=1, bias=0), min_denominator=1e-9)
    assert zero["mae"]["improvement_pct"] is None and zero["mae"]["relative_difference"] is None
    cfg = _opt()
    assert classify_verification(cmp_, cfg, "mae") == "verified_improvement"
    assert classify_verification({"mae": {"improvement_pct": -3.0}}, cfg, "mae") == "regression"
    assert classify_verification({"mae": {"improvement_pct": 0.1}}, cfg, "mae") == "no_verified_improvement"
    assert classify_verification(zero, cfg, "mae") == "inconclusive"
    assert classify_verification(None, cfg, "mae") == "inconclusive"


def test_holdout_still_guarded_outside_final_verification(selected_run):
    from src.app.services.forecasting_domain.evaluation import forecast_partition
    from src.app.services.forecasting_domain.inference import PredictionIntegrityError

    prep, _ = selected_run
    with pytest.raises(HoldoutAccessError):
        prep.partitions.get("recent_holdout")
    hold = prep.partitions.release_holdout_for_final_verification(stage="final_verification", reason="test")
    with pytest.raises(PredictionIntegrityError):
        forecast_partition([], hold, spec=prep.spec, partition="recent_holdout", postprocessing="none",
                           stage="optimization")
    assert np.isfinite(len(hold))
