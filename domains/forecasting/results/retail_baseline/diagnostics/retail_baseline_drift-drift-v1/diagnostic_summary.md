# Drift diagnostic `retail_baseline_drift-drift-v1`

- Baseline run: `retail_baseline-baseline-v1` (random_forest@baseline-v1, hist_gradient_boosting@baseline-v1, ridge@baseline-v1)
- Reference: `baseline_eval` 2025-06-05 → 2025-08-27; recent: `recent_diagnostic` 2025-09-04 → 2025-10-29
- Data fingerprint `e642fffc646ba344…`, diagnostic config `b2dcd9eb8d27b752…`
- residual = predicted - actual (post-processed predictions, as used for baseline metrics); positive bias = over-forecasting

## Model performance

| Model | Classification | MAE ref → recent (rel.) | RMSE ref → recent (rel.) | Bias ref → recent | Residual KS (p adj.) |
|---|---|---|---|---|---|
| random_forest | performance_deterioration_detected | 9.374 → 10.382 (0.108) | 15.610 → 18.353 (0.176) | +0.055 → +5.544 | 0.100 (4.31e-58) |
| hist_gradient_boosting | performance_deterioration_detected | 9.193 → 9.605 (0.045) | 15.236 → 16.850 (0.106) | -0.035 → +4.281 | 0.083 (2.90e-40) |
| ridge | drift_indicators_detected | 10.206 → 11.210 (0.098) | 17.152 → 16.744 (-0.024) | -0.555 → +4.336 | 0.091 (3.56e-48) |

## Largest input distribution shifts (PSI)

| Input | PSI | Band | KS stat (p adj.) | Seasonal |
|---|---|---|---|---|
| cal_month | 16.624 | major | n/a | yes |
| cal_week_of_year | 9.979 | major | 1.000 (0.00e+00) | yes |
| cal_day_of_year_cos | 8.378 | major | 1.000 (0.00e+00) | yes |
| cal_day_of_year_sin | 8.148 | major | 1.000 (0.00e+00) | yes |
| days_to_next_holiday | 4.766 | major | 0.619 (0.00e+00) | yes |
| regular_price | 0.857 | major | 0.134 (2.97e-104) | no |
| price_vs_reference | 0.745 | major | 0.343 (0.00e+00) | no |
| promo_roll_mean_28d_off7d | 0.743 | major | n/a | no |
| price | 0.192 | moderate | 0.121 (2.47e-84) | no |
| log_price | 0.192 | moderate | 0.121 (2.47e-84) | no |

## Limitations

- Row-level observations are autocorrelated and clustered by entity; KS p-values are optimistic and are reported with an effect-size floor and a supporting test on daily mean residuals.
- Significant tests indicate distributional differences, not causes and not, by themselves, degradation.
- Holm adjustment is applied within the residual and feature test families; segment-level results are exploratory.
- PSI bands (0.10 / 0.25) are conventional heuristics, not significance tests.
- Reference and recent periods cover different calendar months; inputs listed as seasonal differ by construction and do not count toward the feature drift indicator.
