# Forecasting Domain (OIIQ)

A reusable, industry-agnostic forecasting capability for OmniInsight IQ. Retail demand
forecasting is the first industry implementation.

## Layout

| Path | Contents |
|---|---|
| `domains/forecasting/docs/` | Architecture specification and configuration guide |
| `domains/forecasting/configs/<industry>/` | Versioned experiment configurations (JSON) |
| `domains/forecasting/data/generated/` | Regenerated datasets — **not committed** |
| `domains/forecasting/artifacts/` | Model binaries — **not committed** |
| `domains/forecasting/results/` | Committed evaluation records, reports and figures |
| `backend/src/app/services/forecasting_domain/` | Industry-agnostic runtime |
| `backend/src/app/services/forecasting_retail/` | Retail implementation |
| `backend/tests/forecasting/` | Isolated test suite (no database, no frontend) |
| `backend/requirements-forecasting.txt` | Minimal pinned dependencies |

## Quick start (from the repository root)

```bash
pip install -r backend/requirements-forecasting.txt
python -m pytest backend/tests/forecasting -q
```

Retail dataset commands are documented in [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md).

## Boundaries

- `forecasting_domain` never imports `forecasting_retail`, any other OIIQ domain, the database
  layer or the frontend, and uses no industry vocabulary in its interfaces.
- `forecasting_retail` depends on `forecasting_domain` only.
- OIIQ core utilities are reached exclusively through `forecasting_domain/core_bridge.py`.

These rules are enforced by `backend/tests/forecasting/domain/test_domain_boundaries.py`.
See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the full specification.
