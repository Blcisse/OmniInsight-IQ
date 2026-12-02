"""CD2: retail schema, deterministic generation, coverage, CSV adapter and rejection."""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from src.app.services.forecasting_domain.contracts import FeatureAvailability
from src.app.services.forecasting_domain.data.validation import DatasetValidationError
from src.app.services.forecasting_retail.dataset import (
    DATA_FILENAME,
    load_retail_csv,
    save_generated_dataset,
    to_validated_retail,
)
from src.app.services.forecasting_retail.schema import CANONICAL_COLUMNS, RetailColumnMapping, retail_dataset_spec
from src.app.services.forecasting_retail.synthetic import (
    ShiftConfig,
    SyntheticRetailConfig,
    generate_synthetic_retail,
)

EXPECTED_DAYS = (date(2025, 12, 31) - date(2023, 1, 1)).days + 1  # 1096


def test_schema_columns_and_types(synthetic):
    f = synthetic.frame
    assert tuple(f.columns) == CANONICAL_COLUMNS
    assert f["units_sold"].dtype == np.int64 and (f["units_sold"] >= 0).all()
    assert f["promo"].isin([0, 1]).all()
    assert (f["price"] > 0).all() and (f["regular_price"] > 0).all()
    assert (f.loc[f["promo"] == 1, "price"] < f.loc[f["promo"] == 1, "regular_price"]).all()
    assert (f.loc[f["promo"] == 0, "price"] == f.loc[f["promo"] == 0, "regular_price"]).all()
    assert f.notna().all().all()


def test_latent_parameters_are_not_dataset_columns(synthetic):
    latent = {"base_demand", "elasticity", "promo_lift", "trend_per_year", "store_factor", "price_index", "shift"}
    assert not latent & set(synthetic.frame.columns)
    assert {"elasticity", "promo_lift"} <= set(synthetic.truth.products.columns)


def test_full_store_product_date_coverage(synthetic, validated):
    f = synthetic.frame
    assert len(f) == 10 * 20 * EXPECTED_DAYS == 219_200
    assert f["store_id"].nunique() == 10 and f["product_id"].nunique() == 20
    assert f["date"].min() == pd.Timestamp("2023-01-01") and f["date"].max() == pd.Timestamp("2025-12-31")
    assert (f.groupby(["store_id", "product_id"]).size() == EXPECTED_DAYS).all()
    q = validated.report
    assert q.ok and q.n_entities == 200 and q.panel_completeness == 1.0 and q.duplicate_key_rows == 0


def test_generation_is_deterministic(scenario, synthetic, validated):
    again = generate_synthetic_retail(scenario.params.generator)
    pd.testing.assert_frame_equal(again.frame, synthetic.frame)
    assert to_validated_retail(again.frame).fingerprint == validated.fingerprint


def test_seed_and_date_range_are_configurable():
    small = SyntheticRetailConfig(seed=1, start_date=date(2024, 1, 1), end_date=date(2024, 6, 29), n_stores=2, n_products=3)
    a = generate_synthetic_retail(small).frame
    assert len(a) == 2 * 3 * 181 and a["date"].max() == pd.Timestamp("2024-06-29")
    other_seed = generate_synthetic_retail(small.model_copy(update={"seed": 2})).frame
    assert not a["units_sold"].equals(other_seed["units_sold"])
    assert to_validated_retail(a).fingerprint != to_validated_retail(other_seed).fingerprint
    assert to_validated_retail(a).fingerprint == to_validated_retail(generate_synthetic_retail(small).frame).fingerprint


@pytest.mark.parametrize(
    "kwargs",
    [
        {"start_date": date(2025, 1, 1), "end_date": date(2024, 1, 1)},
        {"shift": {"enabled": True}},
        {"shift": {"enabled": True, "start_date": date(2030, 1, 1)}},
        {"n_stores": 0},
        {"weekly_promo_probability": 1.5},
        {"unknown": 1},
    ],
)
def test_invalid_generator_configs_rejected(kwargs):
    with pytest.raises(ValidationError):
        SyntheticRetailConfig(**kwargs)


def test_csv_round_trip_preserves_fingerprint(tmp_path, synthetic, validated):
    paths = save_generated_dataset(synthetic, tmp_path, validated=validated)
    assert paths.data.name == DATA_FILENAME and paths.manifest.is_file()
    loaded = load_retail_csv(paths.data)
    assert loaded.fingerprint == validated.fingerprint
    import json

    manifest = json.loads(paths.manifest.read_text())
    assert manifest["dataset_fingerprint"] == validated.fingerprint
    assert manifest["known_generation_parameters"]["shift"]["start_date"] == "2025-09-04"


def test_user_csv_with_custom_column_names_and_optional_columns(tmp_path, synthetic):
    small = synthetic.frame[synthetic.frame["store_id"].isin(["S01", "S02"])]
    user = small.rename(columns={"date": "Day", "store_id": "Shop", "product_id": "SKU", "units_sold": "Qty",
                                 "price": "SellPrice"}).drop(columns=["category", "regular_price"])
    path = tmp_path / "user.csv"
    user.to_csv(path, index=False)
    mapping = RetailColumnMapping(date="Day", store_id="Shop", product_id="SKU", units_sold="Qty", price="SellPrice")
    v = load_retail_csv(path, mapping=mapping)
    assert v.spec.feature_names == ("price", "promo")
    assert v.report.n_entities == 40 and v.report.n_rows == len(small)


@pytest.mark.parametrize(
    "mutate, fragment",
    [
        (lambda f: f.drop(columns=["price"]), "missing required columns"),
        (lambda f: f.assign(units_sold=-f["units_sold"] - 1), "negative"),
        (lambda f: f.assign(promo=2), "0/1"),
        (lambda f: pd.concat([f, f.iloc[:3]]), "share an entity/timestamp key"),
        (lambda f: f.assign(date="not-a-date"), "unparseable"),
        (lambda f: f.iloc[:0], "rows"),
    ],
)
def test_malformed_retail_data_rejected(synthetic, mutate, fragment):
    small = synthetic.frame.iloc[:2000].copy()
    with pytest.raises(DatasetValidationError, match=fragment):
        to_validated_retail(mutate(small))


def test_exogenous_availability_is_configurable():
    planned = retail_dataset_spec()
    assert planned.feature("price").availability == FeatureAvailability.KNOWN_IN_ADVANCE
    observed = retail_dataset_spec(exogenous_known_in_advance=False)
    assert observed.feature("promo").availability == FeatureAvailability.OBSERVED
    assert observed.feature("category").availability == FeatureAvailability.STATIC
    with pytest.raises(ValueError):
        retail_dataset_spec(optional_columns=["weather"])


def test_retail_spec_maps_to_generic_roles():
    spec = retail_dataset_spec()
    assert spec.entity_keys == ("store_id", "product_id")
    assert spec.time_column == "date" and spec.target_column == "units_sold" and spec.frequency == "D"


def test_shift_can_be_disabled():
    cfg = SyntheticRetailConfig(start_date=date(2024, 1, 1), end_date=date(2024, 3, 31), n_stores=2, n_products=2,
                                shift=ShiftConfig(enabled=False))
    assert len(generate_synthetic_retail(cfg).frame) == 2 * 2 * 91
