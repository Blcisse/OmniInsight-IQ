"""Retail data schema and its mapping onto the generic DatasetSpec."""
from __future__ import annotations

from typing import Iterable

from pydantic import BaseModel, ConfigDict

from src.app.services.forecasting_domain.contracts import (
    DatasetSpec,
    FeatureAvailability,
    FeatureDefinition,
    FeatureKind,
)

DATE = "date"
STORE_ID = "store_id"
PRODUCT_ID = "product_id"
CATEGORY = "category"
REGULAR_PRICE = "regular_price"
PRICE = "price"
PROMO = "promo"
UNITS_SOLD = "units_sold"

ENTITY_KEYS = (STORE_ID, PRODUCT_ID)
REQUIRED_COLUMNS = (DATE, STORE_ID, PRODUCT_ID, PRICE, UNITS_SOLD)
OPTIONAL_COLUMNS = (CATEGORY, REGULAR_PRICE, PROMO)
CANONICAL_COLUMNS = (DATE, STORE_ID, PRODUCT_ID, CATEGORY, REGULAR_PRICE, PRICE, PROMO, UNITS_SOLD)
PLANNED_COLUMNS = (PRICE, REGULAR_PRICE, PROMO)  # planned ahead by the retailer


class RetailColumnMapping(BaseModel):
    """Source column names for each canonical retail column (identity by default)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    date: str = DATE
    store_id: str = STORE_ID
    product_id: str = PRODUCT_ID
    category: str = CATEGORY
    regular_price: str = REGULAR_PRICE
    price: str = PRICE
    promo: str = PROMO
    units_sold: str = UNITS_SOLD

    def rename_map(self) -> dict[str, str]:
        return {src: canon for canon, src in self.model_dump().items() if src != canon}


def retail_dataset_spec(
    *,
    exogenous_known_in_advance: bool = True,
    optional_columns: Iterable[str] = OPTIONAL_COLUMNS,
    name: str = "retail_demand",
) -> DatasetSpec:
    """Map retail columns to generic roles.

    Price and promotion are retailer-planned, so they are ``known_in_advance`` by
    default; set ``exogenous_known_in_advance=False`` to treat them as observed-only
    (they then enter models solely through lagged features).
    """
    optional = set(optional_columns)
    unknown = optional - set(OPTIONAL_COLUMNS)
    if unknown:
        raise ValueError(f"unknown optional retail columns: {sorted(unknown)}")
    planned = FeatureAvailability.KNOWN_IN_ADVANCE if exogenous_known_in_advance else FeatureAvailability.OBSERVED
    features = [FeatureDefinition(name=PRICE, availability=planned, description="selling price")]
    if REGULAR_PRICE in optional:
        features.append(FeatureDefinition(name=REGULAR_PRICE, availability=planned, description="regular shelf price"))
    if PROMO in optional:
        features.append(FeatureDefinition(name=PROMO, availability=planned, description="1 if on promotion"))
    if CATEGORY in optional:
        features.append(
            FeatureDefinition(name=CATEGORY, kind=FeatureKind.CATEGORICAL, availability=FeatureAvailability.STATIC,
                              description="product category")
        )
    return DatasetSpec(
        name=name,
        entity_keys=ENTITY_KEYS,
        time_column=DATE,
        target_column=UNITS_SOLD,
        features=features,
        frequency="D",
        non_negative_target=True,
    )
