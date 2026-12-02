# Forecasting Domain Configuration Guide

Experiments are defined by JSON files under `domains/forecasting/configs/<industry>/` and
validated by `ExperimentConfig` (`forecasting_domain/config.py`). Unknown keys are rejected.
The configuration hash (`config_hash`) is computed after validation, so key order and
explicitly written defaults do not change it.

## 1. Generic sections

| Key | Default | Rules |
|---|---|---|
| `schema_version` | `"1.0"` | Only `"1.0"` is accepted. |
| `experiment_id` | — | Lower snake_case. |
| `task.horizon_days` | `7` | 1–366. |
| `task.min_lag_days` | `max(7, horizon_days)` | Must be `>= max(7, horizon_days)`. |
| `partitions.gap_days` | `7` | Must be `>= max(7, horizon_days)`. |
| `partitions.baseline_eval_days` | `84` | `>= 7` |
| `partitions.recent_diagnostic_days` | `56` | `>= 7` |
| `partitions.recent_holdout_days` | `56` | `>= 7` |
| `partitions.min_train_days` | `365` | Usable train days *after* feature warm-up. |
| `features.target_lags_days` | `[7, 14, 21, 28]` | Every lag `>= min_lag_days`. |
| `features.rolling_windows_days` | `[7, 28, 91]` | Windows end `min_lag_days` before the target date. |
| `features.rolling_statistics` | `["mean", "std"]` | Any of `mean`, `std`, `min`, `max`. |
| `features.calendar_features` | see `config.py` | Calendar parts of the target date. |
| `models` | `[]` | Each entry: `name` (registry key), optional `label`, `params`, `seed`, and a required explicit `artifact_version`. All models of one run share the same `artifact_version`. |
| `training.exclude_incomplete_feature_rows` | `true` | Train rows without complete lag/rolling history (feature warm-up) are not fitted. |
| `evaluation.primary_metric` | `"mae"` | Ranking metric (`mae` or `rmse`). |
| `evaluation.tie_breakers` | `["rmse", "abs_bias"]` | Applied in order; exact ties fall back to the model label. |
| `evaluation.postprocessing` | `"clip_non_negative"` | Applied to raw predictions before metrics; raw values are recorded too. |
| `evaluation.normalized_bias_min_denominator` | `1e-9` | Normalized bias is `null` when mean actual is below this. |
| `evaluation.float_tolerance` | `1e-9` | Tolerance used to verify re-runs against stored records. |
| `artifacts.models_dir` | `domains/forecasting/artifacts/models` | Not committed. |
| `artifacts.results_dir` | `domains/forecasting/results` | Committed evaluation records. |
| `reproducibility.seed` | `42` | Model seed. |
| `implementation` | — | `{"name": <industry>, "params": {...}}`, validated by that implementation. |

Relative paths resolve against the repository root (override with `OIIQ_REPO_ROOT`).

Partitions are laid out backwards from the last date in the data:
`recent_holdout`, gap, `recent_diagnostic`, gap, `baseline_eval`, gap, and `train` takes the
remainder. Preparation fails if `train` is shorter than the feature warm-up plus
`min_train_days`.

### Models

| `name` | Adapter | Preprocessing | Allowed `params` |
|---|---|---|---|
| `random_forest` | `RandomForestRegressor` | none (ordinal category codes, native missing values) | `n_estimators`, `max_depth`, `min_samples_leaf`, `max_features`, `max_samples`, `n_jobs` |
| `hist_gradient_boosting` | `HistGradientBoostingRegressor` | native categorical splits; unknown code → missing; early stopping disabled | `learning_rate`, `max_iter`, `max_depth`, `max_leaf_nodes`, `min_samples_leaf`, `l2_regularization`, `max_bins` |
| `ridge` | `Ridge` | median imputation + `StandardScaler` (numeric), `OneHotEncoder(handle_unknown="ignore", sparse_output=False)` (categorical) | `alpha`, `fit_intercept` |

Unknown keys are rejected. Seeds come only from `seed` (default 42); `random_state` and
`early_stopping` are not accepted as params. Metrics are MAE, RMSE, bias
(`mean(predicted − actual)`, positive = over-forecast), normalized bias (bias / mean actual)
and R².

