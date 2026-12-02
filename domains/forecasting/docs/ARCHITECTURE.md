# Forecasting Domain Architecture

## 1. Layers

```
OIIQ core (unchanged)
  src.ai.model_training.{save_load_model, evaluate_model, dataset_loader}
        ▲  imported only by forecasting_domain/core_bridge.py
        │
forecasting_domain  (industry-agnostic)          backend/src/app/services/forecasting_domain/
        ▲  imported by
        │
forecasting_retail  (retail implementation)      backend/src/app/services/forecasting_retail/
```

Dependencies point one way only. The domain layer works with *entities*, a *time column*, a
*target* and *features*; an industry implementation maps its own columns onto those roles.

## 2. Domain modules

| Module | Responsibility |
|---|---|
| `contracts.py` | Immutable Pydantic contracts: `DatasetSpec`, `FeatureDefinition`, `ForecastTask`, `PartitionWindow`, `PartitionSpec`, `ModelSpec`, `ArtifactRef`, `MetricSet`, `EvaluationResult`, `RunRecord` |
| `config.py` | `ExperimentConfig` loading/validation, deterministic `config_hash`, repository paths, environment capture |
| `core_bridge.py` | The only access to OIIQ core: explicit-version artifact save/load, regression metrics, model ranking, tabular loading |
| `models/base.py` | `ForecastModel` protocol and `BaseForecastModel` template (input validation, fixed feature order, seed) |
| `models/registry.py` | `ModelRegistry`; `build_default_registry()` registers the three scikit-learn adapters |
| `models/sklearn_adapters.py` | `random_forest`, `hist_gradient_boosting`, `ridge` adapters with strict hyperparameter validation and model-specific preprocessing |
| `training.py` | Training pipeline: one shared training matrix from `train` (warm-up rows excluded), fit every model, persist immutable versions, in-sample metrics |
| `evaluation.py` | MAE/RMSE/bias/normalized bias, keyed prediction tables, deterministic model comparison, baseline evaluation from pinned artifacts |
| `drift.py` | Read-only drift diagnostics: reference vs. recent performance, residual KS, feature PSI/KS, segment breakdowns, indicator classification, integrity verification |
| `optimization.py` | Controlled optimization: evidence-verified hypotheses, declared-change checks, candidate training/persistence, `baseline_eval` selection, frozen selection record, one-time holdout verification |
| `reporting.py` | Read-only reporting: `metrics.json`, `predictions.csv`, `report.md` and six headless Matplotlib figures from stored records |
| `records.py` | Run identity (deterministic) vs. execution metadata, immutable record writing and verification |
| `inference.py` | `load_trained_model` / `forecast_pinned` (explicit version), `predict` (never refits), post-processing |
| `data/validation.py` | Schema/type/timestamp/entity/duplicate checks, quality report, dataset fingerprint |
| `data/partitioning.py` | Four-way chronological partition planning and guarded partition access |
| `features/base.py` | `FeatureTransformer` interface, `FeaturePipeline` (train-only fitting), feature availability guard |
| `features/temporal.py` | Calendar, entity-grouped lag and rolling-window features with a leakage floor |
| `features/categorical.py` | Train-only categorical code encoder |
| `preparation.py` | Generic flow: validate → plan partitions → fit features on train → partition |

## 3. Core reuse

| Core utility | Use |
|---|---|
| `save_load_model.save_model` / `load_model` | Reused for artifact persistence. The bridge refuses existing versions and always loads an explicit version (no "latest"). |
| `evaluate_model.evaluate_regression` / `compare_models` | Reused for MAE/RMSE/R² and error-based ranking. |
| `dataset_loader.load_dataset` | Reused for CSV/Parquet/JSON loading. |
| `dataset_loader.train_test_split_df` | **Not used** — random shuffling leaks future data. |
| `preprocess_pipeline.build_preprocess_pipeline` | **Not used** — incompatible with scikit-learn 1.7.1. |
| `ai/forecasting/forecast_inference` | **Not used** — accuracy helper refits loaded models. |

## 4. Temporal integrity rules

- **Horizon and lag floor.** `ForecastTask.horizon_days` defaults to 7.
  `min_lag_days = max(7, horizon_days)`. Every target-derived feature for target time `t` uses
  observations at or before `t − min_lag_days` only.
- **Feature availability.** Each feature declares `static`, `known_in_advance`, `observed` or
  `lagged`. `observed` values (and the target) are never model inputs; they may only enter
  through lag/rolling transformers.
- **Partitions.** `train → baseline_eval → recent_diagnostic → recent_holdout`, strictly ordered,
  non-overlapping, separated by gaps of at least `max(7, horizon_days)` days. Gap rows belong to
  no partition but remain available as feature history.
- **Train-only fitting.** `FeaturePipeline.fit` accepts only the `train` window; stateful
  transformers learn from train rows only.
- **Holdout isolation.** `PartitionedData` refuses access to `recent_holdout` except through
  `release_holdout_for_final_verification(stage=final_verification)`, which is logged.
  `EvaluationResult` rejects holdout evaluations outside the `final_verification` stage, and
  `RunRecord` requires `holdout_accessed=True` for them.

## 5. Training and evaluation flow

