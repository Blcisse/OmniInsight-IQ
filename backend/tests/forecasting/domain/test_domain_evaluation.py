"""CD3: metrics, sign conventions, prediction alignment and deterministic comparison."""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from src.app.services.forecasting_domain.config import EvaluationConfig
from src.app.services.forecasting_domain.contracts import (
    DatasetSpec,
    EvaluationResult,
    EvaluationStage,
    MetricSet,
    ModelSpec,
    PartitionName,
)
from src.app.services.forecasting_domain.evaluation import (
    compare_models,
    evaluate_forecast,
    forecast_bias,
    forecast_metrics,
    forecast_partition,
    normalized_bias,
)
from src.app.services.forecasting_domain.inference import PredictionIntegrityError
from src.app.services.forecasting_domain.models import BaseForecastModel, TrainedModel

SPEC = DatasetSpec(name="toy", entity_keys=["e"], time_column="t", target_column="y",
                   features=[{"name": "x", "availability": "known_in_advance"}])


def test_metrics_match_manual_formulas():
    y = np.array([10.0, 0.0, 5.0, 3.0])
    p = np.array([12.0, 1.0, 4.0, 3.0])
    m = forecast_metrics(y, p)
    assert m.mae == pytest.approx(np.mean(np.abs(p - y)))
    assert m.rmse == pytest.approx(np.sqrt(np.mean((p - y) ** 2)))
    assert m.bias == pytest.approx(0.5)
    assert m.normalized_bias == pytest.approx(0.5 / 4.5)


def test_bias_sign_convention():
    y = np.array([10.0, 10.0])
    assert forecast_bias(y, y + 2) == pytest.approx(2.0)  # over-forecast → positive
    assert forecast_bias(y, y - 3) == pytest.approx(-3.0)  # under-forecast → negative
    assert forecast_bias(y, y) == 0.0


def test_normalized_bias_zero_denominator():
    zeros = np.zeros(5)
    assert normalized_bias(zeros, zeros + 1) is None
    assert forecast_metrics(zeros, zeros + 1).normalized_bias is None
    assert normalized_bias(np.array([1e-12, 0.0]), np.array([1.0, 1.0]), min_denominator=1e-9) is None


def test_invalid_inputs_rejected_not_suppressed():
    with pytest.raises(PredictionIntegrityError):
        forecast_metrics([1.0, 2.0], [1.0])
    with pytest.raises(PredictionIntegrityError):
        forecast_metrics([1.0, 2.0], [1.0, np.nan])
    with pytest.raises(PredictionIntegrityError):
        forecast_metrics([], [])


class _Echo(BaseForecastModel):
    """Predicts x * factor so alignment can be checked exactly."""

    def _fit(self, X, y):
        self.factor_ = self.spec.params.get("factor", 1.0)

    def _predict(self, X):
        return X["x"].to_numpy() * self.factor_


def _trained(label, factor=1.0, cls=_Echo):
    spec = ModelSpec(name="echo", label=label, params={"factor": factor})
    model = cls(spec).fit(pd.DataFrame({"x": [1.0, 2.0]}), pd.Series([1.0, 2.0]))
    return TrainedModel(spec=spec, model=model, feature_names=("x",), n_train_rows=2)


def _frame():
    df = pd.DataFrame({
        "e": ["b", "a", "b", "a"],
        "t": pd.to_datetime(["2024-01-02", "2024-01-01", "2024-01-01", "2024-01-02"]),
        "y": [4.0, 1.0, 3.0, 2.0],
        "x": [-1.0, 1.0, 3.0, 2.5],
    })
    return df


def test_forecast_partition_preserves_order_keys_and_alignment():
    df = _frame()
    fc = forecast_partition([_trained("m1"), _trained("m2", 2.0)], df, spec=SPEC,
                            partition=PartitionName.BASELINE_EVAL, postprocessing="clip_non_negative")
    assert list(fc.frame["row_order"]) == [0, 1, 2, 3]
    pd.testing.assert_frame_equal(fc.frame[["e", "t", "y"]], df[["e", "t", "y"]])
    np.testing.assert_array_equal(fc.raw("m1"), df["x"].to_numpy())
    np.testing.assert_array_equal(fc.predictions("m1"), np.clip(df["x"].to_numpy(), 0, None))
    np.testing.assert_array_equal(fc.raw("m2"), 2 * df["x"].to_numpy())
    # raw and post-processed values are both recorded and distinguishable
    assert fc.raw("m1")[0] == -1.0 and fc.predictions("m1")[0] == 0.0


