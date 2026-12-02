"""File-based forecasting reports: JSON, CSV, Markdown and static PNG figures.

Reporting only *reads* stored records (baseline evaluation, drift diagnostics,
optimization experiments, selection and final verification) and renders them.
It never trains, predicts, selects or touches the holdout. Figures use the
headless Matplotlib ``Agg`` backend.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import matplotlib

matplotlib.use("Agg")  # headless; must precede pyplot
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from .config import ReportingConfig  # noqa: E402

FIGURES = {
    "actual_vs_predicted": "figures/actual_vs_predicted.png",
    "model_comparison": "figures/model_comparison.png",
    "drift_comparison": "figures/drift_comparison.png",
    "residual_diagnostics": "figures/residual_diagnostics.png",
    "baseline_vs_optimized": "figures/baseline_vs_optimized.png",
    "forecast_comparison": "figures/forecast_comparison.png",
}
PREDICTION_COLUMNS = ("run_id", "partition", "row_order", "actual", "baseline_prediction", "optimized_prediction",
                      "baseline_residual", "optimized_residual")
REPORT_SECTIONS = ("Executive Summary", "Original Baseline", "Drift Evidence", "Optimization Methodology",
                   "Experiment Results", "Final Verification", "Reproducibility", "Limitations & Conclusion")
_PNG_META = {"Software": None}


class ReportInputError(FileNotFoundError):
    """A required stored result is missing or unreadable; reporting never synthesises replacements."""


@dataclass(frozen=True)
class ReportPaths:
    baseline_record: Path
    baseline_comparison: Path
    baseline_predictions: Path
    diagnostic_summary: Path
    drift_metrics: Path
    experiment_log: Path
    selection_record: Path
    final_verification: Path
    development_predictions: Path
    holdout_predictions: Path  # may legitimately be absent when no candidate qualified


@dataclass(frozen=True)
class ReportInputs:
    baseline_record: dict[str, Any]
    baseline_comparison: dict[str, Any]
    baseline_predictions: pd.DataFrame
    diagnostic_summary: dict[str, Any]
    drift_metrics: dict[str, Any]
    experiment_log: dict[str, Any]
    selection_record: dict[str, Any]
    final_verification: dict[str, Any]
    development_predictions: pd.DataFrame
    holdout_predictions: pd.DataFrame | None


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ReportInputError(f"required result missing: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ReportInputError(f"unreadable result {path}: {exc}") from exc


def _read_csv(path: Path, time_column: str) -> pd.DataFrame:
    if not path.is_file():
        raise ReportInputError(f"required result missing: {path}")
    frame = pd.read_csv(path)
    if frame.empty:
        raise ReportInputError(f"result {path} contains no rows")
    if time_column in frame.columns:
        frame[time_column] = pd.to_datetime(frame[time_column])
    return frame


def load_report_inputs(paths: ReportPaths, *, time_column: str) -> ReportInputs:
    final = _read_json(paths.final_verification)
    holdout_needed = bool(final.get("holdout", {}).get("accessed")) and "error" not in final.get("holdout", {})
    if holdout_needed and not paths.holdout_predictions.is_file():
        raise ReportInputError(f"final verification accessed the holdout but {paths.holdout_predictions} is missing")
    return ReportInputs(
        baseline_record=_read_json(paths.baseline_record),
        baseline_comparison=_read_json(paths.baseline_comparison),
        baseline_predictions=_read_csv(paths.baseline_predictions, time_column),
        diagnostic_summary=_read_json(paths.diagnostic_summary),
        drift_metrics=_read_json(paths.drift_metrics),
        experiment_log=_read_json(paths.experiment_log),
        selection_record=_read_json(paths.selection_record),
        final_verification=final,
        development_predictions=_read_csv(paths.development_predictions, time_column),
        holdout_predictions=_read_csv(paths.holdout_predictions, time_column) if holdout_needed else None,
    )


# --------------------------------------------------------------------------- #
# Metrics helpers (recomputed only to cross-check stored values)
# --------------------------------------------------------------------------- #
def error_metrics(actual: np.ndarray, predicted: np.ndarray) -> dict[str, float]:
    a, p = np.asarray(actual, dtype=float), np.asarray(predicted, dtype=float)
    if a.size == 0 or a.shape != p.shape:
        raise ValueError("empty or misaligned prediction set")
    if not (np.isfinite(a).all() and np.isfinite(p).all()):
        raise ValueError("non-finite values in prediction set")
    r = p - a
    return {"mae": float(np.abs(r).mean()), "rmse": float(np.sqrt((r ** 2).mean())), "bias": float(r.mean())}


def improvement_pct(baseline: float, candidate: float, min_denominator: float = 1e-9) -> float | None:
    """100 * (baseline - candidate) / baseline for lower-is-better errors; None if undefined."""
    if abs(baseline) < min_denominator:
        return None
    return 100.0 * (baseline - candidate) / baseline


# --------------------------------------------------------------------------- #
# Tabular outputs
# --------------------------------------------------------------------------- #
def build_predictions(inputs: ReportInputs, *, key_columns: Sequence[str], target: str) -> pd.DataFrame:
    """Unified, partition-labelled prediction table for the baseline model and the selected candidate."""
    ident = inputs.experiment_log["identity"]
    base_label = ident["baseline_model"].split("@")[0]
    selected = inputs.selection_record["metrics"]["selected_experiment"]
    parts = [("baseline_eval", inputs.development_predictions)]
    if inputs.holdout_predictions is not None:
        parts.append(("recent_holdout", inputs.holdout_predictions))
    frames = []
    for partition, src in parts:
        out = pd.DataFrame({"run_id": ident["optimization_run_id"], "partition": partition,
                            "row_order": src["row_order"].astype(int)})
        for k in key_columns:
            out[k] = src[k].dt.strftime("%Y-%m-%d") if pd.api.types.is_datetime64_any_dtype(src[k]) else src[k]
        out["actual"] = src[target].astype(float)
        out["baseline_prediction"] = src[f"{base_label}__pred"].astype(float)
        cand = f"{selected}__pred" if selected else None
        out["optimized_prediction"] = src[cand].astype(float) if cand and cand in src else np.nan
        out["baseline_residual"] = out["baseline_prediction"] - out["actual"]
        out["optimized_residual"] = out["optimized_prediction"] - out["actual"]
        frames.append(out.sort_values("row_order", kind="mergesort"))
    table = pd.concat(frames, ignore_index=True)
    ordered = [*PREDICTION_COLUMNS[:3], *key_columns, *PREDICTION_COLUMNS[3:]]
    return table.loc[:, ordered]


def build_metrics(inputs: ReportInputs, predictions: pd.DataFrame, *, tol: float = 1e-5) -> dict[str, Any]:
    """Machine-readable summary; every stored metric is cross-checked against the prediction table."""
    log, sel, fin = inputs.experiment_log, inputs.selection_record, inputs.final_verification
    checks = {}
    for partition, stored_base, stored_cand in (
        ("baseline_eval", log["baseline_development_metrics"],
         (log["metrics"]["candidates"].get(sel["metrics"]["selected_experiment"]) if sel["metrics"]["selected_experiment"] else None)),
        ("recent_holdout", fin["metrics"].get("baseline_holdout"), fin["metrics"].get("candidate_holdout")),
    ):
        rows = predictions[predictions["partition"] == partition]
        if rows.empty or stored_base is None:
            continue
        got = error_metrics(rows["actual"].to_numpy(), rows["baseline_prediction"].to_numpy())
        ok = all(abs(got[k] - stored_base[k]) <= tol for k in got)
        if stored_cand is not None:
            got_c = error_metrics(rows["actual"].to_numpy(), rows["optimized_prediction"].to_numpy())
            ok = ok and all(abs(got_c[k] - stored_cand[k]) <= tol for k in got_c)
        checks[partition] = ok
    if not all(checks.values()):
        raise ValueError(f"stored metrics disagree with stored predictions: {checks}")
    holdout = fin.get("holdout", {})
    return {
        "identity": log["identity"],
        "baseline_model": log["identity"]["baseline_model"],
        "optimization_candidate": sel.get("selected_candidate"),
        "development": {
            "partition": "baseline_eval",
            "baseline": log["baseline_development_metrics"],
            "candidates": {e["experiment_id"]: {"status": e["status"], "metrics": e.get("development_metrics"),
                                                "comparison": e.get("development_comparison"),
                                                "decision": e["selection"]["decision"]}
                           for e in log["experiments"]},
        },
        "final_holdout": {
            "partition": "recent_holdout",
            "accessed": holdout.get("accessed", False),
            "baseline": holdout.get("baseline_metrics"),
            "candidate": holdout.get("candidate_metrics"),
            "comparison": holdout.get("comparison"),
        },
        "selection_outcome": sel["metrics"]["selected_experiment"],
        "verification_classification": fin["metrics"]["outcome"],
        "consistency_checks": {"metrics_match_predictions": checks},
        "improvement_convention": "improvement_pct = 100 * (baseline - candidate) / baseline (errors; positive = better)",
    }


# --------------------------------------------------------------------------- #
# Figures
# --------------------------------------------------------------------------- #
def _save(fig: plt.Figure, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=110, metadata=_PNG_META)
    plt.close(fig)
    return path


def _daily_sum(frame: pd.DataFrame, time_column: str, columns: Sequence[str]) -> pd.DataFrame:
    return frame.groupby(time_column)[list(columns)].sum().sort_index()


def _entity_rows(frame: pd.DataFrame, entity: Mapping[str, str]) -> pd.DataFrame:
    mask = np.ones(len(frame), dtype=bool)
    for k, v in entity.items():
        mask &= frame[k].astype(str).to_numpy() == str(v)
    return frame.loc[mask]


def fig_actual_vs_predicted(inputs: ReportInputs, cfg: ReportingConfig, *, model: str, version: str, target: str,
                            time_column: str, entity_keys: Sequence[str], horizon_days: int, path: Path) -> Path:
    df = inputs.baseline_predictions
    col = f"{model}__pred"
    agg = _daily_sum(df, time_column, [target, col])
    ent = _entity_rows(df, cfg.representative_entity) if cfg.representative_entity else pd.DataFrame()
    n_series = df.groupby(list(entity_keys)).ngroups
    fig, axes = plt.subplots(2 if not ent.empty else 1, 1, figsize=(11, 7 if not ent.empty else 4.5), squeeze=False)
    ax = axes[0, 0]
    ax.plot(agg.index, agg[target], label="actual", color="black", lw=1.4)
    ax.plot(agg.index, agg[col], label=f"{model}@{version}", color="tab:blue", lw=1.2)
    ax.set_title(f"Daily total over {n_series} series — baseline_eval, {horizon_days}-day-ahead forecasts")
    ax.set_ylabel(f"{cfg.target_label} (sum)")
    ax.legend(loc="upper left")
    if not ent.empty:
        e = ent.sort_values(time_column)
        ax2 = axes[1, 0]
        ax2.plot(e[time_column], e[target], label="actual", color="black", lw=1.2)
        ax2.plot(e[time_column], e[col], label=f"{model}@{version}", color="tab:blue", lw=1.1)
        who = ", ".join(f"{k}={v}" for k, v in cfg.representative_entity.items())
        ax2.set_title(f"Single series ({who}) — baseline_eval")
        ax2.set_ylabel(cfg.target_label)
        ax2.legend(loc="upper left")
    axes[-1, 0].set_xlabel(cfg.time_label)
    fig.tight_layout()
    return _save(fig, path)


def fig_model_comparison(inputs: ReportInputs, path: Path) -> Path:
    rows = inputs.baseline_comparison["rows"]
    labels = [r["model_label"] for r in rows]
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.5), sharey=True)
    for ax, metric in zip(axes, ("mae", "rmse")):
        vals = [r[metric] for r in rows]
        bars = ax.bar(labels, vals, color=["tab:green" if r["rank"] == 1 else "tab:gray" for r in rows])
        ax.bar_label(bars, fmt="%.3f")
        ax.set_title(f"{metric.upper()} on {inputs.baseline_comparison['partition']} (n={rows[0]['n_observations']})")
        ax.tick_params(axis="x", rotation=15)
    axes[0].set_ylabel("error (target units)")
    fig.suptitle(f"Baseline models — selected: {inputs.baseline_comparison['selected_model']} (green)")
    fig.tight_layout()
    return _save(fig, path)


def fig_drift_comparison(inputs: ReportInputs, path: Path) -> Path:
    perf = inputs.drift_metrics["performance"]
    labels = [p["model_label"] for p in perf]
    x = np.arange(len(labels))
    fig, axes = plt.subplots(1, 3, figsize=(13, 4.5))
    for ax, (metric, title) in zip(axes, (("mae", "MAE"), ("rmse", "RMSE"), ("bias", "Bias (pred − actual)"))):
        ref = [p["reference"][metric] for p in perf]
        rec = [p["recent"][metric] for p in perf]
        b1 = ax.bar(x - 0.2, ref, 0.4, label=perf[0]["reference"]["partition"], color="tab:blue")
        b2 = ax.bar(x + 0.2, rec, 0.4, label=perf[0]["recent"]["partition"], color="tab:orange")
        ax.bar_label(b1, fmt="%.2f", fontsize=8)
        ax.bar_label(b2, fmt="%.2f", fontsize=8)
        ax.set_xticks(x, labels, rotation=15)
        ax.set_title(title)
        ax.axhline(0, color="black", lw=0.6)
    axes[0].legend(loc="lower left")
    fig.suptitle("Historical (reference) vs. recent performance of the pinned baseline models")
    fig.tight_layout()
    return _save(fig, path)


def fig_residual_diagnostics(inputs: ReportInputs, *, model: str, path: Path) -> Path:
    res = next(r for r in inputs.drift_metrics["residuals"] if r["model_label"] == model)
    qs = [k for k in res["reference_summary"] if k.startswith("q")]
    qv = [int(k[1:]) for k in qs]
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.8))
    ax = axes[0]
    ax.plot(qv, [res["reference_summary"][k] for k in qs], marker="o", label="baseline_eval (reference)")
    ax.plot(qv, [res["recent_summary"][k] for k in qs], marker="s", label="recent_diagnostic (recent)")
    ax.axhline(0, color="black", lw=0.6)
    ax.set_xlabel("quantile (%)")
    ax.set_ylabel("residual = predicted − actual")
    ax.set_title(f"Residual quantiles — {model}")
    ax.legend()
    ax2 = axes[1]
    names = ["abs_median", "abs_p90", "abs_p95", "abs_p99"]
    x = np.arange(len(names))
    ax2.bar(x - 0.2, [res["reference_summary"][n] for n in names], 0.4, label="reference")
    ax2.bar(x + 0.2, [res["recent_summary"][n] for n in names], 0.4, label="recent")
    ax2.set_xticks(x, ["|e| median", "|e| p90", "|e| p95", "|e| p99"])
    ax2.set_title("Absolute error quantiles")
    ax2.legend()
    ks = res["ks"]
    stats_txt = (f"mean {res['reference_summary']['mean']:+.2f} → {res['recent_summary']['mean']:+.2f}; "
                 f"std {res['reference_summary']['std']:.2f} → {res['recent_summary']['std']:.2f}; "
                 f"KS D={ks['statistic']:.3f} (n={ks['n_reference']}/{ks['n_recent']}; rows are autocorrelated)")
    fig.suptitle(stats_txt, fontsize=9)
    fig.tight_layout()
    return _save(fig, path)


def fig_baseline_vs_optimized(inputs: ReportInputs, path: Path) -> Path:
    log, fin = inputs.experiment_log, inputs.final_verification
    base_label = log["identity"]["baseline_model"]
    names = [base_label] + [e["experiment_id"] for e in log["experiments"] if e.get("development_metrics")]
    mets = [log["baseline_development_metrics"]] + [e["development_metrics"] for e in log["experiments"]
                                                    if e.get("development_metrics")]
    decisions = {e["experiment_id"]: e["selection"]["decision"] for e in log["experiments"]}
    colors = ["tab:gray"] + ["tab:green" if decisions[n] == "selected" else "tab:red" if decisions[n] == "rejected"
                             else "tab:olive" for n in names[1:]]
    hold = fin.get("holdout", {})
    fig, axes = plt.subplots(2, 3, figsize=(14, 8))
    for col, metric in enumerate(("mae", "rmse", "abs_bias")):
        ax = axes[0, col]
        vals = [abs(m["bias"]) if metric == "abs_bias" else m[metric] for m in mets]
        bars = ax.bar(range(len(names)), vals, color=colors)
        labels = [f"{vals[0]:.3f}"] + [
            f"{v:.3f}\n({improvement_pct(vals[0], v):+.2f}%)" if improvement_pct(vals[0], v) is not None else f"{v:.3f}"
            for v in vals[1:]]
        ax.bar_label(bars, labels=labels, fontsize=8)
        ax.set_ylim(0, max(vals) * 1.18)
        ax.set_xticks(range(len(names)), names, rotation=20, ha="right", fontsize=8)
        ax.set_title(f"Development (baseline_eval): {metric.upper()}")
        ax = axes[1, col]
        if hold.get("accessed") and hold.get("baseline_metrics"):
            b, c = hold["baseline_metrics"], hold["candidate_metrics"]
            hv = [abs(b["bias"]), abs(c["bias"])] if metric == "abs_bias" else [b[metric], c[metric]]
            bars = ax.bar([0, 1], hv, color=["tab:gray", "tab:green"])
            ax.bar_label(bars, fmt="%.3f", fontsize=8)
            ax.set_xticks([0, 1], [base_label, fin["metrics"]["selected_experiment"]], rotation=20, ha="right", fontsize=8)
            ax.set_title(f"Final holdout (recent_holdout): {metric.upper()}")
        else:
            ax.axis("off")
            ax.text(0.5, 0.5, "No final holdout comparison\n(no candidate qualified;\nholdout not accessed)",
                    ha="center", va="center", transform=ax.transAxes)
    fig.suptitle(f"Baseline vs. optimization candidates — outcome: {fin['metrics']['outcome']}  "
                 "(green = selected, red = rejected; % = improvement vs. baseline, positive = better)")
    fig.tight_layout()
    return _save(fig, path)


def fig_forecast_comparison(predictions: pd.DataFrame, cfg: ReportingConfig, *, time_column: str, path: Path) -> Path:
    partition = "recent_holdout" if (predictions["partition"] == "recent_holdout").any() else "baseline_eval"
    df = predictions[predictions["partition"] == partition].copy()
    df[time_column] = pd.to_datetime(df[time_column])
    cols = ["actual", "baseline_prediction"] + (["optimized_prediction"] if df["optimized_prediction"].notna().all() else [])
    agg = _daily_sum(df, time_column, cols)
    fig, ax = plt.subplots(figsize=(11, 4.8))
    styles = {"actual": ("black", "-"), "baseline_prediction": ("tab:blue", "-"), "optimized_prediction": ("tab:green", "--")}
    for c in cols:
        ax.plot(agg.index, agg[c], color=styles[c][0], ls=styles[c][1], lw=1.3, label=c.replace("_", " "))
    ax.set_title(f"Daily totals over all series — {partition}")
    ax.set_ylabel(f"{cfg.target_label} (sum)")
    ax.set_xlabel(cfg.time_label)
    ax.legend(loc="upper left")
    fig.tight_layout()
    return _save(fig, path)


# --------------------------------------------------------------------------- #
# Markdown
# --------------------------------------------------------------------------- #
def _f(x: Any, d: int = 3) -> str:
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return "undefined"
    return f"{x:.{d}f}" if isinstance(x, (int, float)) else str(x)


def render_report(inputs: ReportInputs, metrics: Mapping[str, Any], *, commands: Sequence[str],
                  environment: Mapping[str, Any]) -> str:
    log, sel, fin, diag = inputs.experiment_log, inputs.selection_record, inputs.final_verification, inputs.diagnostic_summary
    ident = log["identity"]
    base_label = ident["baseline_model"].split("@")[0]
    base_eval = inputs.baseline_record["metrics"]["baseline_eval"][base_label]
    outcome = fin["metrics"]["outcome"]
    selected = sel["metrics"]["selected_experiment"]
    perf = {p["model_label"]: p for p in inputs.drift_metrics["performance"]}[base_label]
    hold = fin.get("holdout", {})
    lines = [f"# Forecasting optimization report — `{ident['optimization_run_id']}`", ""]
    lines += ["## Executive Summary", "",
              f"- Baseline: `{ident['baseline_model']}` (run `{ident['baseline_run_id']}`), "
              f"baseline_eval MAE {_f(base_eval['mae'])}.",
              f"- Diagnostic issue (`{ident['diagnostic_run_id']}`): recent-period MAE {_f(perf['reference']['mae'])} → "
              f"{_f(perf['recent']['mae'])}, bias {_f(perf['reference']['bias'], 2)} → {_f(perf['recent']['bias'], 2)} "
              f"(classification: {diag['metrics']['classification'][base_label]}).",
              f"- Objective: test {len(log['experiments'])} predefined hypotheses; select on baseline_eval only.",
              f"- Selected candidate: `{selected}`." if selected else "- No candidate met the selection criteria.",
              f"- Final outcome: **{outcome}**.", ""]
    lines += ["## Original Baseline", "",
              f"- Model `{ident['baseline_model']}`; evaluation partition `baseline_eval`.",
              f"- MAE {_f(base_eval['mae'])}, RMSE {_f(base_eval['rmse'])}, bias {_f(base_eval['bias'])}, "
              f"normalized bias {_f(base_eval['normalized_bias'], 4)}.",
              f"- Baseline preservation: protected files unchanged = {fin['integrity']['unchanged']}.", ""]
    lines += ["## Drift Evidence", "",
              "| Model | MAE ref → recent | RMSE ref → recent | Bias ref → recent | Classification |", "|---|---|---|---|---|"]
    for p in inputs.drift_metrics["performance"]:
        lines.append(f"| {p['model_label']} | {_f(p['reference']['mae'])} → {_f(p['recent']['mae'])} | "
                     f"{_f(p['reference']['rmse'])} → {_f(p['recent']['rmse'])} | {_f(p['reference']['bias'], 2)} → "
                     f"{_f(p['recent']['bias'], 2)} | {diag['metrics']['classification'][p['model_label']]} |")
    lines += ["", f"- Inputs flagged (non-seasonal): {', '.join(diag['feature_drift_overview']['flagged_non_seasonal']) or 'none'}.",
              "- Limitations: " + " ".join(diag["limitations"][:2]), ""]
    lines += ["## Optimization Methodology", "",
              f"- Development partition: `baseline_eval`; primary metric `{sel['selection_rules']['primary_metric']}`; "
              f"qualification requires ≥ {sel['selection_rules']['min_relative_improvement']:.2%} improvement (or the "
              f"hypothesis threshold, if higher) and RMSE increase ≤ {sel['selection_rules']['max_rmse_relative_increase']:.2%}; "
              f"tie-breakers {', '.join(sel['selection_rules']['tie_breakers'])}, then experiment id.",
              "- Candidates train on the baseline's own training rows (train partition only) with the baseline's "
              "fitted feature pipeline; recent_diagnostic targets are never used; recent_holdout is released once, "
              "after the selection record is frozen.", "",
              "| Experiment | Hypothesis | Changed variables | Proposed modification |", "|---|---|---|---|"]
    for e in log["experiments"]:
        lines.append(f"| `{e['experiment_id']}` | {e['hypothesis']['hypothesis_id']} | "
                     f"{', '.join(e['modified_variables'])} | {e['hypothesis']['proposed_modification']} |")
    lines += ["", "## Experiment Results", "",
              "| Experiment | Status | MAE | RMSE | Bias | MAE improvement % | Decision | Reasons |", "|---|---|---|---|---|---|---|---|",
              f"| baseline `{ident['baseline_model']}` | reference | {_f(log['baseline_development_metrics']['mae'])} | "
              f"{_f(log['baseline_development_metrics']['rmse'])} | {_f(log['baseline_development_metrics']['bias'])} | — | — | — |"]
    for e in log["experiments"]:
        m = e.get("development_metrics") or {}
        imp = (e.get("development_comparison") or {}).get("mae", {}).get("improvement_pct")
        lines.append(f"| `{e['experiment_id']}` | {e['status']} | {_f(m.get('mae'))} | {_f(m.get('rmse'))} | "
                     f"{_f(m.get('bias'))} | {_f(imp, 2)} | {e['selection']['decision']} | "
                     f"{'; '.join(e['selection']['reasons'])} |")
    lines += ["", f"- Rationale: {sel['decision_rationale']}", ""]
    lines += ["## Final Verification", ""]
    if hold.get("accessed") and hold.get("comparison"):
        c = hold["comparison"]
        lines += [f"- Holdout `recent_holdout` {hold['window']['start']} → {hold['window']['end']} "
                  f"({hold['observations']} observations), accessed once after the selection record was frozen "
                  f"(sha256 `{fin['selection_record_sha256'][:16]}…`).", "",
                  "| Metric | Baseline | Candidate | Difference (cand − base) | Improvement % |", "|---|---|---|---|---|"]
        for k in ("mae", "rmse", "abs_bias"):
            lines.append(f"| {k} | {_f(c[k]['baseline'])} | {_f(c[k]['candidate'])} | {_f(c[k]['absolute_difference'])} | "
                         f"{_f(c[k]['improvement_pct'], 2)} |")
        lines.append(f"| bias | {_f(c['bias']['baseline'])} | {_f(c['bias']['candidate'])} | "
                     f"{_f(c['bias']['absolute_difference'])} | — |")
    else:
        lines.append("- The holdout was not accessed (no qualifying candidate); it remains untouched.")
    lines += ["", f"- Classification: **{outcome}** — rule: {fin['classification_rules'].get(outcome, '')}.", ""]
    lines += ["## Reproducibility", "",
              f"- Data fingerprint `{ident['data_fingerprint']}`; partition `{ident['partition_fingerprint'][:16]}…`; "
              f"features `{ident['feature_fingerprint'][:16]}…`.",
              f"- Optimization config `{ident['optimization_config_hash'][:16]}…`; baseline config `{ident['baseline_config_hash'][:16]}…`.",
              "- Candidate artifacts: " + ", ".join(
                  f"`{e['candidate_artifact']['name']}@{e['candidate_artifact']['version']}`"
                  for e in log["experiments"] if e.get("candidate_artifact")) + ".",
              f"- Seeds: " + ", ".join(f"{e['experiment_id']}={e['candidate_model']['seed']}" for e in log["experiments"]) + ".",
              f"- Environment: Python {environment.get('python_version')}, " + ", ".join(
                  f"{k} {v}" for k, v in sorted(environment.get("library_versions", {}).items())) + ".",
              "- Commands:", "", "```bash", *commands, "```", ""]
    lines += ["## Limitations & Conclusion", "",
              "- Synthetic data with a single controlled shift; results do not establish real-world performance.",
              "- Candidates were selected on pre-shift data (baseline_eval); the holdout tests one frozen choice once, "
              "so a single comparison carries sampling uncertainty and no confidence interval is claimed.",
              "- Drift p-values are optimistic under autocorrelation; diagnostic evidence motivated, but cannot prove, "
              "the hypotheses.",
              f"- Conclusion: {outcome.replace('_', ' ')}"
              + (f" for `{selected}` against `{ident['baseline_model']}`." if selected else "; the baseline remains preferred."),
              ""]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def file_sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def generate_report(inputs: ReportInputs, cfg: ReportingConfig, *, output_dir: Path, key_columns: Sequence[str],
                    target: str, time_column: str, horizon_days: int, commands: Sequence[str],
                    environment: Mapping[str, Any]) -> dict[str, Path]:
    if not output_dir.exists():
        raise ReportInputError(f"output directory {output_dir} does not exist")
    if not output_dir.is_dir():
        raise ReportInputError(f"output path {output_dir} is not a directory")
    base_model, base_version = inputs.experiment_log["identity"]["baseline_model"].split("@")
    predictions = build_predictions(inputs, key_columns=key_columns, target=target)
    metrics = build_metrics(inputs, predictions)
    out: dict[str, Path] = {}
    out["predictions"] = output_dir / "predictions.csv"
    predictions.to_csv(out["predictions"], index=False, float_format="%.6f", lineterminator="\n")
    out["metrics"] = output_dir / "metrics.json"
    out["metrics"].write_text(json.dumps(metrics, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    fp = {k: output_dir / v for k, v in FIGURES.items()}
    out["actual_vs_predicted"] = fig_actual_vs_predicted(inputs, cfg, model=base_model, version=base_version, target=target,
                                                         time_column=time_column, horizon_days=horizon_days,
                                                         entity_keys=[k for k in key_columns if k != time_column],
                                                         path=fp["actual_vs_predicted"])
    out["model_comparison"] = fig_model_comparison(inputs, fp["model_comparison"])
    out["drift_comparison"] = fig_drift_comparison(inputs, fp["drift_comparison"])
    out["residual_diagnostics"] = fig_residual_diagnostics(inputs, model=cfg.residual_model or base_model,
                                                           path=fp["residual_diagnostics"])
    out["baseline_vs_optimized"] = fig_baseline_vs_optimized(inputs, fp["baseline_vs_optimized"])
    out["forecast_comparison"] = fig_forecast_comparison(predictions, cfg, time_column=time_column,
                                                         path=fp["forecast_comparison"])
    out["report"] = output_dir / "report.md"
    out["report"].write_text(render_report(inputs, metrics, commands=commands, environment=environment), encoding="utf-8")
    return out
