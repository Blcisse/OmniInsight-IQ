# Forecasting Domain Runbook

Operational guide for the OIIQ Forecasting Domain. All commands run from the **repository
root**. Configuration and output paths are resolved against the repository root (override with
`OIIQ_REPO_ROOT`), so the working directory only matters for `PYTHONPATH=backend`.

CLI pattern:

```
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config <config> --stage <stage> [options]
```

| Stage | `--config` | Writes |
|---|---|---|
| `generate` | baseline config | `domains/forecasting/data/generated/retail/<dataset>/` (not committed) |
| `prepare` | baseline config | nothing (prints a JSON summary) |
| `train` | baseline config | `artifacts/models/<model>/<version>/`, `results/<exp>/<version>/training_record.json` |
| `evaluate` | baseline config | `results/<exp>/<version>/` baseline record, comparison, predictions |
| `drift` | drift config | `results/<exp>/diagnostics/<id>-<version>/` |
| `optimize` | optimization config | `artifacts/optimization/…`, `results/<exp>/optimization/<id>-<version>/` records |
| `report` | optimization config | `metrics.json`, `predictions.csv`, `report.md`, `figures/*.png` in the same folder |

Overrides: `--data-dir`, `--models-dir`, `--results-dir`, `--candidate-models-dir`, `--output-dir`
(dataset for `generate`, diagnostics for `drift`, run folder for `optimize`/`report`), `--data`
(user CSV for `prepare`). Known failures exit with code **2** and a JSON error on stderr; exit 0
prints a JSON summary with output paths.

---

## 1. Environment

- Python 3.13 (validated with 3.13.18). Pinned stack: pandas 2.2.3, numpy 2.0.0, scipy 1.16.1,
  scikit-learn 1.7.1, joblib 1.5.1, pydantic 2.11.7, matplotlib 3.10.7; pytest ≥ 7.4.
- No database, API server or frontend is needed. No environment variables are required.

```bash
python3 -m venv .venv-forecasting
```

```bash
. .venv-forecasting/bin/activate
```

```bash
pip install -r backend/requirements-forecasting.txt
```

Verify:

```bash
pip check && python -c "import sklearn, pandas, numpy; print(sklearn.__version__, pandas.__version__, numpy.__version__)"
```

```bash
python -m pytest backend/tests/forecasting -q
```

## 2. Dataset

Generate the seeded synthetic dataset (219,200 rows, 10 stores × 20 products, 2023-01-01 →
2025-12-31, controlled shift from 2025-09-04):

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/baseline.json --stage generate
```

- Data: `domains/forecasting/data/generated/retail/retail_synthetic_v1/retail_data.csv`
- Manifest (fingerprint, known generation parameters, partitions): `…/manifest.json`
- Expected dataset fingerprint: `e642fffc646ba3444da387bdca6ffaead5c06ccf6b632ada52786d4f830b9c42`

Validate and inspect partitions/features (or a user CSV with `--data path.csv`):

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/baseline.json --stage prepare
```

`train`, `evaluate`, `drift` and `optimize` re-check the stored CSV against a fresh regeneration
from the config and refuse a mismatch (`DatasetIntegrityError`).

## 3. Models

The committed baseline is `baseline-v1` (`configs/retail/baseline.json`). **Its artifact versions
are immutable**: `train` refuses existing versions, and `evaluate` on existing results only
verifies them (`"baseline_record_status": "verified"`).

Train a baseline in a **fresh namespace** (new `experiment_id` or new `artifact_version` in a
copied config, or separate directories):

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/baseline.json --stage train --models-dir /tmp/fc/models --results-dir /tmp/fc/results
```

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/baseline.json --stage evaluate --models-dir /tmp/fc/models --results-dir /tmp/fc/results
```

A fresh clone has no model binaries (they are git-ignored); run `generate` then `train` to
recreate them before `evaluate`, `drift` or `optimize`. Regenerated binaries are not byte-identical
to earlier ones, but their predictions and records are (see §8).

