"""Retail feature transformers and the retail feature pipeline."""
from __future__ import annotations

from datetime import date
from typing import Any

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field

from src.app.services.forecasting_domain.config import FeatureConfig
from src.app.services.forecasting_domain.contracts import (
    DatasetSpec,
    FeatureAvailability,
    FeatureDefinition,
    ForecastTask,
)
from src.app.services.forecasting_domain.features import (
    CalendarFeatures,
    CategoricalCodeEncoder,
    FeaturePipeline,
    FeatureTransformer,
    LagFeatures,
    RollingFeatures,
)

from .calendar import MAJOR_SHOPPING_DAYS, REDUCED_TRADING_DAYS, in_christmas_season, retail_holidays
from .schema import CATEGORY, DATE, ENTITY_KEYS, PRICE, PROMO, REGULAR_PRICE, UNITS_SOLD


class RetailFeatureParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    price_reference_window_days: int = Field(default=28, ge=2)
    promo_intensity_window_days: int = Field(default=28, ge=2)
    holiday_proximity_cap_days: int = Field(default=30, ge=1)


class RetailCalendarFeatures(FeatureTransformer):
    """Holiday indicators and holiday proximity for the target date (public calendar)."""

    def __init__(self, *, time_column: str = DATE, proximity_cap_days: int = 30) -> None:
        super().__init__()
        self.time_column = time_column
        self.cap = proximity_cap_days

    def output_features(self) -> list[FeatureDefinition]:
        kia = FeatureAvailability.KNOWN_IN_ADVANCE
        return [
            FeatureDefinition(name="is_holiday", availability=kia),
            FeatureDefinition(name="is_major_shopping_day", availability=kia),
            FeatureDefinition(name="is_reduced_trading_day", availability=kia),
            FeatureDefinition(name="is_christmas_season", availability=kia),
            FeatureDefinition(name="days_to_next_holiday", availability=kia),
            FeatureDefinition(name="days_since_last_holiday", availability=kia),
        ]

    def describe(self) -> dict[str, Any]:
        return {"transformer": "RetailCalendarFeatures", "proximity_cap_days": self.cap}

    def _compute(self, frame: pd.DataFrame) -> pd.DataFrame:
        days = pd.to_datetime(frame[self.time_column]).dt.normalize()
        uniq = pd.DatetimeIndex(days.unique()).sort_values()
        hol = retail_holidays(uniq[0].date(), uniq[-1].date())
        hol_days = np.array(sorted(np.datetime64(d, "D") for d in hol), dtype="datetime64[D]")
        u = uniq.to_numpy().astype("datetime64[D]")
        nxt = np.searchsorted(hol_days, u, side="left")
        prv = np.searchsorted(hol_days, u, side="right") - 1
        to_next = (hol_days[np.minimum(nxt, len(hol_days) - 1)] - u).astype(int)
        since_last = (u - hol_days[np.maximum(prv, 0)]).astype(int)
        names = [hol.get(d.date()) for d in uniq]
        table = pd.DataFrame(
            {
                "is_holiday": [float(n is not None) for n in names],
                "is_major_shopping_day": [float(n in MAJOR_SHOPPING_DAYS) for n in names],
                "is_reduced_trading_day": [float(n in REDUCED_TRADING_DAYS) for n in names],
                "is_christmas_season": [float(in_christmas_season(d.date())) for d in uniq],
                "days_to_next_holiday": np.minimum(to_next, self.cap).astype(float),
                "days_since_last_holiday": np.minimum(since_last, self.cap).astype(float),
            },
            index=uniq,
        )
        return table.reindex(days.to_numpy()).set_axis(frame.index)


class RetailPriceFeatures(FeatureTransformer):
    """Discount depth, log price and price relative to its recent (lagged) reference level."""

    def __init__(self, *, reference_column: str, has_regular_price: bool) -> None:
        super().__init__()
        self.reference_column = reference_column
        self.has_regular_price = has_regular_price

    def output_features(self) -> list[FeatureDefinition]:
        kia = FeatureAvailability.KNOWN_IN_ADVANCE
        feats = [
            FeatureDefinition(name="log_price", availability=kia),
            FeatureDefinition(name="price_vs_reference", availability=kia,
                              description="planned price / lagged rolling mean price"),
        ]
        if self.has_regular_price:
            feats.append(FeatureDefinition(name="discount_depth", availability=kia))
        return feats

    def describe(self) -> dict[str, Any]:
        return {"transformer": "RetailPriceFeatures", "reference": self.reference_column}

    def _compute(self, frame: pd.DataFrame) -> pd.DataFrame:
        price = frame[PRICE].astype(float)
        out = {
            "log_price": np.log(price.clip(lower=0.01)),
            "price_vs_reference": price / frame[self.reference_column].astype(float),
        }
        if self.has_regular_price:
            out["discount_depth"] = (1.0 - price / frame[REGULAR_PRICE].astype(float)).clip(lower=0.0)
        return pd.DataFrame(out, index=frame.index)


def build_retail_feature_pipeline(
    spec: DatasetSpec,
    task: ForecastTask,
    features: FeatureConfig,
    params: RetailFeatureParams,
) -> FeaturePipeline:
    """Generic calendar/lag/rolling features plus retail calendar, price and promotion features."""
    present = set(spec.feature_names)
    keys = list(ENTITY_KEYS)
    steps: list[FeatureTransformer] = [
        CalendarFeatures(DATE, features.calendar_features),
        RetailCalendarFeatures(time_column=DATE, proximity_cap_days=params.holiday_proximity_cap_days),
        LagFeatures(UNITS_SOLD, entity_keys=keys, time_column=DATE, lags_days=features.target_lags_days, task=task),
        RollingFeatures(UNITS_SOLD, entity_keys=keys, time_column=DATE, windows_days=features.rolling_windows_days,
                        statistics=features.rolling_statistics, task=task),
    ]
    planned_known = spec.feature(PRICE).availability == FeatureAvailability.KNOWN_IN_ADVANCE
    price_ref = RollingFeatures(PRICE, entity_keys=keys, time_column=DATE,
                                windows_days=[params.price_reference_window_days], statistics=["mean"], task=task)
    steps.append(price_ref)
    if PROMO in present:
        steps.append(RollingFeatures(PROMO, entity_keys=keys, time_column=DATE,
                                     windows_days=[params.promo_intensity_window_days], statistics=["mean"], task=task))
    if planned_known:
        steps.append(RetailPriceFeatures(reference_column=price_ref.name_for(params.price_reference_window_days, "mean"),
                                         has_regular_price=REGULAR_PRICE in present))
    else:
        observed = [c for c in (PRICE, REGULAR_PRICE, PROMO) if c in present]
        for col in observed:
            steps.append(LagFeatures(col, entity_keys=keys, time_column=DATE, lags_days=[task.min_lag_days], task=task))
    code_cols = [*keys, *([CATEGORY] if CATEGORY in present else [])]
    steps.append(CategoricalCodeEncoder(code_cols))
    return FeaturePipeline(steps, time_column=DATE)


def holiday_dates(start: date, end: date) -> dict[date, str]:
    """Holidays inside ``[start, end]``."""
    return {d: n for d, n in retail_holidays(start, end).items() if start <= d <= end}
