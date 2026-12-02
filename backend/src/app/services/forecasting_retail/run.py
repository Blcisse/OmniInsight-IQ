"""Retail forecasting command line.

Run from the repository root (config paths are resolved against the repository root):

    PYTHONPATH=backend python -m src.app.services.forecasting_retail.run \\
        --config domains/forecasting/configs/retail/baseline.json --stage {generate,prepare,train,evaluate}
    PYTHONPATH=backend python -m src.app.services.forecasting_retail.run \\
        --config domains/forecasting/configs/retail/drift.json --stage drift

Stages:
    generate  build the seeded synthetic dataset and its manifest
    prepare   validate, partition and featurise (``--data`` for a user CSV)
    train     fit every configured model on ``train``; persist immutable artifact versions
    evaluate  load the pinned artifact versions and evaluate them on ``baseline_eval``
    drift     read-only drift diagnostics (``--config`` is the drift config, e.g. configs/retail/drift.json)
    optimize  controlled experiments, frozen selection, one-time holdout verification (``--config`` = optimization config)
    report    CSV/JSON/Markdown/PNG deliverables from stored results (no training)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from src.app.services.forecasting_domain import core_bridge, records
from src.app.services.forecasting_domain.config import (
    ConfigError,
    capture_environment,
    load_drift_config,
    load_optimization_config,
    resolve_path,
)
from src.app.services.forecasting_domain import optimization as optim
from src.app.services.forecasting_domain import reporting
from src.app.services.forecasting_domain.drift import DriftDiagnosticError, run_drift_diagnostics
from src.app.services.forecasting_domain.data.validation import DatasetValidationError
from src.app.services.forecasting_domain.evaluation import (
    ArtifactProvenanceError,
    comparison_frame,
    export_forecast_csv,
    run_baseline_evaluation,
)
from src.app.services.forecasting_domain.models import build_default_registry
from src.app.services.forecasting_domain.training import run_training

from .dataset import DATA_FILENAME, load_retail_csv, save_generated_dataset, to_validated_retail
from .scenarios import DatasetIntegrityError, RetailScenario, ShiftAlignmentError
from .synthetic import generate_synthetic_retail

EXPECTED_FAILURES = (
    ConfigError,
    FileNotFoundError,
    DatasetValidationError,
    DatasetIntegrityError,
    ShiftAlignmentError,
    ArtifactProvenanceError,
    core_bridge.ArtifactExistsError,
    records.ImmutableRecordError,
    records.RunConfigurationError,
    DriftDiagnosticError,
    optim.OptimizationError,
    reporting.ReportInputError,
)

TRAINING_RECORD = "training_record.json"
BASELINE_RECORD = "baseline_record.json"
COMPARISON_JSON = "model_comparison.json"
COMPARISON_CSV = "model_comparison.csv"
PREDICTIONS_CSV = "predictions_baseline_eval.csv"
DRIFT_SUMMARY = "diagnostic_summary.json"
DRIFT_METRICS = "drift_metrics.json"
FEATURE_DRIFT = "feature_drift.json"
DRIFT_MARKDOWN = "diagnostic_summary.md"


def run_generate(scenario: RetailScenario, output_dir: Path | None = None) -> dict[str, Any]:
    data = generate_synthetic_retail(scenario.params.generator)
    validated = to_validated_retail(
        data.frame, exogenous_known_in_advance=scenario.params.exogenous_known_in_advance, require_complete_panel=True
    )
    prepared = scenario.prepare(validated, synthetic=True)  # verifies partitions + shift alignment
    paths = save_generated_dataset(
        data,
        output_dir or scenario.generated_data_dir,
        validated=validated,
        extra_manifest={
            "experiment_id": scenario.config.experiment_id,
            "config_hash": scenario.config_hash,
            "partitions": prepared.partitions.summary(),
        },
    )
    return {"stage": "generate", "config_hash": scenario.config_hash, "data_path": str(paths.data),
            "manifest_path": str(paths.manifest), **prepared.summary()}


def run_prepare(scenario: RetailScenario, data_path: Path | None = None) -> dict[str, Any]:
    synthetic = data_path is None
    path = data_path or scenario.generated_data_dir / DATA_FILENAME
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found; run --stage generate first or pass --data")
    validated = load_retail_csv(path, exogenous_known_in_advance=scenario.params.exogenous_known_in_advance)
    prepared = scenario.prepare(validated, synthetic=synthetic)
    return {"stage": "prepare", "config_hash": scenario.config_hash, "data_path": str(path),
            "quality_warnings": list(validated.report.warnings), **prepared.summary()}


def _prepared(scenario: RetailScenario, data_dir: Path | None):
    return scenario.prepare(scenario.load_verified_dataset(data_dir), synthetic=True)


def run_train(
    scenario: RetailScenario, *, models_dir: Path | None = None, results_dir: Path | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    cfg = scenario.config
    prepared = _prepared(scenario, data_dir)
    mdir = records.models_dir(cfg, models_dir)
    rdir = records.results_dir(cfg, results_dir)
    run = run_training(prepared, cfg, registry=build_default_registry(), models_dir=mdir,
                       config_hash=scenario.config_hash)
    status = records.write_immutable_record(rdir / TRAINING_RECORD, run.record, tol=cfg.evaluation.float_tolerance)
    return {
        "stage": "train",
        "run_id": run.identity["run_id"],
        "training_record": str(rdir / TRAINING_RECORD),
        "training_record_status": status,
        "models_dir": str(mdir),
        "artifacts": [f"{r.name}@{r.version}" for r in run.artifacts],
        "training_rows": run.record["training_rows"],
        "train_metrics": run.record["metrics"],
        "holdout_accessed": run.record["holdout_accessed"],
    }


def run_evaluate(
    scenario: RetailScenario, *, models_dir: Path | None = None, results_dir: Path | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    cfg = scenario.config
    prepared = _prepared(scenario, data_dir)
    mdir = records.models_dir(cfg, models_dir)
    rdir = records.results_dir(cfg, results_dir)
    ev = run_baseline_evaluation(prepared, cfg, models_dir=mdir, config_hash=scenario.config_hash)
    status = records.write_immutable_record(rdir / BASELINE_RECORD, ev.record, tol=cfg.evaluation.float_tolerance)
    if status == "written":
        (rdir / COMPARISON_JSON).write_text(
            json.dumps(ev.comparison.model_dump(mode="json"), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        comparison_frame(ev.comparison).to_csv(rdir / COMPARISON_CSV, index=False, lineterminator="\n")
        export_forecast_csv(ev.forecast, rdir / PREDICTIONS_CSV)
    return {
        "stage": "evaluate",
        "run_id": ev.identity["run_id"],
        "baseline_record": str(rdir / BASELINE_RECORD),
        "baseline_record_status": status,
        "artifacts": [f"{r.name}@{r.version}" for r in ev.artifacts],
        "comparison": comparison_frame(ev.comparison).to_dict(orient="records"),
        "selected_model": ev.comparison.selected_model,
        "integrity_checks": ev.record["integrity_checks"],
    }


def drift_results_dir(scenario: RetailScenario, diagnostic_run_id: str, override: Path | None = None) -> Path:
    base = override if override is not None else resolve_path(scenario.config.artifacts.results_dir)
    return base / scenario.config.experiment_id / "diagnostics" / diagnostic_run_id


def run_drift(
    drift_config_path: Path, *, models_dir: Path | None = None, results_dir: Path | None = None,
    data_dir: Path | None = None, output_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only drift diagnostics of the pinned baseline (reference vs. recent partition)."""
    dcfg = load_drift_config(drift_config_path)
    scenario = RetailScenario.from_file(resolve_path(dcfg.baseline_config))
    cfg = scenario.config
    baseline_dir = records.results_dir(cfg, results_dir)
    baseline_path = baseline_dir / BASELINE_RECORD
    if not baseline_path.is_file():
        raise FileNotFoundError(f"baseline record {baseline_path} not found; CD3 baseline is required (not rebuilt)")
    protected = sorted(p for p in baseline_dir.iterdir() if p.is_file())
    prepared = _prepared(scenario, data_dir)
    run = run_drift_diagnostics(
        prepared, cfg, dcfg, models_dir=records.models_dir(cfg, models_dir), config_hash=scenario.config_hash,
        baseline_record=json.loads(baseline_path.read_text(encoding="utf-8")), protected_files=protected,
    )
    out_dir = output_dir or drift_results_dir(scenario, run.identity["diagnostic_run_id"], results_dir)
    status = records.write_immutable_record(out_dir / DRIFT_SUMMARY, run.summary, tol=dcfg.float_tolerance)
    if status == "written":
        for name, payload in ((DRIFT_METRICS, run.drift_metrics), (FEATURE_DRIFT, run.feature_drift)):
            (out_dir / name).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        (out_dir / DRIFT_MARKDOWN).write_text(run.markdown, encoding="utf-8")
    return {
        "stage": "drift",
        "diagnostic_run_id": run.identity["diagnostic_run_id"],
        "baseline_run_id": run.identity["baseline_run_id"],
        "results_dir": str(out_dir),
        "diagnostic_summary_status": status,
        "classification": run.summary["metrics"]["classification"],
        "feature_drift_overview": run.summary["feature_drift_overview"],
        "integrity": {k: v for k, v in run.summary["integrity"].items() if not k.endswith(("before", "after"))},
    }


