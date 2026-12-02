"""CD6 integration: the full lifecycle on a small deterministic retail dataset, through the real CLI stages.

generate → train → evaluate → drift → optimize → report, in a temporary namespace with its own
configs, data, artifact versions and results. The committed baseline, diagnostics and optimization
results are never touched. Includes failure-handling checks for the CLI.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import matplotlib.image as mpimg
import numpy as np
import pandas as pd
import pytest

from src.app.services.forecasting_domain.reporting import FIGURES, PREDICTION_COLUMNS, REPORT_SECTIONS, error_metrics
from src.app.services.forecasting_retail import run as cli

from ..conftest import BASELINE_CONFIG, REPO_ROOT

STAGES = ("generate", "train", "evaluate", "drift", "optimize", "report")


def _small_configs(root: Path) -> dict[str, Path]:
    base = json.loads(BASELINE_CONFIG.read_text())
    base["experiment_id"] = "lifecycle_small"
    base["partitions"] = {"gap_days": 7, "baseline_eval_days": 56, "recent_diagnostic_days": 42,
                          "recent_holdout_days": 42, "min_train_days": 200}
    base["artifacts"] = {"models_dir": str(root / "models"), "results_dir": str(root / "results")}
    base["models"] = [
        {"name": "random_forest", "label": "random_forest", "seed": 42, "artifact_version": "small-v1",
         "params": {"n_estimators": 20, "max_depth": 8, "min_samples_leaf": 5}},
        {"name": "hist_gradient_boosting", "label": "hist_gradient_boosting", "seed": 42,
         "artifact_version": "small-v1", "params": {"max_iter": 15, "learning_rate": 0.05}},
        {"name": "ridge", "label": "ridge", "seed": 42, "artifact_version": "small-v1", "params": {"alpha": 1.0}},
    ]
    gen = base["implementation"]["params"]["generator"]
    gen.update(start_date="2023-01-01", end_date="2024-12-31", n_stores=3, n_products=4)
    gen["shift"]["start_date"] = "2024-10-02"  # first day of recent_diagnostic for this layout
    base["implementation"]["params"]["dataset_name"] = "retail_small"
    paths = {"baseline": root / "baseline.json", "drift": root / "drift.json", "optimization": root / "optimization.json"}
    paths["baseline"].write_text(json.dumps(base))
    drift = json.loads((REPO_ROOT / "domains/forecasting/configs/retail/drift.json").read_text())
    drift.update(baseline_config=str(paths["baseline"]), baseline_version="small-v1", diagnostic_id="small_drift")
    paths["drift"].write_text(json.dumps(drift))
    hgb = base["models"][1]["params"]
    opt = {
        "optimization_id": "small_opt", "optimization_version": "small-o1", "baseline_config": str(paths["baseline"]),
        "baseline_version": "small-v1", "baseline_model": "hist_gradient_boosting",
        "diagnostic_config": str(paths["drift"]), "models_dir": str(root / "candidates"),
        "selection": {"min_relative_improvement": 0.0, "max_rmse_relative_increase": 1.0},
        "reporting": {"target_label": "Units sold", "time_label": "Date",
                      "representative_entity": {"store_id": "S01", "product_id": "P001"}},
        "experiments": [{
            "experiment_id": "more_iterations",
            "hypothesis": {
                "hypothesis_id": "S1", "baseline_model": "hist_gradient_boosting",
                "observed_problem": "the small baseline uses deliberately few boosting iterations",
                "supporting_evidence": [{"source": "diagnostic_summary", "op": ">", "value": 0,
                                         "pointer": "/metrics/performance/hist_gradient_boosting/mae/0"}],
                "proposed_modification": "increase max_iter from 15 to 120, nothing else",
                "declared_changes": ["params"], "success_threshold": 0.0},
            "model": {"name": "hist_gradient_boosting", "seed": 42, "artifact_version": "small-o1",
                      "params": {**hgb, "max_iter": 120}}}],
    }
    paths["optimization"].write_text(json.dumps(opt))
    return paths


def _hashes(root: Path, *subdirs: str) -> dict[str, str]:
    out = {}
    for sub in subdirs:
        for p in sorted((root / sub).rglob("*")):
            if p.is_file():
                out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


@pytest.fixture(scope="module")
def lifecycle(tmp_path_factory):
    root = tmp_path_factory.mktemp("lifecycle")
    cfg = _small_configs(root)
    committed_before = _hashes(REPO_ROOT / "domains/forecasting", "results")
    out = {}
    data = ["--data-dir", str(root / "data")]
    for stage in STAGES:
        config = cfg["baseline"] if stage in ("generate", "train", "evaluate") else (
            cfg["drift"] if stage == "drift" else cfg["optimization"])
        argv = ["--config", str(config), "--stage", stage]
        argv += ["--output-dir", str(root / "data")] if stage == "generate" else (data if stage != "report" else [])
        if stage == "optimize":
            protected_before = _hashes(root, "models", "results/lifecycle_small/small-v1",
                                       "results/lifecycle_small/diagnostics")
        out[stage] = argv
        assert cli.main(argv) == 0, stage
    protected_after = _hashes(root, "models", "results/lifecycle_small/small-v1", "results/lifecycle_small/diagnostics")
    return {"root": root, "cfg": cfg, "protected_before": protected_before, "protected_after": protected_after,
            "committed_before": committed_before,
            "committed_after": _hashes(REPO_ROOT / "domains/forecasting", "results"),
            "opt_dir": root / "results/lifecycle_small/optimization/small_opt-small-o1"}


def _j(p: Path):
    return json.loads(p.read_text())


def test_every_stage_produced_its_records(lifecycle):
    r = lifecycle["root"]
    assert (r / "data/retail_data.csv").is_file() and (r / "data/manifest.json").is_file()
    for m in ("random_forest", "hist_gradient_boosting", "ridge"):
        assert (r / f"models/{m}/small-v1/model.joblib").is_file()
    base = r / "results/lifecycle_small/small-v1"
    assert {p.name for p in base.iterdir()} >= {"training_record.json", "baseline_record.json",
                                                 "model_comparison.json", "predictions_baseline_eval.csv"}
    diag = r / "results/lifecycle_small/diagnostics/small_drift-drift-v1"
    assert {p.name for p in diag.iterdir()} == {"diagnostic_summary.json", "drift_metrics.json", "feature_drift.json",
                                                 "diagnostic_summary.md"}
    assert (r / "candidates/more_iterations/small-o1/model.joblib").is_file()


def test_dataset_partitions_and_training_are_consistent(lifecycle):
    manifest = _j(lifecycle["root"] / "data/manifest.json")
    assert manifest["rows"] == 3 * 4 * 731 and manifest["entities"] == 12
    parts = {p["partition"]: p for p in manifest["partitions"]}
    assert parts["recent_diagnostic"]["start"] == "2024-10-02" and parts["recent_holdout"]["end"] == "2024-12-31"
    tr = _j(lifecycle["root"] / "results/lifecycle_small/small-v1/training_record.json")
    assert tr["training_rows"]["fitted_rows"] == tr["training_rows"]["partition_rows"] - 12 * 97
    assert tr["holdout_accessed"] is False


def test_baseline_and_diagnostics_preserved_through_optimize_and_report(lifecycle):
    assert lifecycle["protected_before"] == lifecycle["protected_after"]
    assert lifecycle["committed_before"] == lifecycle["committed_after"]  # repository results untouched


def test_optimization_freeze_and_verification(lifecycle):
    d = lifecycle["opt_dir"]
    sel, fin = _j(d / "selection_record.json"), _j(d / "final_verification.json")
    assert sel["holdout_accessed_before_freeze"] is False
    assert fin["selection_record_sha256"] == hashlib.sha256((d / "selection_record.json").read_bytes()).hexdigest()
    assert fin["metrics"]["outcome"] in {"verified_improvement", "no_verified_improvement", "regression",
                                         "no_qualifying_candidate"}
    # The deterministic small scenario qualifies its candidate, so the frozen holdout branch is exercised.
    assert sel["metrics"]["selected_experiment"] == "more_iterations"
    assert fin["holdout"]["accessed"] and len(fin["holdout"]["access_log"]) == 1
    assert fin["holdout"]["window"]["start"] == "2024-11-20"
    assert fin["run_record"]["stage"] == "final_verification" and fin["run_record"]["holdout_accessed"] is True
    imp = fin["holdout"]["comparison"]["mae"]["improvement_pct"]
    expected = ("verified_improvement" if imp >= 0.5 else "regression" if imp <= -0.5 else "no_verified_improvement")
    assert fin["metrics"]["outcome"] == expected  # classification follows the recorded sign convention
    pred = pd.read_csv(d / "predictions.csv")
    hold = pred[pred["partition"] == "recent_holdout"]
    assert len(hold) == 12 * 42 and hold["optimized_prediction"].notna().all()


def test_report_outputs_are_complete_and_consistent(lifecycle):
    d = lifecycle["opt_dir"]
    pred = pd.read_csv(d / "predictions.csv")
    assert list(pred.columns) == [*PREDICTION_COLUMNS[:3], "store_id", "product_id", "date", *PREDICTION_COLUMNS[3:]]
    metrics = _j(d / "metrics.json")
    for part, key in (("baseline_eval", "development"), ("recent_holdout", "final_holdout")):
        rows = pred[pred["partition"] == part]
        if rows.empty:
            continue
        stored = metrics[key]["baseline"]
        got = error_metrics(rows["actual"].to_numpy(), rows["baseline_prediction"].to_numpy())
        assert got["mae"] == pytest.approx(stored["mae"], abs=1e-5)
        assert np.isfinite(rows["baseline_prediction"]).all() and pd.to_datetime(rows["date"]).notna().all()
    md = (d / "report.md").read_text()
    assert all(f"## {s}" in md for s in REPORT_SECTIONS) and metrics["verification_classification"] in md
    for rel in FIGURES.values():
        img = mpimg.imread(d / rel)
        assert img.shape[0] > 300 and img.std() > 0


# Failure handling ----------------------------------------------------------------------------------
def _fail(argv, capsys):
    code = cli.main(argv)
    err = json.loads(capsys.readouterr().err)
    assert code == 2
    return err


def test_cli_failures_are_explicit(lifecycle, tmp_path, capsys):
    cfg, r = lifecycle["cfg"], lifecycle["root"]
    assert _fail(["--config", str(tmp_path / "missing.json"), "--stage", "train"], capsys)["error"] == "ConfigError"
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**_j(cfg["baseline"]), "task": {"horizon_days": 0}}))
    assert _fail(["--config", str(bad), "--stage", "train"], capsys)["error"] == "ConfigError"
    err = _fail(["--config", str(cfg["baseline"]), "--stage", "train", "--data-dir", str(r / "data")], capsys)
    assert err["error"] == "ArtifactExistsError"  # baseline versions cannot be overwritten
    err = _fail(["--config", str(cfg["optimization"]), "--stage", "optimize", "--data-dir", str(r / "data"),
                 "--results-dir", str(tmp_path)], capsys)
    assert err["error"] == "FileNotFoundError" and "not rebuilt" in err["message"]  # missing CD3/CD4 references
    err = _fail(["--config", str(cfg["optimization"]), "--stage", "optimize", "--data-dir", str(r / "data")], capsys)
    assert err["error"] == "ExperimentFinalizedError"


def test_corrupt_records_are_rejected(lifecycle, tmp_path, capsys):
    import shutil

    work = tmp_path / "results"
    shutil.copytree(lifecycle["root"] / "results", work)
    opt_dir = work / "lifecycle_small/optimization/small_opt-small-o1"
    (opt_dir / "selection_record.json").write_text("{ not json")
    err = _fail(["--config", str(lifecycle["cfg"]["optimization"]), "--stage", "report", "--results-dir", str(work)],
                capsys)
    assert err["error"] == "ReportInputError" and "unreadable" in err["message"]
    (work / "lifecycle_small/small-v1/baseline_record.json").write_text("{}")
    err = _fail(["--config", str(lifecycle["cfg"]["optimization"]), "--stage", "report", "--results-dir", str(work)],
                capsys)
    assert err["error"] == "OptimizationError"  # protected files differ from those the optimization verified
