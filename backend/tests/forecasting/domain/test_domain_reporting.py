"""CD5: reporting engine — files, schemas, figure validity, cross-file consistency, read-only behaviour."""
from __future__ import annotations

import hashlib
import json
import shutil

import matplotlib
import matplotlib.image as mpimg
import numpy as np
import pandas as pd
import pytest

from src.app.services.forecasting_domain.config import ReportingConfig, config_hash
from src.app.services.forecasting_domain.evaluation import export_forecast_csv, run_baseline_evaluation
from src.app.services.forecasting_domain.reporting import (
    FIGURES,
    PREDICTION_COLUMNS,
    REPORT_SECTIONS,
    ReportInputError,
    ReportPaths,
    error_metrics,
    generate_report,
    improvement_pct,
    load_report_inputs,
)

from .test_domain_optimization import _opt, _run, ctx  # noqa: F401  (fixtures)
from .test_domain_training_pipeline import _prepared

KEYS = ["entity_id", "ts"]
CFG = ReportingConfig(target_label="units", time_label="day", representative_entity={"entity_id": "E1"},
                      residual_model="hist_gradient_boosting")


def _write_inputs(ctx, run_dir):  # noqa: F811
    root = run_dir.parent
    base_dir, diag_dir = root / "baseline", root / "diag"
    base_dir.mkdir(exist_ok=True)
    diag_dir.mkdir(exist_ok=True)
    ev = run_baseline_evaluation(_prepared(ctx["cfg"]), ctx["cfg"], models_dir=ctx["mdir"],
                                 config_hash=config_hash(ctx["cfg"]))
    (base_dir / "baseline_record.json").write_text(json.dumps(ctx["record"]))
    (base_dir / "model_comparison.json").write_text(json.dumps(ev.comparison.model_dump(mode="json")))
    export_forecast_csv(ev.forecast, base_dir / "predictions_baseline_eval.csv")
    (diag_dir / "diagnostic_summary.json").write_text(json.dumps(ctx["diag"]["diagnostic_summary"]))
    (diag_dir / "drift_metrics.json").write_text(json.dumps(ctx["diag"]["drift_metrics"]))
    return ReportPaths(
        baseline_record=base_dir / "baseline_record.json", baseline_comparison=base_dir / "model_comparison.json",
        baseline_predictions=base_dir / "predictions_baseline_eval.csv",
        diagnostic_summary=diag_dir / "diagnostic_summary.json", drift_metrics=diag_dir / "drift_metrics.json",
        experiment_log=run_dir / "optimization_experiments.json", selection_record=run_dir / "selection_record.json",
        final_verification=run_dir / "final_verification.json",
        development_predictions=run_dir / "development_predictions.csv",
        holdout_predictions=run_dir / "holdout_predictions.csv")


def _generate(paths, out):
    inputs = load_report_inputs(paths, time_column="ts")
    return generate_report(inputs, CFG, output_dir=out, key_columns=KEYS, target="y", time_column="ts",
                           horizon_days=7, commands=["cmd optimize", "cmd report"],
                           environment={"python_version": "3.x", "library_versions": {"numpy": "2.0.0"}})


@pytest.fixture(scope="module")
def report(ctx):  # noqa: F811
    _, run = _run(ctx, _opt(), "report_sel")
    paths = _write_inputs(ctx, run.output_dir)
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(ctx["root"].rglob("*.joblib"))}
    written = _generate(paths, run.output_dir)
    after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(ctx["root"].rglob("*.joblib"))}
    return {"run": run, "paths": paths, "written": written, "before": before, "after": after}


def test_all_deliverables_exist(report):
    out = report["run"].output_dir
    for name in ("metrics.json", "predictions.csv", "report.md", "optimization_experiments.json",
                 "selection_record.json", "final_verification.json", *FIGURES.values()):
        assert (out / name).is_file() and (out / name).stat().st_size > 0, name


def test_figures_are_valid_pngs_rendered_headless(report):
    assert matplotlib.get_backend().lower() == "agg"
    for rel in FIGURES.values():
        path = report["run"].output_dir / rel
        assert path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        img = mpimg.imread(path)
        assert img.ndim == 3 and img.shape[0] > 300 and img.shape[1] > 600 and img.std() > 0


def test_predictions_csv_schema_order_and_alignment(report):
    out = report["run"].output_dir
    pred = pd.read_csv(out / "predictions.csv")
    assert list(pred.columns) == [*PREDICTION_COLUMNS[:3], *KEYS, *PREDICTION_COLUMNS[3:]]
    dev = pd.read_csv(out / "development_predictions.csv")
    rows = pred[pred["partition"] == "baseline_eval"]
    assert list(rows["row_order"]) == list(dev["row_order"])
    assert np.allclose(rows["actual"], dev["y"]) and np.allclose(rows["baseline_prediction"], dev["hist_gradient_boosting__pred"])
    assert np.allclose(rows["baseline_residual"], rows["baseline_prediction"] - rows["actual"], atol=1e-5)
    assert set(pred["partition"]) <= {"baseline_eval", "recent_holdout"}
    assert pred["run_id"].unique().tolist() == ["toy_opt-o1"]