Pinned inference (never refits; extra columns ignored, missing columns rejected):

```python
from src.app.services.forecasting_domain.contracts import ArtifactRef
from src.app.services.forecasting_domain.inference import forecast_pinned
from src.app.services.forecasting_retail.scenarios import RetailScenario

scenario = RetailScenario.from_file("domains/forecasting/configs/retail/baseline.json")
prepared = scenario.prepare(scenario.load_verified_dataset(), synthetic=True)
forecast = forecast_pinned(
    "domains/forecasting/artifacts/models",
    ArtifactRef(name="hist_gradient_boosting", version="baseline-v1"),
    prepared.partitions.baseline_eval,
    key_columns=["store_id", "product_id", "date"],
    postprocessing="clip_non_negative",
)
```

## 4. Drift diagnostics (read-only)

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/drift.json --stage drift
```

Output: `domains/forecasting/results/retail_baseline/diagnostics/retail_baseline_drift-drift-v1/`

- `diagnostic_summary.md`: start here. Per-model classification, MAE/RMSE/bias changes, residual
  KS, largest PSI shifts, limitations.
- `diagnostic_summary.json` → `models[].indicators`: which rules triggered and with what evidence;
  `integrity`: artifact and record hashes before/after (must be equal).
- `drift_metrics.json`: per-model performance, residual quantiles/tails, segment breakdowns.
- `feature_drift.json`: per-input PSI bins, KS, statistics.

Interpretation: performance deterioration means MAE or RMSE grew ≥ 10 %; drift indicators means
bias, residual or input distributions moved. KS p-values are optimistic (autocorrelated rows);
PSI bands are heuristics; seasonal (calendar) inputs are excluded from the feature indicator.

## 5. Optimization

**Replaying the finalized CD5 experiment is not a new experiment.** The committed run
`retail_hgb_drift_response-opt-v1` is finalized: re-running `optimize` on it is refused
(`ExperimentFinalizedError`). To reproduce it, write to separate directories (§8).

To run a **new** experiment:

1. Copy `configs/retail/optimization/hgb_drift_response.json`, set a new `optimization_id` /
   `optimization_version` and new `artifact_version`s.
2. Write the hypotheses and evidence checks **before** running; evidence must resolve against the
   stored CD4 records and every changed variable must be declared, or the run stops before training.
3. Run `optimize`, then `report`.

Controls enforced by the code: candidates train on the baseline's `train` rows only; selection uses
`baseline_eval` only; `recent_diagnostic` targets are never read; the selection record is frozen
before `recent_holdout` is released, at most once, and only if a candidate qualified.

**Holdout status:** the committed CD5 run found no qualifying candidate, so the retail
`recent_holdout` (2025-11-06 → 2025-12-31) has **never been accessed**. A new experiment that
qualifies a candidate would spend it; a holdout spent once must not guide further changes.
Experiments whose hypotheses target post-shift behaviour need a separately authorized post-shift
development window — `baseline_eval` precedes the shift.

Inspect: `optimization_experiments.json` (every experiment, evidence, changes, decision and
reasons), `selection_record.json` (frozen choice), `final_verification.json` (outcome, holdout
comparison if any, integrity hashes).

## 6. Reporting

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/optimization/hgb_drift_response.json --stage report
```

Reads stored records only (no training, prediction or holdout access), re-verifies protected
hashes and candidate digests, cross-checks metrics against predictions, and writes into
`domains/forecasting/results/retail_baseline/optimization/retail_hgb_drift_response-opt-v1/`:

```bash
ls domains/forecasting/results/retail_baseline/optimization/retail_hgb_drift_response-opt-v1/figures
```

```bash
python -m json.tool domains/forecasting/results/retail_baseline/optimization/retail_hgb_drift_response-opt-v1/metrics.json
```

