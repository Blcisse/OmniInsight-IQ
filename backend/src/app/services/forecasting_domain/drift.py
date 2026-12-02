"""Read-only drift diagnostics for pinned baseline models.

Compares a reference period (default ``baseline_eval``) with a recent period
(default ``recent_diagnostic``) without fitting, tuning or modifying anything:

- performance drift: MAE / RMSE / bias changes per model (overall and by segment)
- residual distribution drift: two-sample KS on residuals (``predicted - actual``)
- feature distribution drift: PSI (reference-derived bins) and KS for continuous inputs

Statistical notes
-----------------
* Daily panel observations are autocorrelated and clustered by entity, so KS
  p-values computed on row-level samples are optimistic (the effective sample
  size is smaller than the row count). They are therefore paired with an effect
  size floor (minimum KS statistic) and a supporting test on per-period mean
  residuals, and are reported as evidence of a distributional difference, not as
  proof of degradation or of any cause.
* Many tests are run; p-values are Holm-adjusted within each family (residual
  tests across models; feature tests across features) unless disabled.
* PSI bands are conventional heuristics, not significance tests.
* The recent period is never used for any decision beyond these diagnostics.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import joblib
import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict
from scipy import stats

from . import core_bridge
from .config import DriftConfig, ExperimentConfig, PSIConfig, canonical_json
from .contracts import EvaluationResult, EvaluationStage, FeatureKind, PartitionName
from .evaluation import PartitionForecast, evaluate_forecast, forecast_partition, load_pinned_models
from .records import baseline_version, build_identity, execution_metadata

RESIDUAL_DEFINITION = "residual = predicted - actual (post-processed predictions, as used for baseline metrics)"
CLASSIFICATION_RULES: tuple[tuple[str, str], ...] = (
    ("inconclusive_insufficient_evidence", "either period has fewer than thresholds.min_samples observations"),
    ("performance_deterioration_detected", "MAE or RMSE relative increase >= its threshold"),
    ("drift_indicators_detected", "bias magnitude worsened >= threshold, residual KS significant (adjusted p < alpha "
                                  "and statistic >= floor), or feature distribution drift indicator triggered"),
    ("no_material_drift_detected", "none of the rules above triggered"),
)


class DriftDiagnosticError(RuntimeError):
    pass


class BaselineMismatchError(DriftDiagnosticError):
    """The preserved baseline record does not match the pinned models and data being diagnosed."""


class BaselineIntegrityError(DriftDiagnosticError):
    """A protected artifact, record or loaded model changed during diagnostics."""


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------- #
# Statistical primitives
# --------------------------------------------------------------------------- #
def relative_change(reference: float, recent: float, *, min_denominator: float) -> float | None:
    """(recent - reference) / |reference|; ``None`` (undefined) when |reference| < ``min_denominator``."""
    if abs(reference) < min_denominator:
        return None
    return (recent - reference) / abs(reference)


def holm_adjust(pvalues: Mapping[str, float | None]) -> dict[str, float | None]:
    """Holm-Bonferroni step-down adjusted p-values (``None`` entries are passed through)."""
    valid = sorted(((p, k) for k, p in pvalues.items() if p is not None), key=lambda x: (x[0], x[1]))
    m = len(valid)
    out: dict[str, float | None] = {k: None for k, p in pvalues.items() if p is None}
    running = 0.0
    for i, (p, k) in enumerate(valid):
        running = max(running, min(1.0, (m - i) * p))
        out[k] = running
    return out


class KSResult(_Out):
    status: str  # "ok" | "insufficient"
    statistic: float | None
    p_value: float | None
    n_reference: int
    n_recent: int


def ks_two_sample(reference: Any, recent: Any, *, min_samples: int) -> KSResult:
    ref = np.asarray(reference, dtype=float)
    rec = np.asarray(recent, dtype=float)
    ref, rec = ref[np.isfinite(ref)], rec[np.isfinite(rec)]
    if len(ref) < min_samples or len(rec) < min_samples:
        return KSResult(status="insufficient", statistic=None, p_value=None, n_reference=len(ref), n_recent=len(rec))
    res = stats.ks_2samp(ref, rec, alternative="two-sided", method="auto")
    return KSResult(status="ok", statistic=float(res.statistic), p_value=float(res.pvalue),
                    n_reference=len(ref), n_recent=len(rec))


class PSIResult(_Out):
    status: str  # "ok" | "insufficient"
    method: str  # "quantile_bins" | "discrete_levels" | "categorical"
    psi: float | None
    bins: tuple[str, ...]
    reference_fractions: tuple[float, ...]
    recent_fractions: tuple[float, ...]
    missing_rate_reference: float
    missing_rate_recent: float
    unseen_levels: tuple[str, ...] = ()
    unseen_fraction_recent: float = 0.0


def _psi_from_counts(ref_counts: np.ndarray, rec_counts: np.ndarray, eps: float) -> tuple[float, np.ndarray, np.ndarray]:
    """PSI with an epsilon floor on bin fractions (then renormalised) so empty bins stay finite."""
    def frac(c: np.ndarray) -> np.ndarray:
        p = c / c.sum()
        p = np.maximum(p, eps)
        return p / p.sum()

    f_ref, f_rec = frac(ref_counts.astype(float)), frac(rec_counts.astype(float))
    return float(np.sum((f_rec - f_ref) * np.log(f_rec / f_ref))), f_ref, f_rec


def _discrete_psi(ref: pd.Series, rec: pd.Series, cfg: PSIConfig, method: str) -> PSIResult:
    ref_s, rec_s = ref.astype(object).where(ref.notna(), "__missing__"), rec.astype(object).where(rec.notna(), "__missing__")
    ref_levels = sorted({str(v) for v in ref_s})
    unseen = sorted({str(v) for v in rec_s} - set(ref_levels))
    levels = ref_levels + unseen
    ref_c = pd.Series(ref_s.astype(str)).value_counts().reindex(levels, fill_value=0).to_numpy()
    rec_c = pd.Series(rec_s.astype(str)).value_counts().reindex(levels, fill_value=0).to_numpy()
    psi, f_ref, f_rec = _psi_from_counts(ref_c, rec_c, cfg.epsilon)
    unseen_frac = float(rec_c[len(ref_levels):].sum() / max(rec_c.sum(), 1))
    return PSIResult(status="ok", method=method, psi=psi, bins=tuple(levels),
                     reference_fractions=tuple(map(float, f_ref)), recent_fractions=tuple(map(float, f_rec)),
                     missing_rate_reference=float(ref.isna().mean()), missing_rate_recent=float(rec.isna().mean()),
                     unseen_levels=tuple(unseen), unseen_fraction_recent=unseen_frac)


def psi_categorical(reference: pd.Series, recent: pd.Series, cfg: PSIConfig) -> PSIResult:
    """PSI over category labels; missing is its own level; recent-only labels are reported as unseen."""
    return _discrete_psi(pd.Series(reference), pd.Series(recent), cfg, "categorical")


def psi_numeric(reference: pd.Series, recent: pd.Series, cfg: PSIConfig) -> PSIResult:
    """PSI with bin edges taken from reference quantiles only (low-cardinality inputs use their levels)."""
    ref, rec = pd.Series(reference, dtype=float), pd.Series(recent, dtype=float)
    ref_valid = ref.dropna().to_numpy()
    if ref_valid.size == 0 or rec.dropna().size == 0:
        return PSIResult(status="insufficient", method="quantile_bins", psi=None, bins=(), reference_fractions=(),
                         recent_fractions=(), missing_rate_reference=float(ref.isna().mean()),
                         missing_rate_recent=float(rec.isna().mean()))
    if np.unique(ref_valid).size <= cfg.discrete_max_levels:
        return _discrete_psi(ref, rec, cfg, "discrete_levels")
    inner = np.unique(np.quantile(ref_valid, np.linspace(0, 1, cfg.n_bins + 1)[1:-1]))
    edges = np.concatenate([[-np.inf], inner, [np.inf]])
    labels = [f"({edges[i]:.6g}, {edges[i + 1]:.6g}]" for i in range(len(edges) - 1)]

    def counts(s: pd.Series) -> np.ndarray:
        valid = s.dropna().to_numpy()
        idx = np.searchsorted(inner, valid, side="left")  # bin i covers (edges[i], edges[i+1]]
        c = np.bincount(idx, minlength=len(labels)).astype(float)
        return np.append(c, s.isna().sum())

    ref_c, rec_c = counts(ref), counts(rec)
    if ref_c[-1] == 0 and rec_c[-1] == 0:
        ref_c, rec_c = ref_c[:-1], rec_c[:-1]
    else:
        labels = labels + ["__missing__"]
    psi, f_ref, f_rec = _psi_from_counts(ref_c, rec_c, cfg.epsilon)
    return PSIResult(status="ok", method="quantile_bins", psi=psi, bins=tuple(labels),
                     reference_fractions=tuple(map(float, f_ref)), recent_fractions=tuple(map(float, f_rec)),
                     missing_rate_reference=float(ref.isna().mean()), missing_rate_recent=float(rec.isna().mean()))


def psi_band(psi: float | None, *, moderate: float, major: float) -> str:
    if psi is None:
        return "undefined"
    return "major" if psi >= major else "moderate" if psi >= moderate else "stable"


# --------------------------------------------------------------------------- #
# Result contracts
# --------------------------------------------------------------------------- #
class PeriodMetrics(_Out):
    partition: PartitionName
    n_observations: int
    period_start: str
    period_end: str
    mae: float
    rmse: float
    bias: float
    normalized_bias: float | None
    r2: float | None


class MetricChange(_Out):
    reference: float
    recent: float
    absolute_change: float
    relative_change: float | None
    relative_change_defined: bool


class BiasChange(_Out):
    reference_bias: float
    recent_bias: float
    bias_delta: float
    reference_abs_bias: float
    recent_abs_bias: float
    abs_bias_change: float
    reference_normalized_bias: float | None
    recent_normalized_bias: float | None
    abs_normalized_bias_change: float | None
    direction_changed: bool
    magnitude_worsened: bool


class PerformanceDrift(_Out):
    model_label: str
    reference: PeriodMetrics
    recent: PeriodMetrics
    mae: MetricChange
    rmse: MetricChange
    bias: BiasChange


class ResidualDiagnostics(_Out):
    model_label: str
    reference_summary: dict[str, float]
    recent_summary: dict[str, float]
    ks: KSResult
    ks_p_adjusted: float | None
    ks_significant: bool
    period_mean_ks: KSResult
    tail: dict[str, float]


class SegmentDiagnostic(_Out):
    model_label: str
    dimension: str
    segment: str
    n_reference: int
    n_recent: int
    mae_reference: float
    mae_recent: float
    mae_relative_change: float | None
    bias_reference: float
    bias_recent: float


class FeatureDrift(_Out):
    feature: str
    kind: str
    seasonal: bool
    psi: PSIResult
    psi_band: str
    ks: KSResult | None
    ks_p_adjusted: float | None
    ks_significant: bool
    reference_stats: dict[str, float | None]
    recent_stats: dict[str, float | None]
    flagged: bool
    counts_toward_indicator: bool


class Indicator(_Out):
    name: str
    category: str  # performance | residual | feature
    triggered: bool
    rule: str
    evidence: dict[str, Any]


class ModelDiagnosticSummary(_Out):
    model_label: str
    artifact_version: str
    classification: str
    indicators: tuple[Indicator, ...]
    limitations: tuple[str, ...]


# --------------------------------------------------------------------------- #
# Performance, residual and segment analysis
# --------------------------------------------------------------------------- #
def _period(res: EvaluationResult) -> PeriodMetrics:
    m = res.metrics
    return PeriodMetrics(partition=res.partition, n_observations=res.n_observations,
                         period_start=res.period_start.isoformat(), period_end=res.period_end.isoformat(),
                         mae=m.mae, rmse=m.rmse, bias=m.bias, normalized_bias=m.normalized_bias, r2=m.r2)


def _change(ref: float, rec: float, min_den: float) -> MetricChange:
    rel = relative_change(ref, rec, min_denominator=min_den)
    return MetricChange(reference=ref, recent=rec, absolute_change=rec - ref, relative_change=rel,
                        relative_change_defined=rel is not None)


def performance_drift(ref: EvaluationResult, rec: EvaluationResult, cfg: DriftConfig) -> PerformanceDrift:
    if ref.model_label != rec.model_label:
        raise ValueError("reference and recent results belong to different models")
    md = cfg.thresholds.relative_change_min_denominator
    rb, cb = ref.metrics.bias, rec.metrics.bias
    rn, cn = ref.metrics.normalized_bias, rec.metrics.normalized_bias
    abs_norm_change = None if rn is None or cn is None else abs(cn) - abs(rn)
    bias = BiasChange(
        reference_bias=rb, recent_bias=cb, bias_delta=cb - rb,
        reference_abs_bias=abs(rb), recent_abs_bias=abs(cb), abs_bias_change=abs(cb) - abs(rb),
        reference_normalized_bias=rn, recent_normalized_bias=cn, abs_normalized_bias_change=abs_norm_change,
        direction_changed=bool(np.sign(rb) != np.sign(cb) and rb != 0 and cb != 0),
        magnitude_worsened=abs(cb) > abs(rb),
    )
    return PerformanceDrift(model_label=ref.model_label, reference=_period(ref), recent=_period(rec),
                            mae=_change(ref.metrics.mae, rec.metrics.mae, md),
                            rmse=_change(ref.metrics.rmse, rec.metrics.rmse, md), bias=bias)


def _summary(residuals: np.ndarray) -> dict[str, float]:
    a = np.abs(residuals)
    out = {"mean": float(residuals.mean()), "std": float(residuals.std(ddof=1)) if len(residuals) > 1 else 0.0}
    for q in (0.01, 0.05, 0.25, 0.5, 0.75, 0.95, 0.99):
        out[f"q{int(round(q * 100)):02d}"] = float(np.quantile(residuals, q))
    out.update({"abs_mean": float(a.mean()), "abs_median": float(np.median(a)),
                "abs_p90": float(np.quantile(a, 0.9)), "abs_p95": float(np.quantile(a, 0.95)),
                "abs_p99": float(np.quantile(a, 0.99))})
    return out


def _residuals(fc: PartitionForecast, label: str) -> np.ndarray:
    return fc.predictions(label) - fc.actual


def _period_means(fc: PartitionForecast, label: str, period_days: int) -> np.ndarray:
    t = pd.to_datetime(fc.frame[fc.key_columns[-1]])
    idx = (t - t.min()).dt.days // period_days if period_days > 1 else (t - t.min()).dt.days
    return pd.Series(_residuals(fc, label)).groupby(idx.to_numpy()).mean().to_numpy()


def residual_diagnostics(ref_fc: PartitionForecast, rec_fc: PartitionForecast, label: str,
                         cfg: DriftConfig) -> tuple[dict[str, Any], KSResult]:
    r_ref, r_rec = _residuals(ref_fc, label), _residuals(rec_fc, label)
    ks = ks_two_sample(r_ref, r_rec, min_samples=cfg.thresholds.min_samples)
    # supporting test on daily mean residuals (far fewer, less dependent observations)
    period_ks = ks_two_sample(_period_means(ref_fc, label, 1), _period_means(rec_fc, label, 1), min_samples=10)
    tail = {}
    a_ref, a_rec = np.abs(r_ref), np.abs(r_rec)
    for q in cfg.segmentation.error_quantiles:
        thr = float(np.quantile(a_ref, q))
        tail[f"reference_abs_error_q{int(round(q * 100)):02d}"] = thr
        tail[f"recent_share_above_reference_q{int(round(q * 100)):02d}"] = float((a_rec > thr).mean())
        tail[f"expected_share_above_q{int(round(q * 100)):02d}"] = float(1 - q)
    return {"reference_summary": _summary(r_ref), "recent_summary": _summary(r_rec),
            "period_mean_ks": period_ks, "tail": tail}, ks


def segment_diagnostics(ref_fc: PartitionForecast, rec_fc: PartitionForecast, ref_frame: pd.DataFrame,
                        rec_frame: pd.DataFrame, label: str, dimensions: Sequence[str], cfg: DriftConfig,
                        time_column: str) -> list[SegmentDiagnostic]:
    """Per-segment MAE and bias for each dimension, plus fixed-length time periods."""
    out: list[SegmentDiagnostic] = []
    md = cfg.thresholds.relative_change_min_denominator
    min_n = cfg.segmentation.min_segment_size

    def frame(fc: PartitionForecast, src: pd.DataFrame) -> pd.DataFrame:
        f = src.reset_index(drop=True).loc[:, [c for c in dimensions if c in src.columns]].copy()
        f["__res"] = _residuals(fc, label)
        t = pd.to_datetime(src.reset_index(drop=True)[time_column])
        f["__period"] = ((t - t.min()).dt.days // cfg.segmentation.time_period_days).map(lambda i: f"period_{i:02d}")
        return f

    fr, fc_ = frame(ref_fc, ref_frame), frame(rec_fc, rec_frame)
    for dim in [*dimensions, "__period"]:
        if dim not in fr.columns or dim not in fc_.columns:
            continue
        g_ref = fr.groupby(fr[dim].astype(str))["__res"]
        g_rec = fc_.groupby(fc_[dim].astype(str))["__res"]
        for seg in sorted(set(g_ref.groups) & set(g_rec.groups)):
            a, b = g_ref.get_group(seg).to_numpy(), g_rec.get_group(seg).to_numpy()
            if len(a) < min_n or len(b) < min_n:
                continue
            mae_a, mae_b = float(np.abs(a).mean()), float(np.abs(b).mean())
            out.append(SegmentDiagnostic(
                model_label=label, dimension="time_period" if dim == "__period" else dim, segment=seg,
                n_reference=len(a), n_recent=len(b), mae_reference=mae_a, mae_recent=mae_b,
                mae_relative_change=relative_change(mae_a, mae_b, min_denominator=md),
                bias_reference=float(a.mean()), bias_recent=float(b.mean()),
            ))
    return out


# --------------------------------------------------------------------------- #
# Feature drift
# --------------------------------------------------------------------------- #
def _stats(s: pd.Series) -> dict[str, float | None]:
    v = pd.to_numeric(s, errors="coerce")
    valid = v.dropna()
    f = lambda x: None if x is None or not math.isfinite(x) else float(x)  # noqa: E731
    return {"mean": f(valid.mean()) if len(valid) else None, "std": f(valid.std()) if len(valid) > 1 else None,
            "median": f(valid.median()) if len(valid) else None, "missing_rate": float(v.isna().mean())}


def feature_drift(ref: pd.DataFrame, rec: pd.DataFrame, features: Sequence[tuple[str, FeatureKind]],
                  cfg: DriftConfig) -> list[FeatureDrift]:
    th, seasonal = cfg.thresholds, set(cfg.seasonal_features)
    staged = []
    for name, kind in features:
        if kind == FeatureKind.CATEGORICAL:
            psi = psi_categorical(ref[name], rec[name], cfg.psi)
            ks = None  # KS is not applied to arbitrary category codes
        else:
            psi = psi_numeric(ref[name], rec[name], cfg.psi)
            ks = None if psi.method == "discrete_levels" else ks_two_sample(ref[name], rec[name],
                                                                           min_samples=th.min_samples)
        staged.append((name, kind, psi, ks))
    raw_p = {n: (ks.p_value if ks is not None else None) for n, _, _, ks in staged}
    adj = holm_adjust(raw_p) if cfg.multiple_testing == "holm" else raw_p
    out = []
    for name, kind, psi, ks in staged:
        band = psi_band(psi.psi, moderate=th.psi_moderate, major=th.psi_major)
        ks_sig = bool(ks is not None and ks.status == "ok" and adj[name] is not None
                      and adj[name] < th.feature_ks_alpha and (ks.statistic or 0) >= th.feature_ks_min_statistic)
        flagged = band == "major" or ks_sig
        out.append(FeatureDrift(
            feature=name, kind=kind.value, seasonal=name in seasonal, psi=psi, psi_band=band, ks=ks,
            ks_p_adjusted=adj[name], ks_significant=ks_sig,
            reference_stats=_stats(ref[name]) if kind != FeatureKind.CATEGORICAL else {"missing_rate": float(ref[name].isna().mean())},
            recent_stats=_stats(rec[name]) if kind != FeatureKind.CATEGORICAL else {"missing_rate": float(rec[name].isna().mean())},
            flagged=flagged, counts_toward_indicator=flagged and name not in seasonal,
        ))
    return out


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #
def classify_model(perf: PerformanceDrift, residual: ResidualDiagnostics, features: Sequence[FeatureDrift],
                   cfg: DriftConfig) -> tuple[str, list[Indicator]]:
    th = cfg.thresholds
    insufficient = min(perf.reference.n_observations, perf.recent.n_observations) < th.min_samples
    mae_rel, rmse_rel = perf.mae.relative_change, perf.rmse.relative_change
    bias_change = perf.bias.abs_normalized_bias_change
    drifted = [f.feature for f in features if f.counts_toward_indicator]
    indicators = [
        Indicator(name="mae_deterioration", category="performance",
                  triggered=mae_rel is not None and mae_rel >= th.mae_relative_increase,
                  rule=f"relative MAE change >= {th.mae_relative_increase}",
                  evidence={"relative_change": mae_rel, "reference": perf.mae.reference, "recent": perf.mae.recent}),
        Indicator(name="rmse_deterioration", category="performance",
                  triggered=rmse_rel is not None and rmse_rel >= th.rmse_relative_increase,
                  rule=f"relative RMSE change >= {th.rmse_relative_increase}",
                  evidence={"relative_change": rmse_rel, "reference": perf.rmse.reference, "recent": perf.rmse.recent}),
        Indicator(name="bias_magnitude_worsened", category="performance",
                  triggered=bias_change is not None and bias_change >= th.abs_normalized_bias_increase,
                  rule=f"|normalized bias| increase >= {th.abs_normalized_bias_increase}",
                  evidence={"abs_normalized_bias_change": bias_change, "reference_bias": perf.bias.reference_bias,
                            "recent_bias": perf.bias.recent_bias, "direction_changed": perf.bias.direction_changed}),
        Indicator(name="residual_distribution_shift", category="residual", triggered=residual.ks_significant,
                  rule=f"Holm-adjusted KS p < {th.residual_ks_alpha} and KS statistic >= {th.residual_ks_min_statistic}",
                  evidence={"statistic": residual.ks.statistic, "p_value": residual.ks.p_value,
                            "p_adjusted": residual.ks_p_adjusted}),
        Indicator(name="feature_distribution_shift", category="feature", triggered=bool(drifted),
                  rule=f"non-seasonal input with PSI >= {th.psi_major} or significant KS "
                       f"(adjusted p < {th.feature_ks_alpha}, statistic >= {th.feature_ks_min_statistic})",
                  evidence={"features": drifted}),
    ]
    by = {i.name: i.triggered for i in indicators}
    if insufficient:
        cls = "inconclusive_insufficient_evidence"
    elif by["mae_deterioration"] or by["rmse_deterioration"]:
        cls = "performance_deterioration_detected"
    elif by["bias_magnitude_worsened"] or by["residual_distribution_shift"] or by["feature_distribution_shift"]:
        cls = "drift_indicators_detected"
    else:
        cls = "no_material_drift_detected"
    return cls, indicators


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class DriftRun:
    identity: dict[str, Any]
    summary: dict[str, Any]
    drift_metrics: dict[str, Any]
    feature_drift: dict[str, Any]
    markdown: str


def drift_config_hash(cfg: DriftConfig) -> str:
    return hashlib.sha256(canonical_json(cfg.model_dump(mode="json")).encode("utf-8")).hexdigest()


def file_digests(paths: Sequence[Path]) -> dict[str, str]:
    out = {}
    for p in sorted(paths):
        out[p.name] = hashlib.sha256(Path(p).read_bytes()).hexdigest()
    return out


def run_drift_diagnostics(
    prepared: Any,
    baseline_config: ExperimentConfig,
    drift_config: DriftConfig,
    *,
    models_dir: Path,
    config_hash: str,
    baseline_record: Mapping[str, Any],
    protected_files: Sequence[Path],
) -> DriftRun:
    """Diagnose pinned baseline models on the reference and recent periods (read-only)."""
    started = datetime.now(timezone.utc)
    cfg = drift_config
    if baseline_version(baseline_config.models) != cfg.baseline_version:
        raise BaselineMismatchError(f"drift config targets {cfg.baseline_version!r}, baseline config defines "
                                    f"{baseline_version(baseline_config.models)!r}")
    identity = build_identity(baseline_config, prepared, config_hash)
    if baseline_record.get("identity") != identity:
        raise BaselineMismatchError("the preserved baseline record does not match this baseline run identity")
    refs = tuple(m.artifact_ref() for m in baseline_config.models)
    artifacts_before = {f"{r.name}@{r.version}": core_bridge.artifact_digest(models_dir, r) for r in refs}
    records_before = file_digests(protected_files)
    trained = load_pinned_models(prepared, baseline_config, models_dir=models_dir, identity=identity)
    objects_before = {t.spec.instance_label: joblib.hash(t) for t in trained}

    spec, ev = prepared.spec, baseline_config.evaluation
    ref_name, rec_name = PartitionName(cfg.reference_partition), PartitionName(cfg.recent_partition)
    ref_frame, rec_frame = prepared.partitions.get(ref_name), prepared.partitions.get(rec_name)
    ref_fc = forecast_partition(trained, ref_frame, spec=spec, partition=ref_name, postprocessing=ev.postprocessing)
    rec_fc = forecast_partition(trained, rec_frame, spec=spec, partition=rec_name, postprocessing=ev.postprocessing)
    artifacts = {r.name: r for r in refs}
    ref_res = evaluate_forecast(ref_fc, stage=EvaluationStage.DIAGNOSTIC, artifacts=artifacts, config=ev)
    rec_res = evaluate_forecast(rec_fc, stage=EvaluationStage.DIAGNOSTIC, artifacts=artifacts, config=ev)

    # Consistency with the preserved CD3 record (reference period re-predicted read-only).
    stored = baseline_record.get("metrics", {}).get(ref_name.value)
    consistency = {"checked": stored is not None, "max_abs_difference": None}
    if stored is not None:
        diffs = [abs(stored[r.model_label][k] - getattr(r.metrics, k)) for r in ref_res for k in ("mae", "rmse", "bias")]
        consistency["max_abs_difference"] = max(diffs)
        if max(diffs) > 1e-6:
            raise BaselineMismatchError(f"re-predicted {ref_name.value} metrics differ from the preserved record "
                                        f"(max difference {max(diffs):.3g})")

    dims = [*spec.entity_keys, *cfg.segmentation.segment_columns]
    missing_dims = [d for d in cfg.segmentation.segment_columns if d not in ref_frame.columns]
    if missing_dims:
        raise DriftDiagnosticError(f"segment columns not present in the data: {missing_dims}")
    unknown_seasonal = sorted(set(cfg.seasonal_features) - set(prepared.model_feature_names))
    if unknown_seasonal:
        raise DriftDiagnosticError(f"seasonal_features are not model features: {unknown_seasonal}")

    performance = {r.model_label: performance_drift(r, c, cfg) for r, c in zip(ref_res, rec_res)}
    staged, raw_p = {}, {}
    for label in ref_fc.model_labels:
        extra, ks = residual_diagnostics(ref_fc, rec_fc, label, cfg)
        staged[label], raw_p[label] = (extra, ks), ks.p_value
    adj = holm_adjust(raw_p) if cfg.multiple_testing == "holm" else raw_p
    residuals = {}
    for label, (extra, ks) in staged.items():
        sig = bool(ks.status == "ok" and adj[label] is not None and adj[label] < cfg.thresholds.residual_ks_alpha
                   and (ks.statistic or 0) >= cfg.thresholds.residual_ks_min_statistic)
        residuals[label] = ResidualDiagnostics(model_label=label, ks=ks, ks_p_adjusted=adj[label], ks_significant=sig,
                                               **extra)
    segments = [s for label in ref_fc.model_labels for s in segment_diagnostics(
        ref_fc, rec_fc, ref_frame, rec_frame, label, dims, cfg, spec.time_column)]
    features = feature_drift(ref_frame, rec_frame, [(f.name, f.kind) for f in prepared.model_features], cfg)

    summaries = []
    for spec_m in baseline_config.models:
        label = spec_m.instance_label
        cls, inds = classify_model(performance[label], residuals[label], features, cfg)
        summaries.append(ModelDiagnosticSummary(
            model_label=label, artifact_version=spec_m.artifact_version or "", classification=cls,
            indicators=tuple(inds), limitations=LIMITATIONS))

    # Integrity: nothing protected changed, nothing was refitted, the holdout was never read.
    artifacts_after = {f"{r.name}@{r.version}": core_bridge.artifact_digest(models_dir, r) for r in refs}
    records_after = file_digests(protected_files)
    objects_after = {t.spec.instance_label: joblib.hash(t) for t in trained}
    if artifacts_after != artifacts_before or records_after != records_before or objects_after != objects_before:
        raise BaselineIntegrityError("a protected artifact, record or loaded model changed during diagnostics")
    if prepared.partitions.holdout_accessed:
        raise BaselineIntegrityError("recent_holdout was accessed during diagnostics")

    diag_run_id = f"{cfg.diagnostic_id}-{cfg.diagnostic_version}"
    d_identity = {
        "diagnostic_run_id": diag_run_id,
        "diagnostic_id": cfg.diagnostic_id,
        "diagnostic_version": cfg.diagnostic_version,
        "diagnostic_config_hash": drift_config_hash(cfg),
        "baseline_run_id": identity["run_id"],
        "baseline_config_hash": identity["config_hash"],
        "data_fingerprint": identity["data_fingerprint"],
        "partition_fingerprint": identity["partition_fingerprint"],
        "feature_fingerprint": identity["feature_fingerprint"],
        "reference_partition": ref_name.value,
        "recent_partition": rec_name.value,
        "reference_window": prepared.partition_spec.window(ref_name).model_dump(mode="json"),
        "recent_window": prepared.partition_spec.window(rec_name).model_dump(mode="json"),
        "models": [f"{r.name}@{r.version}" for r in refs],
    }
    integrity = {
        "artifact_sha256_before": artifacts_before, "artifact_sha256_after": artifacts_after,
        "protected_record_sha256_before": records_before, "protected_record_sha256_after": records_after,
        "loaded_model_hash_before": objects_before, "loaded_model_hash_after": objects_after,
        "artifacts_unchanged": True, "protected_records_unchanged": True, "models_not_refitted": True,
        "holdout_accessed": False,
        "partitions_read": sorted({ref_name.value, rec_name.value}),
        "reference_metrics_consistent_with_baseline_record": consistency,
    }
    compact = {
        "classification": {s.model_label: s.classification for s in summaries},
        "performance": {k: {"mae": [v.mae.reference, v.mae.recent], "rmse": [v.rmse.reference, v.rmse.recent],
                            "bias": [v.bias.reference_bias, v.bias.recent_bias]} for k, v in performance.items()},
        "residual_ks": {k: [v.ks.statistic, v.ks.p_value] for k, v in residuals.items()},
        "feature_psi": {f.feature: f.psi.psi for f in features},
        "indicators": {s.model_label: {i.name: i.triggered for i in s.indicators} for s in summaries},
    }
    summary = {
        "record_type": "drift_diagnostic",
        "identity": d_identity,
        "metrics": compact,
        "residual_definition": RESIDUAL_DEFINITION,
        "thresholds": cfg.thresholds.model_dump(mode="json"),
        "psi_config": cfg.psi.model_dump(mode="json"),
        "multiple_testing": cfg.multiple_testing,
        "classification_rules": [{"classification": c, "rule": r} for c, r in CLASSIFICATION_RULES],
        "models": [s.model_dump(mode="json") for s in summaries],
        "feature_drift_overview": {
            "flagged_non_seasonal": [f.feature for f in features if f.counts_toward_indicator],
            "flagged_seasonal": [f.feature for f in features if f.flagged and f.seasonal],
            "psi_major": [f.feature for f in features if f.psi_band == "major"],
            "psi_moderate": [f.feature for f in features if f.psi_band == "moderate"],
        },
        "integrity": integrity,
        "limitations": list(LIMITATIONS),
        "execution": execution_metadata(started, datetime.now(timezone.utc)),
    }
    drift_metrics = {
        "identity": d_identity,
        "residual_definition": RESIDUAL_DEFINITION,
        "performance": [p.model_dump(mode="json") for p in performance.values()],
        "residuals": [r.model_dump(mode="json") for r in residuals.values()],
        "segments": [s.model_dump(mode="json") for s in segments],
    }
    feature_record = {"identity": d_identity, "features": [f.model_dump(mode="json") for f in features]}
    return DriftRun(d_identity, summary, drift_metrics, feature_record,
                    render_markdown(d_identity, performance, residuals, features, summaries, cfg))


LIMITATIONS: tuple[str, ...] = (
    "Row-level observations are autocorrelated and clustered by entity; KS p-values are optimistic and are "
    "reported with an effect-size floor and a supporting test on daily mean residuals.",
    "Significant tests indicate distributional differences, not causes and not, by themselves, degradation.",
    "Holm adjustment is applied within the residual and feature test families; segment-level results are exploratory.",
    "PSI bands (0.10 / 0.25) are conventional heuristics, not significance tests.",
    "Reference and recent periods cover different calendar months; inputs listed as seasonal differ by construction "
    "and do not count toward the feature drift indicator.",
)


def render_markdown(identity: Mapping[str, Any], performance: Mapping[str, PerformanceDrift],
                    residuals: Mapping[str, ResidualDiagnostics], features: Sequence[FeatureDrift],
                    summaries: Sequence[ModelDiagnosticSummary], cfg: DriftConfig) -> str:
    def f(x: float | None, d: int = 4) -> str:
        return "undefined" if x is None else f"{x:.{d}f}"

    lines = [
        f"# Drift diagnostic `{identity['diagnostic_run_id']}`",
        "",
        f"- Baseline run: `{identity['baseline_run_id']}` ({', '.join(identity['models'])})",
        f"- Reference: `{identity['reference_partition']}` {identity['reference_window']['start']} → "
        f"{identity['reference_window']['end']}; recent: `{identity['recent_partition']}` "
        f"{identity['recent_window']['start']} → {identity['recent_window']['end']}",
        f"- Data fingerprint `{identity['data_fingerprint'][:16]}…`, diagnostic config `{identity['diagnostic_config_hash'][:16]}…`",
        f"- {RESIDUAL_DEFINITION}; positive bias = over-forecasting",
        "",
        "## Model performance",
        "",
        "| Model | Classification | MAE ref → recent (rel.) | RMSE ref → recent (rel.) | Bias ref → recent | Residual KS (p adj.) |",
        "|---|---|---|---|---|---|",
    ]
    cls = {s.model_label: s.classification for s in summaries}
    for label, p in performance.items():
        r = residuals[label]
        lines.append(
            f"| {label} | {cls[label]} | {p.mae.reference:.3f} → {p.mae.recent:.3f} ({f(p.mae.relative_change, 3)}) "
            f"| {p.rmse.reference:.3f} → {p.rmse.recent:.3f} ({f(p.rmse.relative_change, 3)}) "
            f"| {p.bias.reference_bias:+.3f} → {p.bias.recent_bias:+.3f} "
            f"| {f(r.ks.statistic, 3)} ({'%.2e' % r.ks_p_adjusted if r.ks_p_adjusted is not None else 'undefined'}) |"
        )
    top = sorted((x for x in features if x.psi.psi is not None), key=lambda x: -x.psi.psi)[:10]
    lines += ["", "## Largest input distribution shifts (PSI)", "",
              "| Input | PSI | Band | KS stat (p adj.) | Seasonal |", "|---|---|---|---|---|"]
    for x in top:
        ks = "n/a" if x.ks is None or x.ks.statistic is None else f"{x.ks.statistic:.3f} ({x.ks_p_adjusted:.2e})"
        lines.append(f"| {x.feature} | {x.psi.psi:.3f} | {x.psi_band} | {ks} | {'yes' if x.seasonal else 'no'} |")
    lines += ["", "## Limitations", ""] + [f"- {lim}" for lim in LIMITATIONS] + [""]
    return "\n".join(lines)
