# Forecasting optimization report — `retail_hgb_drift_response-opt-v1`

## Executive Summary

- Baseline: `hist_gradient_boosting@baseline-v1` (run `retail_baseline-baseline-v1`), baseline_eval MAE 9.193.
- Diagnostic issue (`retail_baseline_drift-drift-v1`): recent-period MAE 9.193 → 9.605, bias -0.04 → 4.28 (classification: performance_deterioration_detected).
- Objective: test 3 predefined hypotheses; select on baseline_eval only.
- No candidate met the selection criteria.
- Final outcome: **no_qualifying_candidate**.

## Original Baseline

- Model `hist_gradient_boosting@baseline-v1`; evaluation partition `baseline_eval`.
- MAE 9.193, RMSE 15.236, bias -0.035, normalized bias -0.0009.
- Baseline preservation: protected files unchanged = True.

## Drift Evidence

| Model | MAE ref → recent | RMSE ref → recent | Bias ref → recent | Classification |
|---|---|---|---|---|
| random_forest | 9.374 → 10.382 | 15.610 → 18.353 | 0.06 → 5.54 | performance_deterioration_detected |
| hist_gradient_boosting | 9.193 → 9.605 | 15.236 → 16.850 | -0.04 → 4.28 | performance_deterioration_detected |
| ridge | 10.206 → 11.210 | 17.152 → 16.744 | -0.55 → 4.34 | drift_indicators_detected |

- Inputs flagged (non-seasonal): price, regular_price, promo_roll_mean_28d_off7d, log_price, price_vs_reference.
- Limitations: Row-level observations are autocorrelated and clustered by entity; KS p-values are optimistic and are reported with an effect-size floor and a supporting test on daily mean residuals. Significant tests indicate distributional differences, not causes and not, by themselves, degradation.

## Optimization Methodology

- Development partition: `baseline_eval`; primary metric `mae`; qualification requires ≥ 0.50% improvement (or the hypothesis threshold, if higher) and RMSE increase ≤ 2.00%; tie-breakers rmse, abs_bias, then experiment id.
- Candidates train on the baseline's own training rows (train partition only) with the baseline's fitted feature pipeline; recent_diagnostic targets are never used; recent_holdout is released once, after the selection record is frozen.

| Experiment | Hypothesis | Changed variables | Proposed modification |
|---|---|---|---|
| `h1_poisson_loss` | H1 | params | Use the Poisson loss (log link) of HistGradientBoosting so effects combine multiplicatively and variance scales with demand; all other settings unchanged. |
| `h2_relative_price_inputs` | H2 | feature_exclusions | Remove the absolute price-level inputs (price, regular_price, log_price, price_roll_mean_28d_off7d) and keep relative price inputs (price_vs_reference, discount_depth) and promotion inputs. |
| `h3_recency_weighting` | H3 | training_weighting | Weight training rows by recency with an exponential half-life of 365 days (weights normalised to mean 1) so recent levels and trends carry more influence. |

## Experiment Results

| Experiment | Status | MAE | RMSE | Bias | MAE improvement % | Decision | Reasons |
|---|---|---|---|---|---|---|---|
| baseline `hist_gradient_boosting@baseline-v1` | reference | 9.193 | 15.236 | -0.035 | — | — | — |
| `h1_poisson_loss` | evaluated | 9.174 | 15.277 | -0.120 | 0.21 | rejected | mae improvement 0.2051% below required 0.5000% |
| `h2_relative_price_inputs` | evaluated | 9.181 | 15.219 | -0.116 | 0.13 | rejected | mae improvement 0.1259% below required 0.5000% |
| `h3_recency_weighting` | evaluated | 9.190 | 15.297 | 0.015 | 0.03 | rejected | mae improvement 0.0326% below required 0.5000% |

- Rationale: No candidate met the predefined criteria; the baseline remains preferred.

## Final Verification

- The holdout was not accessed (no qualifying candidate); it remains untouched.

- Classification: **no_qualifying_candidate** — rule: no candidate passed development selection; holdout not accessed.

## Reproducibility

- Data fingerprint `e642fffc646ba3444da387bdca6ffaead5c06ccf6b632ada52786d4f830b9c42`; partition `ef28f9afb00565d7…`; features `99f9e489b7056601…`.
- Optimization config `a6600aee0a22a6cd…`; baseline config `56e341595d11782b…`.
- Candidate artifacts: `h1_poisson_loss@opt-v1`, `h2_relative_price_inputs@opt-v1`, `h3_recency_weighting@opt-v1`.
- Seeds: h1_poisson_loss=42, h2_relative_price_inputs=42, h3_recency_weighting=42.
- Environment: Python 3.13.18, joblib 1.5.1, numpy 2.0.0, pandas 2.2.3, pydantic 2.11.7, scikit-learn 1.7.1, scipy 1.16.1.
- Commands:

```bash
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/optimization/hgb_drift_response.json --stage optimize
PYTHONPATH=backend python -m src.app.services.forecasting_retail.run --config domains/forecasting/configs/retail/optimization/hgb_drift_response.json --stage report
```

## Limitations & Conclusion

- Synthetic data with a single controlled shift; results do not establish real-world performance.
- Candidates were selected on pre-shift data (baseline_eval); the holdout tests one frozen choice once, so a single comparison carries sampling uncertainty and no confidence interval is claimed.
- Drift p-values are optimistic under autocorrelation; diagnostic evidence motivated, but cannot prove, the hypotheses.
- Conclusion: no qualifying candidate; the baseline remains preferred.