### Retail baseline hyperparameters (`baseline-v1`)

Fixed, untuned values chosen for reliable accuracy at a run time of under a minute on 4 CPUs:

| Model | Values | Rationale |
|---|---|---|
| random_forest | 100 trees, `max_depth=18`, `min_samples_leaf=10`, `max_features=0.5`, `max_samples=0.3`, `n_jobs=-1` | Row/feature subsampling keeps training ≈10 s and the artifact ≈40 MB; leaf size limits overfitting on noisy daily counts. |
| hist_gradient_boosting | `learning_rate=0.05`, `max_iter=300`, `max_leaf_nodes=31`, `min_samples_leaf=40`, `l2_regularization=1.0` | Conservative learning rate with enough iterations to converge; regularisation for Poisson-like noise. No early stopping (it would use a random split). |
| ridge | `alpha=1.0` | Standard mild regularisation on scaled inputs. |

No hyperparameter search was run for the baseline.

## 2. Retail parameters (`implementation.params`, name `retail`)

| Key | Default | Meaning |
|---|---|---|
| `dataset_name` | — | Folder name for generated data. |
| `exogenous_known_in_advance` | `true` | `true`: price, regular price and promotion are retailer-planned and used for the target date. `false`: they are treated as observed-only and enter models solely as 7-day lags. |
| `features.price_reference_window_days` | `28` | Window for the lagged reference price (`price_vs_reference`). |
| `features.promo_intensity_window_days` | `28` | Window for lagged promotion intensity. |
| `features.holiday_proximity_cap_days` | `30` | Cap for days-to/since-holiday features. |
| `generator.seed` | `20260101` | Dataset seed. |
| `generator.start_date` / `end_date` | `2023-01-01` / `2025-12-31` | Inclusive date range. |
| `generator.n_stores` / `n_products` | `10` / `20` | Panel size. |
| `generator.weekly_promo_probability` | `0.10` | Chance a product runs a chain-wide promotion in a given week. |
| `generator.store_promo_participation` | `0.85` | Chance a store joins a running promotion. |
| `generator.noise_sigma` | `0.25` | Log-normal demand noise. |
| `generator.shift.*` | disabled | Controlled recent-period shift (below). |

### Controlled distribution shift

From `shift.start_date` onward (inclusive) the generator applies:

| Parameter | Baseline config | Effect |
|---|---|---|
| `price_level_multiplier` | `1.06` | Regular prices step up 6 %. |
| `elasticity_multiplier` | `0.7` | Price elasticity is 30 % weaker. |
| `promo_lift_multiplier` | `0.4` | Incremental promotion lift falls to 40 % of its former size. |
| `promo_frequency_multiplier` | `1.5` | Promotions are 50 % more frequent. |
| `demand_level_multiplier` | `0.92` | Underlying demand softens 8 %. |

For synthetic data, preparation enforces that the shift starts after `baseline_eval` ends
and no later than the first day of `recent_diagnostic`. In the baseline configuration it
starts exactly on the first `recent_diagnostic` day (2025-09-04) and continues through
`recent_holdout`.

The generated dataset contains only observable columns:
`date, store_id, product_id, category, regular_price, price, promo, units_sold`.
The latent parameters (per-product elasticity and lift, store factors, shift settings) are
written to the dataset manifest for documentation and dataset tests. They are never features.

## 3. Commands (repository root)

```bash
pip install -r backend/requirements-forecasting.txt
```

Generate the synthetic dataset and its manifest:

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/baseline.json --stage generate
```

Output: `domains/forecasting/data/generated/retail/<dataset_name>/retail_data.csv` and
`manifest.json` (not committed). The command prints the config hash, dataset fingerprint,
partition boundaries and model feature list.

Validate, partition and featurise the generated data (or a user CSV with `--data`):

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/baseline.json --stage prepare
```

Train the configured models on `train` (artifacts are immutable; re-running the same
version is refused):

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/baseline.json --stage train
```

Evaluate the pinned artifact versions on `baseline_eval` and write the baseline record
(re-running verifies the stored record and writes nothing):

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/baseline.json --stage evaluate
```

