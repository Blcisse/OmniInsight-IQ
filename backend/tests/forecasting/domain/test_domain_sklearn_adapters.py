"""CD3: scikit-learn adapters — registration, configuration, determinism and preprocessing."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from sklearn.ensemble import HistGradientBoostingRegressor, RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from src.app.services.forecasting_domain.contracts import ModelSpec
from src.app.services.forecasting_domain.models import (
    HistGradientBoostingForecaster,
    ModelConfigError,
    RandomForestForecaster,
    RidgeForecaster,
    build_default_registry,
)

SMALL = {
    "random_forest": {"n_estimators": 20, "max_depth": 6},
    "hist_gradient_boosting": {"max_iter": 30},
    "ridge": {"alpha": 1.0},
}
CAT = ["entity_code"]


def _data(n=400, seed=0):
    rng = np.random.default_rng(seed)
    X = pd.DataFrame({
        "lag": rng.normal(10, 3, n),
        "known": rng.normal(0, 1, n),
        "entity_code": rng.integers(0, 4, n),
    })
    X.loc[:9, "lag"] = np.nan  # missing values must be handled by every adapter
    y = pd.Series(5 + 0.8 * X["lag"].fillna(10) + 2 * X["known"] + 3 * X["entity_code"] + rng.normal(0, 0.5, n))
    return X, y


def _fit(name, seed=42, **params):
    spec = ModelSpec(name=name, seed=seed, params={**SMALL[name], **params})
    X, y = _data()
    return build_default_registry().create(spec).fit(X, y, categorical_features=CAT), X


@pytest.mark.parametrize("name", list(SMALL))
def test_each_adapter_fits_and_predicts_finite_values(name):
    model, X = _fit(name)
    preds = model.predict(X)
    assert preds.shape == (len(X),) and np.isfinite(preds).all()
    assert model.get_params() == SMALL[name]
    assert model.categorical_features_ == tuple(CAT)


@pytest.mark.parametrize("name", list(SMALL))
def test_seeded_fits_are_deterministic(name):
    a, X = _fit(name)
    b, _ = _fit(name)
    np.testing.assert_array_equal(a.predict(X), b.predict(X))


def test_random_forest_seed_matters_and_defaults_to_42():
    a, X = _fit("random_forest", seed=1)
    b, _ = _fit("random_forest", seed=2)
    assert not np.array_equal(a.predict(X), b.predict(X))
    default = RandomForestForecaster(ModelSpec(name="random_forest", params=SMALL["random_forest"]))
    assert default.build_estimator().random_state == 42


@pytest.mark.parametrize(
    "name, params",
    [
        ("random_forest", {"n_estimators": 0}),
        ("random_forest", {"random_state": 1}),  # seeds come from ModelSpec.seed only
        ("hist_gradient_boosting", {"early_stopping": True}),  # would use a random validation split
        ("hist_gradient_boosting", {"learning_rate": 0}),
        ("ridge", {"alpha": -1}),
        ("ridge", {"solver": "sag"}),
    ],
)
def test_invalid_hyperparameters_rejected(name, params):
    with pytest.raises(ModelConfigError):
        build_default_registry().create(ModelSpec(name=name, params=params))


def test_random_forest_uses_raw_inputs_without_scaling():
    model, _ = _fit("random_forest")
    assert isinstance(model.estimator_, RandomForestRegressor)
    assert model.estimator_.random_state == 42 and model.estimator_.n_features_in_ == 3


def test_hist_gradient_boosting_native_categoricals_and_unknowns():
    model, X = _fit("hist_gradient_boosting")
    est = model.estimator_
    assert isinstance(est, HistGradientBoostingRegressor)
    assert list(est.is_categorical_) == [False, False, True]
    assert est.early_stopping is False and est.random_state == 42
    unseen = X.assign(entity_code=-1)  # unknown code → treated as missing, still predicts
    assert np.isfinite(model.predict(unseen)).all()
    with pytest.raises(ModelConfigError):
        _fit("hist_gradient_boosting", max_bins=3)  # codes 0..3 exceed max_bins=3


def test_ridge_preprocessing_is_learned_from_training_data_only():
    model, X = _fit("ridge")
    pre = model.estimator_.named_steps["pre"]
    num = pre.named_transformers_["num"]
    assert isinstance(num.named_steps["impute"], SimpleImputer) and num.named_steps["impute"].strategy == "median"
    assert isinstance(num.named_steps["scale"], StandardScaler)
    ohe = pre.named_transformers_["cat"]
    assert isinstance(ohe, OneHotEncoder) and ohe.handle_unknown == "ignore" and ohe.sparse_output is False
    assert num.named_steps["impute"].statistics_[0] == pytest.approx(X["lag"].median())
    before = num.named_steps["impute"].statistics_.copy()
    other, _ = _data(seed=5)
    model.predict(other.assign(entity_code=9))  # unseen category ignored, state untouched
    np.testing.assert_array_equal(num.named_steps["impute"].statistics_, before)


def test_adapter_classes_are_exported():
    assert {RandomForestForecaster, HistGradientBoostingForecaster, RidgeForecaster}
