"""CD3 end-to-end: the full retail baseline experiment, re-run and checked against the committed baseline.

Runs generate → train → evaluate with the committed configuration into temporary
directories (~30 s), then verifies it reproduces the committed baseline record.
"""
from __future__ import annotations

import json
import shutil

import numpy as np
import pandas as pd
import pytest

from src.app.services.forecasting_domain import core_bridge
from src.app.services.forecasting_domain.evaluation import forecast_metrics
from src.app.services.forecasting_domain.inference import forecast_pinned
from src.app.services.forecasting_domain.records import compare_records
from src.app.services.forecasting_retail import run as cli
from src.app.services.forecasting_retail.scenarios import DatasetIntegrityError

from ..conftest import BASELINE_CONFIG, REPO_ROOT

COMMITTED = REPO_ROOT / "domains" / "forecasting" / "results" / "retail_baseline" / "baseline-v1"
LABELS = ["random_forest", "hist_gradient_boosting", "ridge"]


@pytest.fixture(scope="module")
def e2e(tmp_path_factory, scenario):
    root = tmp_path_factory.mktemp("cd3")
    data_dir, models_dir, results_dir = root / "data", root / "models", root / "results"
    cli.run_generate(scenario, data_dir)
    train = cli.run_train(scenario, models_dir=models_dir, results_dir=results_dir, data_dir=data_dir)
    evaluate = cli.run_evaluate(scenario, models_dir=models_dir, results_dir=results_dir, data_dir=data_dir)
    out = results_dir / "retail_baseline" / "baseline-v1"
    return {"root": root, "data_dir": data_dir, "models_dir": models_dir, "out": out,
            "train": train, "evaluate": evaluate}


def _json(path):
    return json.loads(path.read_text())


def test_three_models_trained_on_identical_train_rows(e2e):
    t = e2e["train"]
    assert t["artifacts"] == [f"{m}@baseline-v1" for m in LABELS]
    assert t["training_rows"] == {"partition_rows": 175_800, "fitted_rows": 156_400, "excluded_warmup_rows": 19_400,
                                  "fit_window": {"name": "train", "start": "2023-01-01", "end": "2025-05-28"}}
    assert t["holdout_accessed"] is False and t["training_record_status"] == "written"
    meta = [core_bridge.read_artifact_metadata(e2e["models_dir"], core_bridge.ArtifactRef(name=m, version="baseline-v1"))
            for m in LABELS]
    assert len({tuple(m["feature_names"]) for m in meta}) == 1 and len(meta[0]["feature_names"]) == 34
    assert {m["n_train_rows"] for m in meta} == {156_400}
    assert {m["categorical_features"] == ["store_id_code", "product_id_code", "category_code"] for m in meta} == {True}


def test_evaluation_on_baseline_eval_only(e2e):
    ev = e2e["evaluate"]
    checks = ev["integrity_checks"]
    assert checks["observations"] == 16_800 and checks["all_predictions_finite"]
    assert checks["predictions_per_model"] == {m: 16_800 for m in LABELS}
    assert checks["eval_rows_with_missing_features"] == 0 and checks["artifacts_unmodified"]
    assert checks["holdout_accessed"] is False and checks["partitions_evaluated"] == ["train", "baseline_eval"]
    preds = pd.read_csv(e2e["out"] / cli.PREDICTIONS_CSV, parse_dates=["date"])
    assert preds["date"].min() == pd.Timestamp("2025-06-05") and preds["date"].max() == pd.Timestamp("2025-08-27")
    assert list(preds["row_order"]) == list(range(16_800))
    assert not preds.duplicated(["store_id", "product_id", "date"]).any()


def test_reproduces_the_committed_baseline(e2e):
    assert COMMITTED.is_dir(), "committed baseline results are missing"
    for name in (cli.TRAINING_RECORD, cli.BASELINE_RECORD):
        assert compare_records(_json(COMMITTED / name), _json(e2e["out"] / name), 1e-9) == []
    fresh = pd.read_csv(e2e["out"] / cli.PREDICTIONS_CSV)
    committed = pd.read_csv(COMMITTED / cli.PREDICTIONS_CSV)
    pd.testing.assert_frame_equal(fresh, committed, check_exact=False, atol=1e-6, rtol=0)
    assert _json(COMMITTED / cli.COMPARISON_JSON)["selected_model"] == e2e["evaluate"]["selected_model"]


def test_committed_metrics_match_committed_predictions():
    record = _json(COMMITTED / cli.BASELINE_RECORD)
    preds = pd.read_csv(COMMITTED / cli.PREDICTIONS_CSV)
    for label in LABELS:
        m = forecast_metrics(preds["units_sold"], preds[f"{label}__pred"])
        stored = record["metrics"]["baseline_eval"][label]
        assert m.mae == pytest.approx(stored["mae"], abs=1e-5)
        assert m.rmse == pytest.approx(stored["rmse"], abs=1e-5)
        assert m.bias == pytest.approx(stored["bias"], abs=1e-5)
        assert (preds[f"{label}__pred"] >= 0).all()
        assert np.allclose(np.clip(preds[f"{label}__raw"], 0, None), preds[f"{label}__pred"], atol=1e-6)
    ranking = [r["model_label"] for r in record["comparison"]["rows"]]
    maes = [record["metrics"]["baseline_eval"][m]["mae"] for m in ranking]
    assert maes == sorted(maes) and record["metrics"]["selected_model"] == ranking[0]


def test_reevaluation_verifies_without_rewriting(e2e, scenario):
    before = {p.name: p.read_bytes() for p in e2e["out"].iterdir()}
    again = cli.run_evaluate(scenario, models_dir=e2e["models_dir"], results_dir=e2e["out"].parents[1],
                             data_dir=e2e["data_dir"])
    assert again["baseline_record_status"] == "verified"
    assert {p.name: p.read_bytes() for p in e2e["out"].iterdir()} == before


def test_retraining_same_version_is_refused(e2e, capsys):
    code = cli.main(["--config", str(BASELINE_CONFIG), "--stage", "train", "--models-dir", str(e2e["models_dir"]),
                     "--results-dir", str(e2e["out"].parents[1]), "--data-dir", str(e2e["data_dir"])])
    err = json.loads(capsys.readouterr().err)
    assert code == 2 and err["error"] == "ArtifactExistsError"


def test_pinned_inference_is_repeatable_and_non_mutating(e2e, prepared):
    ref = core_bridge.ArtifactRef(name="hist_gradient_boosting", version="baseline-v1")
    digest = core_bridge.artifact_digest(e2e["models_dir"], ref)
    frame = prepared.partitions.baseline_eval
    a = forecast_pinned(e2e["models_dir"], ref, frame, key_columns=["store_id", "product_id", "date"])
    b = forecast_pinned(e2e["models_dir"], ref, frame, key_columns=["store_id", "product_id", "date"])
    pd.testing.assert_frame_equal(a, b)
    assert core_bridge.artifact_digest(e2e["models_dir"], ref) == digest


def test_tampered_dataset_is_rejected(e2e, scenario, tmp_path):
    shutil.copy(e2e["data_dir"] / "retail_data.csv", tmp_path / "retail_data.csv")
    df = pd.read_csv(tmp_path / "retail_data.csv")
    df.loc[100, "units_sold"] += 1
    df.to_csv(tmp_path / "retail_data.csv", index=False)
    with pytest.raises(DatasetIntegrityError):
        scenario.load_verified_dataset(tmp_path)