`train` and `evaluate` first check that the stored dataset's fingerprint matches a fresh
regeneration from the configuration. `--models-dir`, `--results-dir` and `--data-dir`
redirect a run (for example, a reproducibility repeat into a scratch directory). Known
failures exit with code 2 and a JSON error on stderr.

Outputs:

| Path | Committed | Contents |
|---|---|---|
| `domains/forecasting/artifacts/models/<model>/<version>/` | no | `model.joblib` (fitted adapter, model-specific preprocessing and the fitted feature pipeline) and `metadata.json` |
| `domains/forecasting/results/<experiment_id>/<version>/training_record.json` | yes | Identity, training rows, in-sample metrics, artifacts |
| `.../baseline_record.json` | yes | Identity, train and `baseline_eval` metrics, comparison, integrity checks, artifact digests, `RunRecord` |
| `.../model_comparison.json`, `.csv` | yes | Ranked models with fingerprints |
| `.../predictions_baseline_eval.csv` | yes | Keys, actuals, raw and post-processed predictions per model |

Pinned-version inference from Python:

```python
from src.app.services.forecasting_domain.contracts import ArtifactRef
from src.app.services.forecasting_domain.inference import forecast_pinned

forecast = forecast_pinned(
    "domains/forecasting/artifacts/models",
    ArtifactRef(name="hist_gradient_boosting", version="baseline-v1"),
    feature_frame,                      # rows featurised with the same pipeline
    key_columns=["store_id", "product_id", "date"],
    postprocessing="clip_non_negative",
)
```

## Drift diagnostics (`configs/<industry>/drift.json`)

The drift configuration is separate from the baseline configuration, so the baseline's
configuration hash (and therefore its artifact provenance) never changes.

| Key | Default | Meaning |
|---|---|---|
| `diagnostic_id`, `diagnostic_version` | — | Diagnostic run id `<id>-<version>` |
| `baseline_config`, `baseline_version` | — | The pinned baseline to diagnose |
| `reference_partition` / `recent_partition` | `baseline_eval` / `recent_diagnostic` | `recent_holdout` is not allowed |
| `thresholds.mae_relative_increase`, `rmse_relative_increase` | `0.10` | Performance deterioration (10 % worse) |
| `thresholds.abs_normalized_bias_increase` | `0.05` | Bias drift: |bias| / mean actual grows by 5 points |
| `thresholds.residual_ks_alpha` / `residual_ks_min_statistic` | `0.01` / `0.05` | Residual drift: Holm-adjusted p and effect-size floor |
| `thresholds.feature_ks_alpha` / `feature_ks_min_statistic` | `0.01` / `0.10` | Feature KS drift (continuous inputs only) |
| `thresholds.psi_moderate` / `psi_major` | `0.10` / `0.25` | Conventional PSI heuristics |
| `thresholds.min_samples` | `100` | Below this a model is classified inconclusive |
| `psi.n_bins` / `epsilon` / `discrete_max_levels` | `10` / `1e-4` / `12` | Reference-quantile bins; fraction floor; inputs with ≤ 12 reference levels are binned by level |
| `segmentation.segment_columns` | `[]` | Extra segment dimensions (entity keys are always included) |
| `segmentation.time_period_days` / `min_segment_size` | `7` / `100` | Period breakdown; smaller segments are skipped |
| `seasonal_features` | `[]` | Calendar-position inputs excluded from the feature indicator |
| `multiple_testing` | `"holm"` | `holm` or `none` |

The thresholds are a-priori defaults; they were not tuned on the recent period.