def _optimization_context(opt_path: Path, results_dir: Path | None, models_dir: Path | None):
    ocfg = load_optimization_config(opt_path)
    scenario = RetailScenario.from_file(resolve_path(ocfg.baseline_config))
    dcfg = load_drift_config(resolve_path(ocfg.diagnostic_config))
    if dcfg.baseline_version != ocfg.baseline_version:
        raise ConfigError("diagnostic config and optimization config target different baseline versions")
    cfg = scenario.config
    baseline_dir = records.results_dir(cfg, results_dir)
    diag_run_id = f"{dcfg.diagnostic_id}-{dcfg.diagnostic_version}"
    diag_dir = drift_results_dir(scenario, diag_run_id, results_dir)
    mdir = records.models_dir(cfg, models_dir)
    artifact_files = [p for m in cfg.models for p in sorted((mdir / m.instance_label / m.artifact_version).glob("*"))
                      if p.is_file()]
    for needed in (baseline_dir / BASELINE_RECORD, diag_dir / DRIFT_SUMMARY, diag_dir / DRIFT_METRICS,
                   diag_dir / FEATURE_DRIFT):
        if not needed.is_file():
            raise FileNotFoundError(f"{needed} not found; CD3 baseline and CD4 diagnostics are required (not rebuilt)")
    protected = artifact_files + sorted(p for p in baseline_dir.iterdir() if p.is_file()) + \
        sorted(p for p in diag_dir.iterdir() if p.is_file())
    out_dir = (results_dir or resolve_path(cfg.artifacts.results_dir)) / cfg.experiment_id / "optimization" / \
        f"{ocfg.optimization_id}-{ocfg.optimization_version}"
    return ocfg, scenario, diag_run_id, baseline_dir, diag_dir, mdir, protected, out_dir