def test_metrics_are_computed_from_recorded_predictions():
    fc = forecast_partition([_trained("m1")], _frame(), spec=SPEC, partition=PartitionName.BASELINE_EVAL,
                            postprocessing="none")
    [res] = evaluate_forecast(fc, stage=EvaluationStage.BASELINE, artifacts={}, config=EvaluationConfig())
    expected = forecast_metrics(fc.frame["y"], fc.frame["m1__pred"])
    assert res.metrics == expected and res.n_observations == 4
    assert res.period_start == date(2024, 1, 1) and res.period_end == date(2024, 1, 2)


def test_forecast_partition_rejects_holdout_duplicates_and_bad_predictions():
    with pytest.raises(PredictionIntegrityError):
        forecast_partition([_trained("m1")], _frame(), spec=SPEC, partition=PartitionName.RECENT_HOLDOUT,
                           postprocessing="none")
    dup = pd.concat([_frame(), _frame().iloc[[0]]])
    with pytest.raises(PredictionIntegrityError):
        forecast_partition([_trained("m1")], dup, spec=SPEC, partition=PartitionName.BASELINE_EVAL, postprocessing="none")

    class _Nan(_Echo):
        def _predict(self, X):
            out = super()._predict(X)
            out[1] = np.nan
            return out

    with pytest.raises(PredictionIntegrityError):
        forecast_partition([_trained("m1", cls=_Nan)], _frame(), spec=SPEC, partition=PartitionName.BASELINE_EVAL,
                           postprocessing="none")
    with pytest.raises(PredictionIntegrityError):
        forecast_partition([_trained("m1"), _trained("m1")], _frame(), spec=SPEC,
                           partition=PartitionName.BASELINE_EVAL, postprocessing="none")


def _result(label, mae, rmse, bias):
    return EvaluationResult(model_label=label, partition="baseline_eval", stage="baseline",
                            period_start=date(2024, 1, 1), period_end=date(2024, 1, 2), n_observations=4,
                            metrics=MetricSet(mae=mae, rmse=rmse, bias=bias))


def test_comparison_ranking_and_deterministic_tie_breaking():
    fc = forecast_partition([_trained(n) for n in ("a", "b", "c", "d")], _frame(), spec=SPEC,
                            partition=PartitionName.BASELINE_EVAL, postprocessing="none")
    results = [
        _result("a", 2.0, 3.0, 0.5),
        _result("b", 2.0, 3.0, -0.1),  # ties a on mae and rmse; smaller |bias| wins
        _result("c", 1.5, 4.0, 0.0),  # best mae
        _result("d", 2.0, 2.5, 1.0),  # ties on mae; better rmse
    ]
    names = {k: "echo" for k in "abcd"}
    kw = dict(model_names=names, config=EvaluationConfig(), config_hash="h" * 64, data_fingerprint="f" * 64)
    first = compare_models(results, fc, **kw)
    assert [r.model_label for r in first.rows] == ["c", "d", "b", "a"]
    assert first.selected_model == "c" and [r.rank for r in first.rows] == [1, 2, 3, 4]
    again = compare_models(list(reversed(results)), fc, **kw)
    assert again == first
    fc_tie = forecast_partition([_trained("z"), _trained("y")], _frame(), spec=SPEC,
                                partition=PartitionName.BASELINE_EVAL, postprocessing="none")
    exact_tie = [_result("z", 1.0, 1.0, 0.0), _result("y", 1.0, 1.0, 0.0)]
    tie_kw = dict(kw, model_names={"y": "echo", "z": "echo"})
    assert compare_models(exact_tie, fc_tie, **tie_kw).selected_model == "y"  # label breaks exact ties
    assert "not a claim" in first.note


def test_comparison_requires_same_partition_and_observations():
    fc = forecast_partition([_trained("a")], _frame(), spec=SPEC, partition=PartitionName.BASELINE_EVAL,
                            postprocessing="none")
    kw = dict(model_names={"a": "echo", "b": "echo"}, config=EvaluationConfig(), config_hash="h" * 64,
              data_fingerprint="f" * 64)
    other = _result("b", 1.0, 1.0, 0.0).model_copy(update={"n_observations": 3})
    with pytest.raises(ValueError):
        compare_models([_result("a", 1.0, 1.0, 0.0), other], fc, **kw)
    with pytest.raises(ValueError):
        compare_models([], fc, **kw)