```
config → verified dataset (fingerprint vs. regeneration) → validate → partitions → features (fit on train)
      → training matrix (train only, warm-up rows excluded; identical for every model)
      → fit each registered adapter → persist <model>@<version> (refuses existing versions)
      → load pinned versions → check provenance (config, data, partition, feature fingerprints)
      → predict train (in-sample) and baseline_eval → metrics → ranked comparison → baseline record
```

`recent_diagnostic` and `recent_holdout` are not used. Artifact files are hashed before and
after evaluation to prove that loading and predicting do not modify them.

## 6. Drift diagnostics (read-only)

```
drift config → baseline config (pinned version) → verified dataset → partitions
      → hash artifacts + protected baseline records → load pinned models (provenance check)
      → predict reference (baseline_eval) and recent (recent_diagnostic) — no fitting
      → reference metrics must equal the preserved baseline record
      → performance changes, residual KS (+ daily-mean KS), feature PSI/KS, segments
      → indicators → classification → re-hash (must be unchanged) → separate diagnostic records
```

- `recent_holdout` cannot be configured as either period and is never read.
- Indicators are kept distinct: **performance** (MAE/RMSE relative increase, |normalized
  bias| increase), **residual** (Holm-adjusted KS with an effect-size floor) and **feature**
  (non-seasonal input with major PSI or significant KS). Classification precedence:
  inconclusive (too few samples) → performance deterioration → drift indicators → no material drift.
- Inputs listed as `seasonal_features` encode calendar position; they are reported but do not
  count toward the feature indicator, because non-overlapping periods differ by construction.
- Results go to `results/<experiment_id>/diagnostics/<diagnostic_id>-<version>/`, never into the
  baseline directory.

## 7. Controlled optimization and reporting

```
optimization config → baseline config + drift config (pinned versions)
      → check: baseline record identity, diagnostic identity, holdout never accessed
      → verify each hypothesis' evidence claims against the stored diagnostic records
      → derive each candidate's changes; they must equal its declared changes
      → train candidates on the baseline's own train rows; persist <experiment>@<version> (new artifacts only)
      → evaluate baseline + candidates on baseline_eval → predefined selection rules
      → write experiment log + frozen selection record
      → if a candidate qualified: release recent_holdout once; compare pinned baseline vs frozen candidate
      → final verification record (immutable); protected baseline/diagnostic hashes re-verified
report stage → reads those records only → metrics.json, predictions.csv, report.md, figures/*.png
```

- `recent_diagnostic` targets are never read during optimization; diagnostics enter only as
  recorded evidence.
- A finalized run cannot be re-run in place; reproductions go to a separate output directory.
- Outcomes: `verified_improvement`, `no_verified_improvement`, `regression`, `inconclusive`,
  or `no_qualifying_candidate` (holdout left untouched).
- Generic interfaces carry no industry vocabulary; labels and units come from the
  optimization config's `reporting` section.

## 8. Reproducibility

- Configurations are hashed after validation (`config_hash`), so key order and implicit
  defaults do not change the hash.
- Validated datasets are fingerprinted (`dataset_fingerprint`) on canonical sort order and
  dtypes; regenerating or re-loading the same data yields the same fingerprint.
- `RunRecord` captures config hash, data fingerprint, seed, Python and library versions,
  git commit, partition spec, artifact references and evaluations.
- Model artifacts are immutable: a version is written once and loaded by explicit reference.

## 9. Retail implementation

| Module | Responsibility |
|---|---|
| `schema.py` | Canonical retail columns, CSV column mapping, mapping to `DatasetSpec` |
| `calendar.py` | Retail holiday calendar |
| `synthetic.py` | Seeded synthetic demand generator with a controlled recent-period shift |
| `dataset.py` | CSV adapter for generated or user-supplied data, generated-data persistence |
| `features.py` | Retail calendar, price and promotion features; retail feature pipeline |
| `scenarios.py` | Retail experiment scenario built from an `ExperimentConfig`; verified dataset loading |
| `run.py` | Command-line entry point (`generate`, `prepare`, `train`, `evaluate`, `drift`, `optimize`, `report`) |

## 10. Known limitations

- **Synthetic validation only.** One seeded retail scenario with one controlled shift; results do
  not establish real-world performance.
- **Development data precedes the shift.** `baseline_eval` is pre-shift, so optimization
  candidates aimed at post-shift robustness cannot show their benefit during selection; a
  separately authorized post-shift development window would be needed.
- **Statistical tests on panel data.** Row-level KS p-values are optimistic (autocorrelation,
  entity clustering); PSI bands are heuristics; segment results are exploratory.
- **Calendar confounding.** Reference and recent periods are different seasons.
- **Floating-point nondeterminism.** RandomForest with `n_jobs=-1` varies in the last 1–2
  significant digits; model binaries and PNGs are not byte-identical across regenerations.
- **Fingerprints depend on library versions** (pandas hashing); the stack is pinned and recorded
  in every `RunRecord`.
- **Holiday calendar** is US-only; **price and promotion** are assumed planned (known in advance)
  unless `exogenous_known_in_advance` is false.
- **Guards are API-level.** Holdout isolation is enforced by the domain interfaces and audited in
  records; a caller holding the raw dataset could still bypass them.
- **No service integration.** The existing `/api/forecasting` router and dashboard are unchanged
  and do not use this domain.