def run_optimize(
    opt_path: Path, *, models_dir: Path | None = None, results_dir: Path | None = None, data_dir: Path | None = None,
    output_dir: Path | None = None, candidate_models_dir: Path | None = None,
) -> dict[str, Any]:
    """Controlled experiments → frozen selection → one-time holdout verification."""
    ocfg, scenario, diag_run_id, baseline_dir, diag_dir, mdir, protected, default_out = _optimization_context(
        opt_path, results_dir, models_dir)
    out_dir = output_dir or default_out
    load = lambda p: json.loads(p.read_text(encoding="utf-8"))  # noqa: E731
    prepared = _prepared(scenario, data_dir)
    run = optim.run_optimization(
        prepared,
        baseline_config=scenario.config, baseline_config_hash=scenario.config_hash, optimization_config=ocfg,
        diagnostic_records={"diagnostic_summary": load(diag_dir / DRIFT_SUMMARY),
                            "drift_metrics": load(diag_dir / DRIFT_METRICS),
                            "feature_drift": load(diag_dir / FEATURE_DRIFT)},
        expected_diagnostic_run_id=diag_run_id, baseline_record=load(baseline_dir / BASELINE_RECORD),
        registry=build_default_registry(), baseline_models_dir=mdir,
        candidate_models_dir=candidate_models_dir or resolve_path(ocfg.models_dir), output_dir=out_dir,
        protected_files=protected,
    )
    return {
        "stage": "optimize",
        "optimization_run_id": run.identity["optimization_run_id"],
        "output_dir": str(out_dir),
        "files": sorted(p.name for p in out_dir.iterdir() if p.is_file()),
        "decisions": run.experiment_log["metrics"]["decisions"],
        "selected_experiment": run.selection_record["metrics"]["selected_experiment"],
        "outcome": run.final_verification["metrics"]["outcome"],
        "holdout_accessed": run.final_verification["holdout"]["accessed"],
        "baseline_integrity_unchanged": run.final_verification["integrity"]["unchanged"],
    }