```bash
head -5 domains/forecasting/results/retail_baseline/optimization/retail_hgb_drift_response-opt-v1/predictions.csv
```

Files open in any editor or viewer (VS Code, Finder, image viewers). Verify integrity against
the recorded hashes:

```bash
python -c "import json;print(json.load(open('domains/forecasting/results/retail_baseline/baseline-v1/baseline_record.json'))['artifacts'])"
```

## 7. Testing and troubleshooting

```bash
python -m pytest backend/tests/forecasting -q
```

The suite (≈1.5 min) includes full-scale end-to-end replays of CD3–CD5 in temporary directories
and a small full-lifecycle integration test; it never writes into the repository.

| Symptom | Cause / fix |
|---|---|
| `ModuleNotFoundError: src` | Run from the repo root with `PYTHONPATH=backend`. |
| `FileNotFoundError … run the 'generate' stage first` | Generate the dataset (or pass `--data-dir`). |
| `… CD3 baseline and CD4 diagnostics are required (not rebuilt)` | Run `train`/`evaluate`/`drift` for that baseline, or point `--results-dir`/`--models-dir` at them. |
| `ArtifactExistsError` | The version exists and is immutable; use a new version or directory. |
| `ArtifactProvenanceError` / `BaselineMismatchError` | Config, data or artifacts belong to a different run; check the config hash and fingerprints. |
| `ExperimentFinalizedError` | Reproduce into `--output-dir`/`--candidate-models-dir` elsewhere. |
| `ReportInputError` | A required record is missing or unreadable; run `optimize` first or restore the file. |
| pandas/scikit-learn errors on import | Install exactly `backend/requirements-forecasting.txt`; `pip check`. |
| `PytestDeprecationWarning … asyncio` | Comes from the repo-wide `pytest.ini`; harmless. |

The unrelated legacy suite (`python -m pytest backend/src/app/tests tests/ai`) has 29
pre-existing failures (route prefix, missing DB, optional packages) — identical before and after
the Forecasting Domain was added.

## 8. Reproducibility

Reproduce the whole chain without touching committed results (≈1 min):

```bash
R=/tmp/fc-replay; C=domains/forecasting/configs/retail
```

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config $C/baseline.json --stage generate --output-dir $R/data
```

```bash
for s in train evaluate; do PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config $C/baseline.json --stage $s --data-dir $R/data --models-dir $R/models --results-dir $R/results; done
```

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config $C/drift.json --stage drift --data-dir $R/data --models-dir $R/models --results-dir $R/results
```

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config $C/optimization/hgb_drift_response.json --stage optimize --data-dir $R/data --models-dir $R/models --results-dir $R/results --candidate-models-dir $R/cand
```

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config $C/optimization/hgb_drift_response.json --stage report --models-dir $R/models --results-dir $R/results --candidate-models-dir $R/cand
```

Compare with the committed records (deterministic `identity` and `metrics` sections; timestamps
and environment under `execution` are expected to differ):

```bash
PYTHONPATH=backend python -c "import json,sys; from src.app.services.forecasting_domain.records import compare_records as c; a='domains/forecasting/results/retail_baseline/'; b='/tmp/fc-replay/results/retail_baseline/'; [print(f, c(json.load(open(a+f)), json.load(open(b+f)), 1e-9) or 'equal') for f in ['baseline-v1/baseline_record.json','diagnostics/retail_baseline_drift-drift-v1/diagnostic_summary.json','optimization/retail_hgb_drift_response-opt-v1/final_verification.json']]"
```

Known nondeterminism: RandomForest predicts with `n_jobs=-1`, so sums over trees can differ in the
last 1–2 significant digits between runs; this changes the text of `model_comparison.csv` and
`drift_metrics.json` but stays far inside the 1e-9 tolerance and never changes rankings or
classifications. Model binaries and PNG files are not byte-identical across regenerations.
