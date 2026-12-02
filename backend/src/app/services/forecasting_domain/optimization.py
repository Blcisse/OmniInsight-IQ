"""Controlled, hypothesis-driven optimization against an immutable baseline.

Workflow (generic; industry implementations supply the prepared dataset and configs):

1. Verify the baseline record, diagnostic evidence and holdout status (no contamination).
2. Verify every hypothesis' evidence claims against the stored diagnostic records, and that
   each experiment changes exactly the variables it declares.
3. Train each candidate on the baseline's own training rows (``train`` only), persist it as
   a new explicit artifact version (baseline artifacts are never touched).
4. Evaluate baseline and candidates on ``baseline_eval`` only; select at most one candidate
   with predefined rules; persist every experiment (accepted or not).
5. Freeze the selection record, then — only if a candidate qualified — release
   ``recent_holdout`` once and compare the pinned baseline with the frozen candidate.

``recent_diagnostic`` targets are never used: diagnostics enter only as recorded evidence.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from . import core_bridge
from .config import (
    EvidenceCheck,
    ExperimentConfig,
    ExperimentSpec,
    OptimizationConfig,
    canonical_json,
    capture_environment,
)
from .contracts import ArtifactRef, EvaluationResult, EvaluationStage, MetricSet, ModelSpec, PartitionName, RunRecord
from .evaluation import (
    PartitionForecast,
    evaluate_forecast,
    export_forecast_csv,
    forecast_partition,
    load_pinned_models,
)
from .inference import PredictionIntegrityError, load_trained_model
from .models.base import TrainedModel
from .models.registry import ModelRegistry
from .records import baseline_version, build_identity, execution_metadata, write_immutable_record
from .training import persist_trained_model, train_model, training_matrix

EXPERIMENT_LOG = "optimization_experiments.json"
SELECTION_RECORD = "selection_record.json"
FINAL_VERIFICATION = "final_verification.json"
DEVELOPMENT_PREDICTIONS = "development_predictions.csv"
HOLDOUT_PREDICTIONS = "holdout_predictions.csv"
OUTCOMES = ("verified_improvement", "no_verified_improvement", "regression", "inconclusive", "no_qualifying_candidate")


class OptimizationError(RuntimeError):
    pass


class HoldoutContaminationError(OptimizationError):
    """The final holdout was already accessed; final verification must not proceed."""


class EvidenceMismatchError(OptimizationError):
    """A hypothesis claims diagnostic evidence that the stored records do not support."""


class UndeclaredChangeError(OptimizationError):
    """An experiment changes variables it does not declare (or declares changes it does not make)."""


class ExperimentFinalizedError(OptimizationError):
    """The optimization run was already finalized; it cannot be re-run in place."""


# --------------------------------------------------------------------------- #
# Evidence
# --------------------------------------------------------------------------- #
_SELECTOR = re.compile(r"^(?P<key>[^\[]*)\[(?P<sel>[^\]]+)\]$")


def resolve_pointer(document: Any, pointer: str) -> Any:
    """JSON-pointer lookup; ``name[k=v,...]`` selects the unique list element matching all pairs."""
    node = document
    for raw in pointer.lstrip("/").split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        m = _SELECTOR.match(part)
        if m:
            if m.group("key"):
                node = node[m.group("key")]
            pairs = dict(p.split("=", 1) for p in m.group("sel").split(","))
            hits = [x for x in node if all(str(x.get(k)) == v for k, v in pairs.items())]
            if len(hits) != 1:
                raise KeyError(f"selector [{m.group('sel')}] matched {len(hits)} elements")
            node = hits[0]
        elif isinstance(node, list):
            node = node[int(part)]
        else:
            node = node[part]
    return node


def check_evidence(check: EvidenceCheck, records: Mapping[str, Any]) -> dict[str, Any]:
    try:
        actual = resolve_pointer(records[check.source], check.pointer)
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise EvidenceMismatchError(f"evidence {check.source}{check.pointer} not found: {exc}") from exc
    op, expected = check.op, check.value
    try:
        satisfied = {
            "==": lambda: actual == expected, "!=": lambda: actual != expected,
            ">": lambda: actual > expected, ">=": lambda: actual >= expected,
            "<": lambda: actual < expected, "<=": lambda: actual <= expected,
            "contains": lambda: expected in actual,
        }[op]()
    except TypeError as exc:
        raise EvidenceMismatchError(f"evidence {check.pointer}: cannot compare {actual!r} {op} {expected!r}") from exc
    return {"source": check.source, "pointer": check.pointer, "op": op, "expected": expected, "actual": actual,
            "satisfied": bool(satisfied), "description": check.description}


# --------------------------------------------------------------------------- #
# Experiment definition helpers
# --------------------------------------------------------------------------- #
def derive_changes(exp: ExperimentSpec, baseline: ModelSpec) -> dict[str, Any]:
    """Every difference between the candidate and the baseline, derived (not declared)."""
    changes: dict[str, Any] = {}
    keys = sorted(set(exp.model.params) | set(baseline.params))
    diff = {k: {"baseline": baseline.params.get(k), "candidate": exp.model.params.get(k)}
            for k in keys if baseline.params.get(k) != exp.model.params.get(k)}
    if diff:
        changes["params"] = diff
    if exp.model.seed != baseline.seed:
        changes["seed"] = {"baseline": baseline.seed, "candidate": exp.model.seed}
    if exp.feature_exclusions:
        changes["feature_exclusions"] = list(exp.feature_exclusions)
    if exp.training_weighting != "none":
        changes["training_weighting"] = {"scheme": exp.training_weighting,
                                         "half_life_days": exp.recency_half_life_days}
    return changes


def verify_declared_changes(exp: ExperimentSpec, changes: Mapping[str, Any]) -> None:
    derived, declared = set(changes), set(exp.hypothesis.declared_changes)
    if derived != declared:
        raise UndeclaredChangeError(
            f"{exp.experiment_id}: derived changes {sorted(derived)} differ from declared {sorted(declared)}"
        )


def experiment_config_hash(cfg: OptimizationConfig, exp: ExperimentSpec) -> str:
    payload = {"experiment": exp.model_dump(mode="json"), "baseline_version": cfg.baseline_version,
               "baseline_model": cfg.baseline_model, "selection": cfg.selection.model_dump(mode="json")}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def optimization_config_hash(cfg: OptimizationConfig) -> str:
    return hashlib.sha256(canonical_json(cfg.model_dump(mode="json")).encode("utf-8")).hexdigest()


def recency_weights(times: pd.Series, half_life_days: int) -> np.ndarray:
    """Exponential recency weights relative to the latest training timestamp, normalised to mean 1."""
    t = pd.to_datetime(times)
    age = (t.max() - t).dt.days.to_numpy(dtype=float)
    w = np.power(0.5, age / half_life_days)
    return w / w.mean()


# --------------------------------------------------------------------------- #
# Comparison, selection and verification classification
# --------------------------------------------------------------------------- #
def compare_metrics(baseline: MetricSet, candidate: MetricSet, *, min_denominator: float) -> dict[str, Any]:
    """Per-metric differences. ``improvement_pct = 100 * (baseline - candidate) / baseline`` for errors."""
    out: dict[str, Any] = {}
    for name in ("mae", "rmse", "abs_bias"):
        b = abs(baseline.bias) if name == "abs_bias" else getattr(baseline, name)
        c = abs(candidate.bias) if name == "abs_bias" else getattr(candidate, name)
        defined = abs(b) >= min_denominator
        out[name] = {"baseline": b, "candidate": c, "absolute_difference": c - b,
                     "relative_difference": (c - b) / b if defined else None,
                     "improvement_pct": 100.0 * (b - c) / b if defined else None}
    out["bias"] = {"baseline": baseline.bias, "candidate": candidate.bias,
                   "absolute_difference": candidate.bias - baseline.bias}
    out["normalized_bias"] = {"baseline": baseline.normalized_bias, "candidate": candidate.normalized_bias}
    return out


def select_candidate(
    candidates: Sequence[dict[str, Any]], cfg: OptimizationConfig
) -> tuple[str | None, dict[str, dict[str, Any]]]:
    """Apply the predefined rules; return the selected experiment id (or None) and every decision."""
    rules = cfg.selection
    decisions: dict[str, dict[str, Any]] = {}
    qualified = []
    thresholds = {e.experiment_id: max(rules.min_relative_improvement, e.hypothesis.success_threshold)
                  for e in cfg.experiments}
    for c in candidates:
        eid = c["experiment_id"]
        reasons = []
        if c["status"] != "evaluated":
            reasons.append(f"not evaluable ({c['status']})")
        else:
            cmp_ = c["development_comparison"]
            rel = cmp_[rules.primary_metric]["relative_difference"]
            rmse_rel = cmp_["rmse"]["relative_difference"]
            need = thresholds[eid]
            if rel is None:
                reasons.append("relative change undefined (baseline metric ~ 0)")
            elif -rel < need:
                reasons.append(f"{rules.primary_metric} improvement {-rel:.4%} below required {need:.4%}")
            if rmse_rel is not None and rmse_rel > rules.max_rmse_relative_increase:
                reasons.append(f"RMSE increase {rmse_rel:.4%} exceeds guardrail {rules.max_rmse_relative_increase:.4%}")
        if reasons:
            decisions[eid] = {"decision": "rejected", "reasons": reasons}
        else:
            decisions[eid] = {"decision": "qualified", "reasons": [f"meets {rules.primary_metric} improvement "
                                                                   f"and RMSE guardrail"]}
            qualified.append(c)

    def key(c: dict[str, Any]) -> tuple:
        m = c["development_metrics"]
        vals = [abs(m["bias"]) if k == "abs_bias" else m[k] for k in (rules.primary_metric, *rules.tie_breakers)]
        return (*vals, c["experiment_id"])

    ranked = sorted(qualified, key=key)
    for i, c in enumerate(ranked, start=1):
        decisions[c["experiment_id"]]["qualified_rank"] = i
    selected = ranked[0]["experiment_id"] if ranked else None
    if selected:
        decisions[selected]["decision"] = "selected"
        decisions[selected]["reasons"].append("best qualified candidate by the predefined ranking")
    for c in ranked[1:]:
        decisions[c["experiment_id"]]["decision"] = "qualified_not_selected"
    return selected, decisions


def classify_verification(comparison: Mapping[str, Any] | None, cfg: OptimizationConfig, metric: str) -> str:
    if comparison is None:
        return "inconclusive"
    imp = comparison[metric]["improvement_pct"]
    if imp is None:
        return "inconclusive"
    if imp / 100 >= cfg.verification.min_relative_improvement:
        return "verified_improvement"
    if imp / 100 <= -cfg.verification.regression_threshold:
        return "regression"
    return "no_verified_improvement"


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class OptimizationRun:
    identity: dict[str, Any]
    experiment_log: dict[str, Any]
    selection_record: dict[str, Any]
    final_verification: dict[str, Any]
    output_dir: Path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _hashes(paths: Sequence[Path]) -> dict[str, str]:
    """sha256 keyed by the last three path parts (stable across checkouts and scratch copies)."""
    return {"/".join(Path(p).parts[-3:]): _sha(Path(p)) for p in sorted(paths)}


def _metrics_dict(res: EvaluationResult) -> dict[str, Any]:
    return res.metrics.model_dump(mode="json")


def run_optimization(
    prepared: Any,
    *,
    baseline_config: ExperimentConfig,
    baseline_config_hash: str,
    optimization_config: OptimizationConfig,
    diagnostic_records: Mapping[str, Mapping[str, Any]],
    expected_diagnostic_run_id: str,
    baseline_record: Mapping[str, Any],
    registry: ModelRegistry,
    baseline_models_dir: Path,
    candidate_models_dir: Path,
    output_dir: Path,
    protected_files: Sequence[Path],
) -> OptimizationRun:
    started = datetime.now(timezone.utc)
    cfg = optimization_config
    spec, ev = prepared.spec, baseline_config.evaluation
    md = cfg.verification.relative_change_min_denominator

    # 1. Preconditions: identities, evidence provenance, holdout untouched, not already finalized.
    if (output_dir / FINAL_VERIFICATION).exists():
        raise ExperimentFinalizedError(f"{output_dir} is already finalized; reproduce into a separate output directory")
    if baseline_version(baseline_config.models) != cfg.baseline_version:
        raise OptimizationError("optimization targets a different baseline version")
    base_specs = {m.instance_label: m for m in baseline_config.models}
    if cfg.baseline_model not in base_specs:
        raise OptimizationError(f"baseline model {cfg.baseline_model!r} is not part of the baseline run")
    identity = build_identity(baseline_config, prepared, baseline_config_hash)
    if baseline_record.get("identity") != identity:
        raise OptimizationError("the preserved baseline record does not match the baseline run identity")
    summary = diagnostic_records["diagnostic_summary"]
    d_id = summary.get("identity", {})
    if d_id.get("diagnostic_run_id") != expected_diagnostic_run_id or d_id.get("baseline_run_id") != identity["run_id"]:
        raise OptimizationError("diagnostic evidence does not belong to this baseline run")
    for k in ("data_fingerprint", "partition_fingerprint", "feature_fingerprint"):
        if d_id.get(k) != identity[k]:
            raise OptimizationError(f"diagnostic evidence {k} does not match the baseline run")
    contaminated = [name for name, flag in (
        ("baseline record", baseline_record.get("run_record", {}).get("holdout_accessed")),
        ("diagnostic record", summary.get("integrity", {}).get("holdout_accessed")),
        ("current session", prepared.partitions.holdout_accessed),
    ) if flag]
    if contaminated:
        raise HoldoutContaminationError(f"recent_holdout was already accessed ({', '.join(contaminated)})")

    # 2. Hypotheses: evidence and declared changes, before any training.
    baseline_spec = base_specs[cfg.baseline_model]
    plans = []
    for exp in cfg.experiments:
        evidence = [check_evidence(c, diagnostic_records) for c in exp.hypothesis.supporting_evidence]
        unsupported = [e for e in evidence if not e["satisfied"]]
        if unsupported:
            raise EvidenceMismatchError(f"{exp.experiment_id}: evidence not supported by the records: {unsupported}")
        changes = derive_changes(exp, baseline_spec)
        verify_declared_changes(exp, changes)
        ref = exp.candidate_spec.artifact_ref()
        if ref.version in core_bridge.list_artifact_versions(candidate_models_dir, ref.name):
            raise core_bridge.ArtifactExistsError(f"candidate artifact {ref.name}@{ref.version} already exists")
        plans.append((exp, evidence, changes))

    hashes_before = _hashes(protected_files)
    base_refs = [m.artifact_ref() for m in baseline_config.models]
    digests_before = {f"{r.name}@{r.version}": core_bridge.artifact_digest(baseline_models_dir, r) for r in base_refs}
    baseline_tm = {t.spec.instance_label: t for t in load_pinned_models(
        prepared, baseline_config, models_dir=baseline_models_dir, identity=identity)}[cfg.baseline_model]

    # 3. Train candidates on the baseline's own training rows.
    matrix = training_matrix(prepared, exclude_incomplete=baseline_config.training.exclude_incomplete_feature_rows)
    time_col = spec.time_column
    entries: list[dict[str, Any]] = []
    candidates: dict[str, TrainedModel] = {}
    for exp, evidence, changes in plans:
        cspec = exp.candidate_spec
        unknown = sorted(set(exp.feature_exclusions) - set(baseline_tm.feature_names))
        features = [f for f in baseline_tm.feature_names if f not in exp.feature_exclusions]
        categorical = [f for f in baseline_tm.categorical_features if f not in exp.feature_exclusions]
        entry: dict[str, Any] = {
            "experiment_id": exp.experiment_id,
            "experiment_config_hash": experiment_config_hash(cfg, exp),
            "hypothesis": exp.hypothesis.model_dump(mode="json"),
            "evidence_verification": evidence,
            "modified_variables": changes,
            "controls": {
                "baseline": f"{baseline_spec.instance_label}@{baseline_spec.artifact_version}",
                "training_rows": len(matrix.X), "training_window": prepared.partition_spec.window("train").model_dump(mode="json"),
                "target": spec.target_column, "horizon_days": prepared.task.horizon_days,
                "feature_pipeline_fingerprint": identity["feature_fingerprint"],
                "data_fingerprint": identity["data_fingerprint"],
                "partition_fingerprint": identity["partition_fingerprint"],
                "unchanged": sorted({"params", "seed", "feature_exclusions", "training_weighting"} - set(changes)),
            },
            "candidate_model": cspec.model_dump(mode="json"),
            "candidate_artifact": None,
            "n_features": len(features),
        }
        try:
            if unknown:
                raise ValueError(f"feature_exclusions not among the baseline features: {unknown}")
            weights = (recency_weights(matrix.keys[time_col], exp.recency_half_life_days)
                       if exp.training_weighting == "exponential_recency" else None)
            tm = train_model(
                cspec, matrix.X.loc[:, features], matrix.y, registry=registry,
                fit_window=prepared.partition_spec.window(PartitionName.TRAIN), categorical_features=categorical,
                feature_pipeline=prepared.pipeline, sample_weight=weights,
                provenance={**{k: identity[k] for k in ("data_fingerprint", "partition_fingerprint",
                                                         "feature_fingerprint")},
                            "parent_baseline": f"{baseline_spec.instance_label}@{baseline_spec.artifact_version}",
                            "parent_baseline_run_id": identity["run_id"],
                            "optimization_run_id": f"{cfg.optimization_id}-{cfg.optimization_version}",
                            "experiment_config_hash": entry["experiment_config_hash"]},
            )
            ref = persist_trained_model(tm, candidate_models_dir)
            entry["candidate_artifact"] = {"name": ref.name, "version": ref.version,
                                           "sha256": core_bridge.artifact_digest(candidate_models_dir, ref)}
            candidates[exp.experiment_id] = load_trained_model(candidate_models_dir, ref)  # evaluate what was stored
            entry["status"] = "trained"
        except (ValueError, TypeError) as exc:
            entry.update(status="training_failed", error=f"{type(exc).__name__}: {exc}")
        entries.append(entry)

    # 4. Development evaluation on baseline_eval only.
    dev_frame = prepared.partitions.get(PartitionName.BASELINE_EVAL)
    base_fc = forecast_partition([baseline_tm], dev_frame, spec=spec, partition=PartitionName.BASELINE_EVAL,
                                 postprocessing=ev.postprocessing)
    [base_res] = evaluate_forecast(base_fc, stage=EvaluationStage.OPTIMIZATION,
                                   artifacts={baseline_tm.spec.instance_label: baseline_spec.artifact_ref()}, config=ev)
    stored = baseline_record["metrics"]["baseline_eval"][cfg.baseline_model]
    if max(abs(stored[k] - getattr(base_res.metrics, k)) for k in ("mae", "rmse", "bias")) > 1e-6:
        raise OptimizationError("baseline re-prediction on baseline_eval differs from the preserved record")
    dev_table = base_fc.frame.copy()
    for entry in entries:
        if entry["status"] != "trained":
            continue
        eid = entry["experiment_id"]
        try:
            fc = forecast_partition([candidates[eid]], dev_frame, spec=spec, partition=PartitionName.BASELINE_EVAL,
                                    postprocessing=ev.postprocessing)
        except PredictionIntegrityError as exc:
            entry.update(status="invalid_predictions", error=str(exc))
            continue
        [res] = evaluate_forecast(fc, stage=EvaluationStage.OPTIMIZATION,
                                  artifacts={eid: ArtifactRef(**{k: entry["candidate_artifact"][k]
                                                                 for k in ("name", "version")})}, config=ev)
        dev_table[eid + "__raw"], dev_table[eid + "__pred"] = fc.raw(eid), fc.predictions(eid)
        entry.update(status="evaluated", development_metrics=_metrics_dict(res),
                     development_comparison=compare_metrics(base_res.metrics, res.metrics, min_denominator=md))

    selected, decisions = select_candidate(entries, cfg)
    for entry in entries:
        entry["selection"] = decisions[entry["experiment_id"]]

    run_id = f"{cfg.optimization_id}-{cfg.optimization_version}"
    o_identity = {
        "optimization_run_id": run_id,
        "optimization_config_hash": optimization_config_hash(cfg),
        "baseline_run_id": identity["run_id"],
        "baseline_config_hash": identity["config_hash"],
        "baseline_model": f"{baseline_spec.instance_label}@{baseline_spec.artifact_version}",
        "diagnostic_run_id": expected_diagnostic_run_id,
        "data_fingerprint": identity["data_fingerprint"],
        "partition_fingerprint": identity["partition_fingerprint"],
        "feature_fingerprint": identity["feature_fingerprint"],
        "experiment_config_hashes": {e["experiment_id"]: e["experiment_config_hash"] for e in entries},
    }
    experiment_log = {
        "record_type": "optimization_experiments",
        "identity": o_identity,
        "metrics": {"baseline_development": _metrics_dict(base_res),
                    "candidates": {e["experiment_id"]: e.get("development_metrics") for e in entries},
                    "decisions": {e["experiment_id"]: e["selection"]["decision"] for e in entries}},
        "development_partition": "baseline_eval",
        "partitions_not_used": ["recent_diagnostic (targets never read)", "recent_holdout (until freeze)"],
        "selection_rules": cfg.selection.model_dump(mode="json"),
        "baseline_development_metrics": _metrics_dict(base_res),
        "experiments": entries,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    write_immutable_record(output_dir / EXPERIMENT_LOG, experiment_log, tol=cfg.float_tolerance)
    export_forecast_csv(_forecast_from(dev_table, base_fc, [e["experiment_id"] for e in entries
                                                           if e["status"] == "evaluated"]),
                        output_dir / DEVELOPMENT_PREDICTIONS)

    # 5. Freeze the selection before any holdout access.
    sel_entry = next((e for e in entries if e["experiment_id"] == selected), None)
    selection_record = {
        "record_type": "selection",
        "identity": o_identity,
        "metrics": {"selected_experiment": selected, "decisions": experiment_log["metrics"]["decisions"]},
        "selected_baseline": o_identity["baseline_model"],
        "selected_candidate": None if sel_entry is None else {
            "experiment_id": selected, "artifact": sel_entry["candidate_artifact"],
            "experiment_config_hash": sel_entry["experiment_config_hash"],
            "development_comparison": sel_entry["development_comparison"]},
        "selection_rules": cfg.selection.model_dump(mode="json"),
        "pre_holdout_comparison": [{"experiment_id": e["experiment_id"], "status": e["status"],
                                    "development_metrics": e.get("development_metrics"),
                                    "decision": e["selection"]} for e in entries],
        "final_evaluation_methodology": (
            f"One-time comparison of {o_identity['baseline_model']} and the frozen candidate on recent_holdout; "
            f"primary metric {cfg.selection.primary_metric}; improvement_pct = 100*(baseline-candidate)/baseline; "
            f"verified_improvement if >= {cfg.verification.min_relative_improvement:.2%}, regression if <= "
            f"-{cfg.verification.regression_threshold:.2%}, otherwise no_verified_improvement."),
        "decision_rationale": (f"{selected} selected: best qualified candidate on baseline_eval." if selected else
                               "No candidate met the predefined criteria; the baseline remains preferred."),
        "holdout_accessed_before_freeze": False,
        "frozen_at": datetime.now(timezone.utc).isoformat(),
    }
    write_immutable_record(output_dir / SELECTION_RECORD, selection_record, tol=cfg.float_tolerance)
    frozen = json.loads((output_dir / SELECTION_RECORD).read_text(encoding="utf-8"))
    if frozen["metrics"]["selected_experiment"] != selected:
        raise OptimizationError("stored selection record disagrees with the selection being verified")
    selection_sha = _sha(output_dir / SELECTION_RECORD)

    # 6. One-time holdout verification (only if a candidate qualified).
    holdout_section: dict[str, Any]
    run_record = None
    if selected is None:
        outcome = "no_qualifying_candidate"
        holdout_section = {"accessed": False, "reason": "no candidate qualified; holdout preserved"}
    else:
        holdout = prepared.partitions.release_holdout_for_final_verification(
            stage=EvaluationStage.FINAL_VERIFICATION,
            reason=f"{run_id}: one-time verification of frozen candidate {selected}")
        frozen_ref = ArtifactRef(**{k: frozen["selected_candidate"]["artifact"][k] for k in ("name", "version")})
        if core_bridge.artifact_digest(candidate_models_dir, frozen_ref) != frozen["selected_candidate"]["artifact"]["sha256"]:
            raise OptimizationError("frozen candidate artifact changed after selection")
        cand_tm = load_trained_model(candidate_models_dir, frozen_ref)
        try:
            fc = forecast_partition([baseline_tm, cand_tm], holdout, spec=spec, partition=PartitionName.RECENT_HOLDOUT,
                                    postprocessing=ev.postprocessing, stage=EvaluationStage.FINAL_VERIFICATION)
            res = evaluate_forecast(fc, stage=EvaluationStage.FINAL_VERIFICATION,
                                    artifacts={baseline_tm.spec.instance_label: baseline_spec.artifact_ref(),
                                               selected: frozen_ref}, config=ev)
            comparison = compare_metrics(res[0].metrics, res[1].metrics, min_denominator=md)
            outcome = classify_verification(comparison, cfg, cfg.selection.primary_metric)
            export_forecast_csv(fc, output_dir / HOLDOUT_PREDICTIONS)
            env = capture_environment()
            run_record = RunRecord(
                run_id=run_id, experiment_id=baseline_config.experiment_id, stage=EvaluationStage.FINAL_VERIFICATION,
                created_at=datetime.now(timezone.utc), config_hash=o_identity["optimization_config_hash"],
                data_fingerprint=identity["data_fingerprint"], seed=baseline_config.reproducibility.seed,
                python_version=env["python_version"], library_versions=env["library_versions"],
                git_commit=env["git_commit"], task=prepared.task, partition_spec=prepared.partition_spec,
                artifacts=(baseline_spec.artifact_ref(), frozen_ref), evaluations=tuple(res), holdout_accessed=True,
            )
            holdout_section = {
                "accessed": True, "access_log": prepared.partitions.holdout_access_log,
                "observations": len(holdout), "window": prepared.partition_spec.window("recent_holdout").model_dump(mode="json"),
                "baseline_metrics": _metrics_dict(res[0]), "candidate_metrics": _metrics_dict(res[1]),
                "comparison": comparison,
            }
        except PredictionIntegrityError as exc:
            outcome = "inconclusive"
            holdout_section = {"accessed": True, "error": str(exc)}

    hashes_after = _hashes(protected_files)
    digests_after = {f"{r.name}@{r.version}": core_bridge.artifact_digest(baseline_models_dir, r) for r in base_refs}
    if hashes_after != hashes_before or digests_after != digests_before:
        raise OptimizationError("a protected baseline or diagnostic file changed during optimization")
    final = {
        "record_type": "final_verification",
        "identity": o_identity,
        "metrics": {"outcome": outcome, "selected_experiment": selected,
                    "baseline_holdout": holdout_section.get("baseline_metrics"),
                    "candidate_holdout": holdout_section.get("candidate_metrics")},
        "selection_record_sha256": selection_sha,
        "holdout": holdout_section,
        "classification_rules": {
            "verified_improvement": f"{cfg.selection.primary_metric} improvement >= {cfg.verification.min_relative_improvement:.2%}",
            "regression": f"{cfg.selection.primary_metric} worse by >= {cfg.verification.regression_threshold:.2%}",
            "no_verified_improvement": "otherwise (valid comparison)",
            "inconclusive": "invalid predictions, undefined ratios or failed verification",
            "no_qualifying_candidate": "no candidate passed development selection; holdout not accessed"},
        "integrity": {"protected_sha256_before": hashes_before, "protected_sha256_after": hashes_after,
                      "baseline_artifact_digests_before": digests_before,
                      "baseline_artifact_digests_after": digests_after, "unchanged": True},
        "run_record": None if run_record is None else run_record.model_dump(mode="json"),
        "execution": execution_metadata(started, datetime.now(timezone.utc)),
    }
    write_immutable_record(output_dir / FINAL_VERIFICATION, final, tol=cfg.float_tolerance)
    return OptimizationRun(o_identity, experiment_log, selection_record, final, output_dir)


def _forecast_from(table: pd.DataFrame, template: PartitionForecast, labels: Sequence[str]) -> PartitionForecast:
    return PartitionForecast(template.partition, table, template.key_columns, template.target_column,
                             (*template.model_labels, *labels), template.postprocessing)