def run_report(
    opt_path: Path, *, models_dir: Path | None = None, results_dir: Path | None = None,
    output_dir: Path | None = None, candidate_models_dir: Path | None = None,
) -> dict[str, Any]:
    """Render stored evidence (no training, prediction, selection or holdout access)."""
    ocfg, scenario, _, baseline_dir, diag_dir, mdir, protected, default_out = _optimization_context(
        opt_path, results_dir, models_dir)
    out_dir = output_dir or default_out
    final_path = out_dir / optim.FINAL_VERIFICATION
    if not final_path.is_file():
        raise reporting.ReportInputError(f"{final_path} not found; run the 'optimize' stage first")
    final = json.loads(final_path.read_text(encoding="utf-8"))
    current = optim._hashes(protected)
    if current != final["integrity"]["protected_sha256_before"]:
        raise optim.OptimizationError("protected baseline/diagnostic files differ from those the optimization verified")
    log = json.loads((out_dir / optim.EXPERIMENT_LOG).read_text(encoding="utf-8"))
    cdir = candidate_models_dir or resolve_path(ocfg.models_dir)
    for e in log["experiments"]:
        a = e.get("candidate_artifact")
        if a and core_bridge.artifact_digest(cdir, core_bridge.ArtifactRef(name=a["name"], version=a["version"])) != a["sha256"]:
            raise optim.OptimizationError(f"candidate artifact {a['name']}@{a['version']} changed since optimization")
    paths = reporting.ReportPaths(
        baseline_record=baseline_dir / BASELINE_RECORD, baseline_comparison=baseline_dir / COMPARISON_JSON,
        baseline_predictions=baseline_dir / PREDICTIONS_CSV, diagnostic_summary=diag_dir / DRIFT_SUMMARY,
        drift_metrics=diag_dir / DRIFT_METRICS, experiment_log=out_dir / optim.EXPERIMENT_LOG,
        selection_record=out_dir / optim.SELECTION_RECORD, final_verification=final_path,
        development_predictions=out_dir / optim.DEVELOPMENT_PREDICTIONS, holdout_predictions=out_dir / optim.HOLDOUT_PREDICTIONS,
    )
    spec = scenario.dataset_spec()
    inputs = reporting.load_report_inputs(paths, time_column=spec.time_column)
    rel = opt_path.relative_to(resolve_path(".")) if opt_path.is_relative_to(resolve_path(".")) else opt_path
    commands = [f"PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config {rel} --stage {s}"
                for s in ("optimize", "report")]
    written = reporting.generate_report(
        inputs, ocfg.reporting, output_dir=out_dir, key_columns=[*spec.entity_keys, spec.time_column],
        target=spec.target_column, time_column=spec.time_column, horizon_days=scenario.config.task.horizon_days,
        commands=commands, environment=capture_environment(),
    )
    if optim._hashes(protected) != current:
        raise optim.OptimizationError("reporting changed a protected file")
    return {"stage": "report", "output_dir": str(out_dir),
            "outputs": {k: str(v) for k, v in sorted(written.items())},
            "verification_classification": final["metrics"]["outcome"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OIIQ retail forecasting")
    parser.add_argument("--config", required=True)
    parser.add_argument("--stage", required=True, choices=["generate", "prepare", "train", "evaluate", "drift", "optimize", "report"])
    parser.add_argument("--data", help="retail CSV for --stage prepare (defaults to the generated dataset)")
    parser.add_argument("--output-dir", help="output directory for --stage generate (dataset) or --stage drift (diagnostics)")
    parser.add_argument("--data-dir", help="generated dataset directory for train/evaluate")
    parser.add_argument("--models-dir", help="override artifacts.models_dir (e.g. for a reproducibility repeat)")
    parser.add_argument("--results-dir", help="override artifacts.results_dir")
    parser.add_argument("--candidate-models-dir", help="override the optimization config's models_dir")
    args = parser.parse_args(argv)

    opt = lambda v: resolve_path(v) if v else None  # noqa: E731
    try:
        out = _dispatch(args, opt)
    except EXPECTED_FAILURES as exc:
        json.dump({"stage": args.stage, "error": type(exc).__name__, "message": str(exc)}, sys.stderr, indent=2)
        sys.stderr.write("\n")
        return 2
    json.dump(out, sys.stdout, indent=2, default=str)
    sys.stdout.write("\n")
    return 0


def _dispatch(args: argparse.Namespace, opt) -> dict[str, Any]:
    if args.stage in ("optimize", "report"):  # --config is the optimization configuration
        fn = run_optimize if args.stage == "optimize" else run_report
        kwargs = dict(models_dir=opt(args.models_dir), results_dir=opt(args.results_dir),
                      output_dir=opt(args.output_dir), candidate_models_dir=opt(args.candidate_models_dir))
        if args.stage == "optimize":
            kwargs["data_dir"] = opt(args.data_dir)
        return fn(resolve_path(args.config), **kwargs)
    if args.stage == "drift":  # --config is the drift configuration, which names its baseline config
        return run_drift(resolve_path(args.config), models_dir=opt(args.models_dir),
                         results_dir=opt(args.results_dir), data_dir=opt(args.data_dir),
                         output_dir=opt(args.output_dir))
    scenario = RetailScenario.from_file(resolve_path(args.config))
    if args.stage == "generate":
        out = run_generate(scenario, opt(args.output_dir))
    elif args.stage == "prepare":
        out = run_prepare(scenario, opt(args.data))
    elif args.stage == "train":
        out = run_train(scenario, models_dir=opt(args.models_dir), results_dir=opt(args.results_dir),
                        data_dir=opt(args.data_dir))
    else:
        out = run_evaluate(scenario, models_dir=opt(args.models_dir), results_dir=opt(args.results_dir),
                           data_dir=opt(args.data_dir))
    return out


if __name__ == "__main__":
    raise SystemExit(main())
