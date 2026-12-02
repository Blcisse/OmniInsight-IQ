"""CD5 end-to-end: optimize + report on the retail scenario, reproducing the committed results.

The chain baseline (CD3) → drift (CD4) → optimize/report (CD5) is rebuilt in temporary
directories; nothing in the repository is written.
"""
from __future__ import annotations

import hashlib
import json

import matplotlib.image as mpimg
import pandas as pd
import pytest

from src.app.services.forecasting_domain.records import compare_records
from src.app.services.forecasting_domain.reporting import FIGURES, REPORT_SECTIONS
from src.app.services.forecasting_retail import run as cli

from ..conftest import REPO_ROOT

CONFIGS = REPO_ROOT / "domains" / "forecasting" / "configs" / "retail"
OPT_CONFIG = CONFIGS / "optimization" / "hgb_drift_response.json"
COMMITTED = REPO_ROOT / "domains" / "forecasting" / "results" / "retail_baseline" / "optimization" / "retail_hgb_drift_response-opt-v1"


def _hashes(paths):
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}


@pytest.fixture(scope="module")
def cd5(baseline_run, tmp_path_factory):
    b = baseline_run
    cli.run_drift(CONFIGS / "drift.json", models_dir=b["models_dir"], results_dir=b["results_dir"], data_dir=b["data_dir"])
    protected = [p for p in b["models_dir"].rglob("*") if p.is_file()]
    protected += [p for p in (b["results_dir"] / "retail_baseline").rglob("*") if p.is_file()]
    before = _hashes(protected)
    cand = tmp_path_factory.mktemp("candidates")
    opt = cli.run_optimize(OPT_CONFIG, models_dir=b["models_dir"], results_dir=b["results_dir"], data_dir=b["data_dir"],
                           candidate_models_dir=cand)
    rep = cli.run_report(OPT_CONFIG, models_dir=b["models_dir"], results_dir=b["results_dir"], candidate_models_dir=cand)
    after = _hashes(protected)
    return {"opt": opt, "report": rep, "out": b["results_dir"] / "retail_baseline" / "optimization" /
            "retail_hgb_drift_response-opt-v1", "before": before, "after": after, "cand": cand, "b": b}


def _j(path):
    return json.loads(path.read_text())


def test_optimization_runs_and_preserves_every_protected_file(cd5):
    assert cd5["before"] == cd5["after"] and len(cd5["before"]) >= 15
    assert cd5["opt"]["baseline_integrity_unchanged"] is True


def test_reproduces_committed_experiments_selection_and_verification(cd5):
    assert COMMITTED.is_dir(), "committed CD5 results are missing"
    for name in ("optimization_experiments.json", "selection_record.json", "final_verification.json"):
        assert compare_records(_j(COMMITTED / name), _j(cd5["out"] / name), 1e-9) == [], name
    pd.testing.assert_frame_equal(pd.read_csv(COMMITTED / "development_predictions.csv"),
                                  pd.read_csv(cd5["out"] / "development_predictions.csv"))


def test_all_experiments_recorded_with_traceable_hypotheses(cd5):
    log = _j(cd5["out"] / "optimization_experiments.json")
    assert [e["experiment_id"] for e in log["experiments"]] == [
        "h1_poisson_loss", "h2_relative_price_inputs", "h3_recency_weighting"]
    for e in log["experiments"]:
        assert e["status"] == "evaluated" and e["candidate_artifact"]["version"] == "opt-v1"
        assert all(ev["satisfied"] for ev in e["evidence_verification"])
        assert set(e["modified_variables"]) == set(e["hypothesis"]["declared_changes"])
        assert e["controls"]["training_rows"] == 156_400 and e["controls"]["training_window"]["name"] == "train"
        assert e["selection"]["decision"] in {"selected", "qualified_not_selected", "rejected"}
        assert e["selection"]["reasons"]


def test_selection_and_holdout_follow_the_predefined_rules(cd5):
    sel, fin = _j(cd5["out"] / "selection_record.json"), _j(cd5["out"] / "final_verification.json")
    chosen = sel["metrics"]["selected_experiment"]
    assert sel["holdout_accessed_before_freeze"] is False
    assert fin["metrics"]["selected_experiment"] == chosen
    if chosen is None:
        assert fin["metrics"]["outcome"] == "no_qualifying_candidate"
        assert fin["holdout"]["accessed"] is False and not (cd5["out"] / "holdout_predictions.csv").exists()
    else:
        assert fin["holdout"]["accessed"] is True and fin["run_record"]["holdout_accessed"] is True
        assert fin["metrics"]["outcome"] in {"verified_improvement", "no_verified_improvement", "regression"}


def test_report_deliverables_match_committed_and_are_valid(cd5):
    out = cd5["out"]
    for name in ("metrics.json", "predictions.csv", "report.md"):
        assert (out / name).read_text() == (COMMITTED / name).read_text(), name
    for rel in FIGURES.values():
        img = mpimg.imread(out / rel)
        assert img.shape[0] > 300 and img.std() > 0
        assert (COMMITTED / rel).is_file()
    md = (out / "report.md").read_text()
    assert all(f"## {s}" in md for s in REPORT_SECTIONS)


def test_reporting_requires_optimization_results(cd5, tmp_path, capsys):
    b = cd5["b"]
    code = cli.main(["--config", str(OPT_CONFIG), "--stage", "report", "--models-dir", str(b["models_dir"]),
                     "--results-dir", str(b["results_dir"]), "--output-dir", str(tmp_path)])
    err = json.loads(capsys.readouterr().err)
    assert code == 2 and err["error"] == "ReportInputError" and "optimize" in err["message"]


def test_finalized_optimization_cannot_rerun_in_place(cd5, capsys):
    b = cd5["b"]
    code = cli.main(["--config", str(OPT_CONFIG), "--stage", "optimize", "--models-dir", str(b["models_dir"]),
                     "--results-dir", str(b["results_dir"]), "--data-dir", str(b["data_dir"]),
                     "--candidate-models-dir", str(cd5["cand"])])
    err = json.loads(capsys.readouterr().err)
    assert code == 2 and err["error"] == "ExperimentFinalizedError"
