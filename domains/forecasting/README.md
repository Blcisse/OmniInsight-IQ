# Forecasting Domain (OIIQ)

A reusable, industry-agnostic forecasting capability for OmniInsight IQ, covering deterministic
data, leakage-safe features, multi-model training, read-only drift diagnostics, controlled
optimization with a protected holdout, and file-based reporting. Retail demand forecasting is
the first industry implementation.

## Documentation

| Document | Contents |
|---|---|
| [`docs/RUNBOOK.md`](docs/RUNBOOK.md) | Setup, every command, outputs, troubleshooting, reproducibility |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Layers, modules, temporal rules, flows, limitations |
| [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) | Every configuration key and output schema |

## Layout

| Path | Contents |
|---|---|
| `domains/forecasting/configs/retail/` | `baseline.json`, `drift.json`, `optimization/*.json` |
| `domains/forecasting/results/retail_baseline/` | Committed records: `baseline-v1/`, `diagnostics/`, `optimization/` |
| `domains/forecasting/data/generated/` | Regenerated dataset — **not committed** |
| `domains/forecasting/artifacts/` | Model binaries (`models/`, `optimization/`) — **not committed** |
| `backend/src/app/services/forecasting_domain/` | Industry-agnostic runtime |
| `backend/src/app/services/forecasting_retail/` | Retail implementation and CLI (`run.py`) |
| `backend/tests/forecasting/` | Isolated test suite (no database, no frontend) |
| `backend/requirements-forecasting.txt` | Minimal pinned dependencies |

## Quick start (repository root)

```bash
pip install -r backend/requirements-forecasting.txt
```

```bash
python -m pytest backend/tests/forecasting -q
```

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/baseline.json --stage generate
```

Further stages (`train`, `evaluate`, `drift`, `optimize`, `report`) are described in the runbook.

## Current state of the retail implementation

| Item | Value |
|---|---|
| Dataset | 219,200 rows, fingerprint `e642fffc…`, controlled shift from 2025-09-04 |
| Baseline | `baseline-v1`: hist_gradient_boosting (selected, MAE 9.193), random_forest, ridge |
| Drift | `retail_baseline_drift-drift-v1`: recent-period over-forecasting, residual and input shifts |
| Optimization | `retail_hgb_drift_response-opt-v1`: no qualifying candidate; baseline retained |
| `recent_holdout` | Never accessed |

## Boundaries

- `forecasting_domain` never imports `forecasting_retail`, any other OIIQ domain, the database
  layer or the frontend, and uses no industry vocabulary in its interfaces.
- `forecasting_retail` depends on `forecasting_domain` only.
- OIIQ core utilities are reached exclusively through `forecasting_domain/core_bridge.py`.

These rules are enforced by `backend/tests/forecasting/domain/test_domain_boundaries.py` and
`test_domain_cd6_verification.py`.