Run (read-only; re-running verifies the stored record and writes nothing):

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/drift.json --stage drift
```

The stage requires the baseline artifacts and `baseline_record.json` (it never retrains) and
fails with exit code 2 if they are missing or inconsistent. `--output-dir` redirects the
diagnostic outputs (for a reproducibility repeat).

| Path (`results/<experiment_id>/diagnostics/<diagnostic_run_id>/`) | Contents |
|---|---|
| `diagnostic_summary.json` | Identity, thresholds, rules, per-model indicators and classification, integrity (hashes before/after), limitations |
| `drift_metrics.json` | Reference/recent metrics and changes, residual statistics and KS, tail shares, segment breakdowns |
| `feature_drift.json` | Per-input PSI (bins, fractions), KS, descriptive statistics, flags |
| `diagnostic_summary.md` | Concise human-readable summary |

## Controlled optimization (`configs/<industry>/optimization/<id>.json`)

| Key | Meaning |
|---|---|
| `optimization_id`, `optimization_version` | Run id `<id>-<version>` |
| `baseline_config`, `baseline_version`, `baseline_model` | The pinned baseline and the model being optimized |
| `diagnostic_config` | The drift configuration whose stored results provide the evidence |
| `models_dir` | Candidate artifacts (default `domains/forecasting/artifacts/optimization`, not committed) |
| `selection` | `partition` (`baseline_eval` only), `primary_metric`, `min_relative_improvement` (0.005), `max_rmse_relative_increase` (0.02), `tie_breakers` |
| `verification` | `min_relative_improvement` (0.005) and `regression_threshold` (0.005) for the one-time holdout comparison |
| `reporting` | `target_label`, `time_label`, `representative_entity`, `residual_model` |
| `experiments[]` | `experiment_id`, `hypothesis`, `model` (same estimator family as the baseline, explicit `artifact_version`), optional `feature_exclusions`, `training_weighting` (`none` / `exponential_recency` + `recency_half_life_days`) |

Each `hypothesis` has an id, the observed problem, `supporting_evidence` (checks of the form
`{source, pointer, op, value}` against `diagnostic_summary`, `drift_metrics` or `feature_drift`,
for example `/segments[model_label=m,dimension=d,segment=s]/bias_recent`), the proposed
modification, `declared_changes` (`params`, `seed`, `feature_exclusions`, `training_weighting`),
the evaluation metric and the success threshold. Unsupported evidence or undeclared changes stop
the run before any training. `hist_gradient_boosting` also accepts `loss`
(`squared_error` / `poisson`).

Run:

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/optimization/hgb_drift_response.json --stage optimize
```

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/optimization/hgb_drift_response.json --stage report
```

`optimize` refuses to run again on a finalized output directory. For a reproduction, use
`--output-dir <dir> --candidate-models-dir <dir>`. `report` only reads stored records.

| Output (`results/<experiment_id>/optimization/<id>-<version>/`) | Written by | Contents |
|---|---|---|
| `optimization_experiments.json` | optimize | Every experiment: hypothesis, evidence, changes, controls, artifact, metrics, decision |
| `selection_record.json` | optimize | Frozen pre-holdout selection and methodology |
| `final_verification.json` | optimize | Holdout comparison (or why it was skipped), classification, integrity hashes |
| `development_predictions.csv`, `holdout_predictions.csv` | optimize | Keyed predictions (holdout file only if a candidate qualified) |
| `metrics.json`, `predictions.csv`, `report.md` | report | Summary metrics, unified predictions, technical report |
| `figures/*.png` | report | `actual_vs_predicted`, `model_comparison`, `drift_comparison`, `residual_diagnostics`, `baseline_vs_optimized`, `forecast_comparison` |

`predictions.csv` columns: `run_id, partition, row_order, <entity keys>, <time>, actual,
baseline_prediction, optimized_prediction, baseline_residual, optimized_residual`
(residual = prediction − actual; `optimized_*` empty when no candidate was selected).

Run the isolated test suite:

```bash
python -m pytest backend/tests/forecasting -q
```

## 4. Using a real retail CSV

Required columns: `date`, `store_id`, `product_id`, `price`, `units_sold`.
Optional columns: `category`, `regular_price`, `promo` (0/1).
Other column names can be mapped with `RetailColumnMapping`:

```python
from src.app.services.forecasting_retail.dataset import load_retail_csv
from src.app.services.forecasting_retail.schema import RetailColumnMapping

validated = load_retail_csv(
    "sales.csv",
    mapping=RetailColumnMapping(date="Day", store_id="Shop", product_id="SKU", units_sold="Qty", price="SellPrice"),
)
```

Validation rejects missing required columns, unparseable or time-of-day timestamps,
missing/negative/non-numeric targets, non-0/1 promotion flags and duplicate
store/product/date rows. Missing dates are allowed: lag features read exact calendar
offsets and yield empty values rather than shifting rows.
