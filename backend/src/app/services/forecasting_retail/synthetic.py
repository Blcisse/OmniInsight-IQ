"""Seeded synthetic retail demand generator with a documented recent-period shift.

Daily units sold for every store x product x day are drawn from

    mu = base_demand[p] * store_factor[s] * affinity[s, p]
         * weekly[category, dow] * annual[category, doy] * holiday[date]
         * exp(trend[p] * years) * (price / reference_price) ** -elasticity[p]
         * promo_lift[p] ** promo * demand_level
    units ~ Poisson(mu * LogNormal(-sigma^2 / 2, sigma))

From ``shift.start_date`` onward the controlled shift changes regular prices,
price elasticity, incremental promotion lift, promotion frequency and the
demand level by the configured multipliers. The latent parameters are returned
separately as ``SyntheticTruth``; they are never columns of the dataset.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .calendar import in_christmas_season, retail_holidays
from .schema import CANONICAL_COLUMNS, CATEGORY, DATE, PRICE, PRODUCT_ID, PROMO, REGULAR_PRICE, STORE_ID, UNITS_SOLD

CATEGORY_PROFILES: dict[str, dict[str, Any]] = {
    "produce": {"weekly": (0.92, 0.90, 0.94, 0.98, 1.06, 1.18, 1.02), "annual_amp": 0.12, "annual_peak_doy": 190},
    "dairy": {"weekly": (0.97, 0.95, 0.97, 0.99, 1.03, 1.08, 1.01), "annual_amp": 0.05, "annual_peak_doy": 15},
    "bakery": {"weekly": (0.90, 0.88, 0.92, 0.97, 1.08, 1.25, 1.00), "annual_amp": 0.12, "annual_peak_doy": 350},
    "beverages": {"weekly": (0.88, 0.86, 0.90, 0.97, 1.12, 1.27, 1.00), "annual_amp": 0.25, "annual_peak_doy": 200},
    "household": {"weekly": (0.95, 0.94, 0.96, 0.98, 1.04, 1.12, 1.01), "annual_amp": 0.06, "annual_peak_doy": 100},
}
CATEGORIES = tuple(CATEGORY_PROFILES)
HOLIDAY_EFFECTS: dict[str, float] = {
    "new_years_day": 0.55,
    "memorial_day": 1.15,
    "independence_day": 1.30,
    "labor_day": 1.12,
    "thanksgiving_eve": 1.45,
    "thanksgiving": 0.35,
    "black_friday": 1.60,
    "christmas_eve": 1.35,
    "christmas_day": 0.15,
    "new_years_eve": 1.25,
}
CHRISTMAS_SEASON_EFFECT = 1.12
DISCOUNT_LEVELS = (0.10, 0.15, 0.20, 0.25, 0.30)


class ShiftConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    start_date: date | None = None
    price_level_multiplier: float = Field(default=1.0, gt=0)
    elasticity_multiplier: float = Field(default=1.0, gt=0)
    promo_lift_multiplier: float = Field(default=1.0, ge=0)
    promo_frequency_multiplier: float = Field(default=1.0, gt=0)
    demand_level_multiplier: float = Field(default=1.0, gt=0)
    description: str = ""

    @model_validator(mode="after")
    def _start(self) -> "ShiftConfig":
        if self.enabled and self.start_date is None:
            raise ValueError("an enabled shift requires start_date")
        return self


class SyntheticRetailConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    seed: int = Field(default=20260101, ge=0)
    start_date: date = date(2023, 1, 1)
    end_date: date = date(2025, 12, 31)
    n_stores: int = Field(default=10, ge=1, le=500)
    n_products: int = Field(default=20, ge=1, le=2000)
    weekly_promo_probability: float = Field(default=0.10, ge=0, le=0.9)
    store_promo_participation: float = Field(default=0.85, ge=0, le=1)
    noise_sigma: float = Field(default=0.25, ge=0, le=2)
    shift: ShiftConfig = Field(default_factory=lambda: ShiftConfig(enabled=False))

    @model_validator(mode="after")
    def _dates(self) -> "SyntheticRetailConfig":
        if self.end_date < self.start_date:
            raise ValueError("end_date is before start_date")
        s = self.shift
        if s.enabled and not (self.start_date < s.start_date <= self.end_date):  # type: ignore[operator]
            raise ValueError("shift.start_date must fall after start_date and on or before end_date")
        return self

    @property
    def n_days(self) -> int:
        return (self.end_date - self.start_date).days + 1


@dataclass(frozen=True)
class SyntheticTruth:
    """Latent generation parameters (for documentation and dataset tests only)."""

    config: SyntheticRetailConfig
    products: pd.DataFrame
    stores: pd.DataFrame
    holiday_effects: dict[str, float]

    def to_manifest(self) -> dict[str, Any]:
        return {
            "generator_config": self.config.model_dump(mode="json"),
            "shift": self.config.shift.model_dump(mode="json"),
            "holiday_effects": dict(self.holiday_effects),
            "christmas_season_effect": CHRISTMAS_SEASON_EFFECT,
            "discount_levels": list(DISCOUNT_LEVELS),
            "category_profiles": {k: {**v, "weekly": list(v["weekly"])} for k, v in CATEGORY_PROFILES.items()},
            "products": self.products.round(6).to_dict(orient="records"),
            "stores": self.stores.round(6).to_dict(orient="records"),
        }


@dataclass(frozen=True)
class SyntheticRetailData:
    frame: pd.DataFrame
    truth: SyntheticTruth


def _holiday_multiplier(dates: pd.DatetimeIndex) -> np.ndarray:
    hol = retail_holidays(dates[0].date(), dates[-1].date())
    out = np.ones(len(dates))
    for i, ts in enumerate(dates):
        d = ts.date()
        name = hol.get(d)
        if name is not None:
            out[i] = HOLIDAY_EFFECTS[name]
        elif in_christmas_season(d):
            out[i] = CHRISTMAS_SEASON_EFFECT
    return out


def generate_synthetic_retail(config: SyntheticRetailConfig) -> SyntheticRetailData:
    rng = np.random.default_rng(config.seed)
    dates = pd.date_range(config.start_date, config.end_date, freq="D")
    T, S, P = len(dates), config.n_stores, config.n_products
    shift = config.shift

    # Product and store attributes (draw order is part of the seed contract).
    cat_idx = np.arange(P) % len(CATEGORIES)
    base_demand = np.clip(rng.lognormal(np.log(18.0), 0.6, P), 3.0, 120.0)
    list_price = np.round(rng.uniform(1.5, 12.0, P), 2)
    elasticity = rng.uniform(1.2, 2.6, P)
    promo_lift = rng.uniform(1.15, 1.6, P)
    trend = rng.normal(0.03, 0.04, P)
    weekly_noise = rng.normal(0.0, 0.02, (P, 7))
    store_factor = rng.lognormal(0.0, 0.3, S)
    store_price_index = rng.uniform(0.97, 1.03, S)
    affinity = rng.lognormal(0.0, 0.15, (S, P))

    # Regular price path: occasional permanent price changes per product.
    path = np.ones((T, P))
    for p in range(P):
        n_changes = rng.poisson(2.0 * T / 365.25)
        if n_changes:
            change_days = np.sort(rng.integers(1, T, n_changes))
            factors = rng.uniform(0.90, 1.12, n_changes)
            for d, f in zip(change_days, factors):
                path[d:, p] *= f

    post = np.zeros(T, dtype=bool)
    if shift.enabled:
        post = np.asarray(dates >= pd.Timestamp(shift.start_date))

    regular = list_price[None, None, :] * path[:, None, :] * store_price_index[None, :, None]
    regular = np.where(post[:, None, None], regular * shift.price_level_multiplier, regular)
    regular = np.round(regular, 2)

    # Promotions: chain-wide weekly campaigns with random store participation.
    week = np.arange(T) // 7
    n_weeks = int(week.max()) + 1
    week_post = post[np.minimum(np.arange(n_weeks) * 7, T - 1)]
    p_week = np.where(
        week_post, min(config.weekly_promo_probability * shift.promo_frequency_multiplier, 0.95),
        config.weekly_promo_probability,
    )
    campaign = rng.random((n_weeks, P)) < p_week[:, None]
    discount = rng.choice(np.asarray(DISCOUNT_LEVELS), size=(n_weeks, P))
    participates = rng.random((n_weeks, S, P)) < config.store_promo_participation
    promo = campaign[week][:, None, :] & participates[week]
    price = np.round(regular * (1.0 - discount[week][:, None, :] * promo), 2)

    # Demand components.
    dow = dates.dayofweek.to_numpy()
    doy = dates.dayofyear.to_numpy().astype(float)
    weekly_base = np.array([CATEGORY_PROFILES[CATEGORIES[c]]["weekly"] for c in cat_idx])  # (P, 7)
    weekly_prof = weekly_base * (1.0 + weekly_noise)
    weekly_prof /= weekly_prof.mean(axis=1, keepdims=True)
    weekly = weekly_prof[:, dow].T  # (T, P)
    amp = np.array([CATEGORY_PROFILES[CATEGORIES[c]]["annual_amp"] for c in cat_idx])
    peak = np.array([CATEGORY_PROFILES[CATEGORIES[c]]["annual_peak_doy"] for c in cat_idx])
    annual = 1.0 + amp[None, :] * np.cos(2 * np.pi * (doy[:, None] - peak[None, :]) / 365.25)
    holiday = _holiday_multiplier(dates)
    years = np.arange(T) / 365.25
    trend_mult = np.exp(trend[None, :] * years[:, None])

    e_eff = elasticity[None, :] * np.where(post, shift.elasticity_multiplier, 1.0)[:, None]
    reference_price = list_price[None, :] * store_price_index[:, None]  # (S, P)
    price_effect = (price / reference_price[None, :, :]) ** (-e_eff[:, None, :])
    lift_eff = 1.0 + (promo_lift[None, :] - 1.0) * np.where(post, shift.promo_lift_multiplier, 1.0)[:, None]
    promo_effect = np.where(promo, lift_eff[:, None, :], 1.0)
    level = np.where(post, shift.demand_level_multiplier, 1.0)[:, None, None]

    mu = (
        base_demand[None, None, :] * store_factor[None, :, None] * affinity[None, :, :]
        * weekly[:, None, :] * annual[:, None, :] * holiday[:, None, None] * trend_mult[:, None, :]
        * price_effect * promo_effect * level
    )
    sigma = config.noise_sigma
    noise = rng.lognormal(-0.5 * sigma**2, sigma, (T, S, P)) if sigma > 0 else np.ones((T, S, P))
    units = rng.poisson(mu * noise)

    store_ids = np.array([f"S{i + 1:02d}" for i in range(S)], dtype=object)
    product_ids = np.array([f"P{i + 1:03d}" for i in range(P)], dtype=object)
    categories = np.array([CATEGORIES[c] for c in cat_idx], dtype=object)
    ti, si, pi = np.meshgrid(np.arange(T), np.arange(S), np.arange(P), indexing="ij")
    frame = pd.DataFrame(
        {
            DATE: dates.to_numpy()[ti.ravel()],
            STORE_ID: store_ids[si.ravel()],
            PRODUCT_ID: product_ids[pi.ravel()],
            CATEGORY: categories[pi.ravel()],
            REGULAR_PRICE: regular.ravel(),
            PRICE: price.ravel(),
            PROMO: promo.ravel().astype(np.int64),
            UNITS_SOLD: units.ravel().astype(np.int64),
        }
    )[list(CANONICAL_COLUMNS)]

    truth = SyntheticTruth(
        config=config,
        products=pd.DataFrame(
            {
                PRODUCT_ID: product_ids,
                CATEGORY: categories,
                "base_demand": base_demand,
                "list_price": list_price,
                "elasticity": elasticity,
                "promo_lift": promo_lift,
                "trend_per_year": trend,
            }
        ),
        stores=pd.DataFrame({STORE_ID: store_ids, "store_factor": store_factor, "price_index": store_price_index}),
        holiday_effects=dict(HOLIDAY_EFFECTS),
    )
    return SyntheticRetailData(frame=frame, truth=truth)
