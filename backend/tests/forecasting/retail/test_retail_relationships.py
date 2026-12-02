"""CD2: expected synthetic demand relationships and the controlled distribution shift.

Latent generation parameters (``synthetic.truth``) are used here only to check the
dataset's behaviour; they are never model features.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from scipy import stats

from src.app.services.forecasting_retail.synthetic import generate_synthetic_retail


@pytest.fixture(scope="module")
def frame(synthetic, scenario):
    f = synthetic.frame.copy()
    f["week"] = (f["date"] - f["date"].min()).dt.days // 7
    f["post"] = f["date"] >= pd.Timestamp(scenario.params.generator.shift.start_date)
    return f


@pytest.fixture(scope="module")
def products(synthetic):
    return synthetic.truth.products.set_index("product_id")


@pytest.fixture(scope="module")
def promo_natural_experiment(frame):
    """Campaign weeks: participating vs non-participating stores for the same product-week.

    Units are normalised by each store-product's pre-shift non-promo mean, removing store effects.
    """
    pre = frame[~frame["post"]]
    base = pre[pre["promo"] == 0].groupby(["store_id", "product_id"])["units_sold"].mean().rename("base")
    f = frame.join(base, on=["store_id", "product_id"])
    f["norm"] = f["units_sold"] / f["base"]
    in_campaign = f.groupby(["week", "product_id"])["promo"].transform("max") == 1
    c = f[in_campaign]
    g = c.groupby(["post", "week", "product_id", "promo"])["norm"].mean().unstack("promo").dropna()
    g["log_ratio"] = np.log(g[1] / g[0])
    depth = c.assign(disc=1 - c["price"] / c["regular_price"]).groupby(["post", "week", "product_id"])["disc"].max()
    return g.join(depth.rename("disc"))


def _expected_log_promo_effect(frame, products, post, shift):
    rows = frame[(frame["promo"] == 1) & (frame["post"] == post)].join(products[["elasticity", "promo_lift"]], on="product_id")
    e_mult = shift.elasticity_multiplier if post else 1.0
    l_mult = shift.promo_lift_multiplier if post else 1.0
    disc = 1 - rows["price"] / rows["regular_price"]
    lift = 1 + (rows["promo_lift"] - 1) * l_mult
    return float(np.mean(np.log(lift) - rows["elasticity"] * e_mult * np.log(1 - disc)))


# Demand relationships (pre-shift) ------------------------------------------------------
def test_promotions_raise_demand_by_the_generated_amount(promo_natural_experiment, frame, products, scenario):
    pre = promo_natural_experiment.loc[False]
    assert (pre["log_ratio"] > 0).mean() > 0.95
    expected = _expected_log_promo_effect(frame, products, False, scenario.params.generator.shift)
    assert pre["log_ratio"].mean() == pytest.approx(expected, abs=0.05)


def test_price_elasticity_is_recovered_from_discount_depth(promo_natural_experiment, products):
    pre = promo_natural_experiment.loc[False].reset_index()
    pre["x"] = -np.log(1 - pre["disc"])
    for col in ("x", "log_ratio"):
        pre[col + "_d"] = pre[col] - pre.groupby("product_id")[col].transform("mean")
    slope = (pre["x_d"] * pre["log_ratio_d"]).sum() / (pre["x_d"] ** 2).sum()
    assert slope == pytest.approx(products["elasticity"].mean(), rel=0.15)
    assert slope > 1.0  # demand responds elastically to price


def test_weekly_seasonality(frame):
    pre = frame[~frame["post"]]
    by_dow = pre.assign(dow=pre["date"].dt.dayofweek).groupby(["category", "dow"])["units_sold"].mean().unstack()
    assert ((by_dow[5] / by_dow[1]) > 1.05).all()  # Saturday above Tuesday in every category
    assert (by_dow[5] / by_dow[1])["beverages"] > (by_dow[5] / by_dow[1])["dairy"]


def test_annual_seasonality(frame):
    bev = frame[(frame["category"] == "beverages") & ~frame["post"] & (frame["promo"] == 0)]
    monthly = bev.groupby(bev["date"].dt.month)["units_sold"].mean()
    assert monthly[7] > 1.25 * monthly[1]  # summer peak for beverages


def test_holiday_effects(frame):
    daily = frame[~frame["post"]].groupby("date")["units_sold"].mean()

    def ratio(day):
        t = pd.Timestamp(day)
        return daily[t] / daily[[t - pd.Timedelta(days=7), t + pd.Timedelta(days=7)]].mean()

    assert ratio("2023-11-24") > 1.3 and ratio("2024-11-29") > 1.3  # Black Friday
    assert ratio("2023-12-25") < 0.3 and ratio("2024-12-25") < 0.3  # Christmas Day


def test_store_effects(frame, synthetic):
    means = frame[~frame["post"]].groupby("store_id")["units_sold"].mean()
    truth = synthetic.truth.stores.set_index("store_id")["store_factor"][means.index]
    assert stats.spearmanr(means.values, truth.values).correlation > 0.9


def test_long_term_trend(frame, products, synthetic):
    stores = synthetic.truth.stores.set_index("store_id")
    base = frame[(frame["date"] < "2025-01-01") & (frame["promo"] == 0)]
    base = base.join(products[["elasticity", "list_price"]], on="product_id").join(stores["price_index"], on="store_id")
    adjusted = base["units_sold"] * (base["price"] / (base["list_price"] * base["price_index"])) ** base["elasticity"]
    yearly = adjusted.groupby([base["product_id"], base["date"].dt.year]).mean().unstack()
    growth = np.log(yearly[2024] / yearly[2023])
    assert np.corrcoef(growth, products["trend_per_year"][growth.index])[0, 1] > 0.85


def test_demand_has_realistic_variability(frame):
    pre = frame[~frame["post"]]
    cv = pre.groupby(["store_id", "product_id"])["units_sold"].agg(lambda s: s.std() / s.mean())
    assert cv.between(0.2, 1.5).all()


# Controlled distribution shift ---------------------------------------------------------------
def test_shift_reduces_promotion_response_as_configured(promo_natural_experiment, frame, products, scenario):
    shift = scenario.params.generator.shift
    pre = promo_natural_experiment.loc[False]["log_ratio"].mean()
    post = promo_natural_experiment.loc[True]["log_ratio"].mean()
    assert post < pre - 0.2
    assert post == pytest.approx(_expected_log_promo_effect(frame, products, True, shift), abs=0.08)
    # Welch test: the change is statistically detectable
    t = stats.ttest_ind(promo_natural_experiment.loc[False]["log_ratio"],
                        promo_natural_experiment.loc[True]["log_ratio"], equal_var=False)
    assert t.pvalue < 1e-6


def test_shift_raises_regular_prices_on_the_start_date(frame, scenario):
    shift = scenario.params.generator.shift
    start = pd.Timestamp(shift.start_date)
    reg = frame.pivot_table(index="date", columns=["store_id", "product_id"], values="regular_price")
    step = reg.loc[start] / reg.loc[start - pd.Timedelta(days=1)]
    assert step.median() == pytest.approx(shift.price_level_multiplier, abs=0.005)


def test_shift_increases_promotion_frequency(frame):
    rate_pre = frame.loc[~frame["post"], "promo"].mean()
    rate_post = frame.loc[frame["post"], "promo"].mean()
    assert rate_post > 1.2 * rate_pre


def test_shift_changes_target_and_feature_distributions(frame):
    pre = frame[(frame["date"] >= "2025-06-05") & ~frame["post"]]
    post = frame[frame["post"] & (frame["date"] <= "2025-10-29")]
    assert stats.ks_2samp(pre["price"], post["price"]).pvalue < 1e-6
    non_promo = lambda f: f.loc[f["promo"] == 0, "units_sold"]
    assert non_promo(post).mean() < non_promo(pre).mean()


def test_shift_is_reproducible_and_absent_when_disabled(scenario, synthetic):
    cfg = scenario.params.generator
    off = cfg.model_copy(update={"shift": cfg.shift.model_copy(update={"enabled": False})})
    a, b = generate_synthetic_retail(off).frame, generate_synthetic_retail(off).frame
    pd.testing.assert_frame_equal(a, b)
    before = a["date"] < pd.Timestamp(cfg.shift.start_date)
    # identical draws before the shift; regime differs only afterwards
    pd.testing.assert_frame_equal(a.loc[before, ["regular_price"]], synthetic.frame.loc[before, ["regular_price"]])
    assert not a.loc[~before, "regular_price"].equals(synthetic.frame.loc[~before, "regular_price"])