def test_metrics_json_consistent_with_records_and_predictions(report):
    out = report["run"].output_dir
    m = json.loads((out / "metrics.json").read_text())
    fin = json.loads((out / "final_verification.json").read_text())
    assert m["verification_classification"] == fin["metrics"]["outcome"]
    assert m["baseline_model"] == "hist_gradient_boosting@t1"
    assert all(m["consistency_checks"]["metrics_match_predictions"].values())
    pred = pd.read_csv(out / "predictions.csv")
    dev = pred[pred["partition"] == "baseline_eval"]
    assert error_metrics(dev["actual"], dev["baseline_prediction"])["mae"] == pytest.approx(
        m["development"]["baseline"]["mae"], abs=1e-5)
    assert m["final_holdout"]["accessed"]
    if m["final_holdout"]["accessed"]:
        hold = pred[pred["partition"] == "recent_holdout"]
        assert error_metrics(hold["actual"], hold["optimized_prediction"])["mae"] == pytest.approx(
            m["final_holdout"]["candidate"]["mae"], abs=1e-5)


def test_markdown_has_required_sections_and_real_numbers(report):
    out = report["run"].output_dir
    md = (out / "report.md").read_text()
    for section in REPORT_SECTIONS:
        assert f"## {section}" in md
    m = json.loads((out / "metrics.json").read_text())
    assert f"{m['development']['baseline']['mae']:.3f}" in md
    assert m["verification_classification"] in md


def test_reporting_is_read_only_and_deterministic(report):
    assert report["before"] == report["after"]
    out = report["run"].output_dir
    first = {n: (out / n).read_text() for n in ("metrics.json", "predictions.csv", "report.md")}
    _generate(report["paths"], out)
    assert {n: (out / n).read_text() for n in first} == first


def test_missing_inputs_and_invalid_paths_raise_actionable_errors(report, tmp_path):
    paths = report["paths"]
    broken = ReportPaths(**{**paths.__dict__, "drift_metrics": tmp_path / "missing.json"})
    with pytest.raises(ReportInputError, match="missing"):
        load_report_inputs(broken, time_column="ts")
    empty = tmp_path / "empty.csv"
    empty.write_text("row_order,entity_id,ts,y\n")
    with pytest.raises(ReportInputError, match="no rows"):
        load_report_inputs(ReportPaths(**{**paths.__dict__, "development_predictions": empty}), time_column="ts")
    inputs = load_report_inputs(paths, time_column="ts")
    with pytest.raises(ReportInputError):
        generate_report(inputs, CFG, output_dir=tmp_path / "nope", key_columns=KEYS, target="y", time_column="ts",
                        horizon_days=7, commands=[], environment={})


def test_inconsistent_stored_metrics_are_detected(report, tmp_path):
    out = tmp_path / "run"
    shutil.copytree(report["run"].output_dir, out)
    log = json.loads((out / "optimization_experiments.json").read_text())
    log["baseline_development_metrics"]["mae"] += 1.0
    (out / "optimization_experiments.json").write_text(json.dumps(log))
    paths = ReportPaths(**{**report["paths"].__dict__, "experiment_log": out / "optimization_experiments.json",
                           "selection_record": out / "selection_record.json",
                           "final_verification": out / "final_verification.json",
                           "development_predictions": out / "development_predictions.csv",
                           "holdout_predictions": out / "holdout_predictions.csv"})
    with pytest.raises(ValueError, match="disagree"):
        _generate(paths, out)


def test_metric_edge_cases():
    with pytest.raises(ValueError):
        error_metrics(np.array([]), np.array([]))
    with pytest.raises(ValueError):
        error_metrics(np.array([1.0, 2.0]), np.array([1.0, np.nan]))
    assert improvement_pct(0.0, 1.0) is None
    assert improvement_pct(10.0, 8.0) == pytest.approx(20.0)
    assert improvement_pct(10.0, 12.0) == pytest.approx(-20.0)


def test_no_candidate_report(ctx, tmp_path):  # noqa: F811
    _, run = _run(ctx, _opt(selection={"min_relative_improvement": 10.0}), "report_none")
    paths = _write_inputs(ctx, run.output_dir)
    _generate(paths, run.output_dir)
    pred = pd.read_csv(run.output_dir / "predictions.csv")
    assert set(pred["partition"]) == {"baseline_eval"} and pred["optimized_prediction"].isna().all()
    md = (run.output_dir / "report.md").read_text()
    assert "no_qualifying_candidate" in md and "holdout was not accessed" in md
