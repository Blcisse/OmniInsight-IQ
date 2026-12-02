"""Leakage-safe temporal features: calendar parts, entity-grouped lags and rolling statistics.

Lag and rolling features are date-aware: a lag of ``k`` days reads the value
recorded exactly ``k`` calendar days earlier for the same entity (missing dates
yield NaN rather than silently shifting rows). Rolling windows for target time
``t`` cover ``[t - offset - window + 1, t - offset]`` where ``offset`` is the
task's ``min_lag_days``; no value later than ``t - min_lag_days`` is ever read.
"""
from __future__ import annotations

from typing import Any, Sequence

import numpy as np
import pandas as pd

from ..contracts import FeatureAvailability, FeatureDefinition, ForecastTask
from .base import FeatureTransformer, LeakageError

_CALENDAR_PARTS = (
    "day_of_week",
    "day_of_month",
    "day_of_year",
    "week_of_year",
    "month",
    "quarter",
    "year",
    "is_weekend",
    "is_month_start",
    "is_month_end",
    "day_of_week_sin",
    "day_of_week_cos",
    "day_of_year_sin",
    "day_of_year_cos",
)
_ROLLING_STATS = ("mean", "std", "min", "max")


class CalendarFeatures(FeatureTransformer):
    """Calendar attributes of the target timestamp (known in advance)."""

    def __init__(self, time_column: str, parts: Sequence[str]) -> None:
        super().__init__()
        unknown = sorted(set(parts) - set(_CALENDAR_PARTS))
        if unknown:
            raise ValueError(f"unknown calendar parts: {unknown}")
        self.time_column = time_column
        self.parts = tuple(parts)

    def output_features(self) -> list[FeatureDefinition]:
        return [
            FeatureDefinition(name=f"cal_{p}", availability=FeatureAvailability.KNOWN_IN_ADVANCE,
                              description=f"calendar {p} of the target date")
            for p in self.parts
        ]

    def describe(self) -> dict[str, Any]:
        return {"transformer": "CalendarFeatures", "parts": list(self.parts)}

    def _compute(self, frame: pd.DataFrame) -> pd.DataFrame:
        t = pd.to_datetime(frame[self.time_column])
        doy = t.dt.dayofyear.astype(float)
        year_len = np.where(t.dt.is_leap_year, 366.0, 365.0)
        dow = t.dt.dayofweek.astype(float)
        values = {
            "day_of_week": dow,
            "day_of_month": t.dt.day.astype(float),
            "day_of_year": doy,
            "week_of_year": t.dt.isocalendar().week.astype(float),
            "month": t.dt.month.astype(float),
            "quarter": t.dt.quarter.astype(float),
            "year": t.dt.year.astype(float),
            "is_weekend": (dow >= 5).astype(float),
            "is_month_start": t.dt.is_month_start.astype(float),
            "is_month_end": t.dt.is_month_end.astype(float),
            "day_of_week_sin": np.sin(2 * np.pi * dow / 7.0),
            "day_of_week_cos": np.cos(2 * np.pi * dow / 7.0),
            "day_of_year_sin": np.sin(2 * np.pi * (doy - 1) / year_len),
            "day_of_year_cos": np.cos(2 * np.pi * (doy - 1) / year_len),
        }
        return pd.DataFrame({f"cal_{p}": np.asarray(values[p], dtype=float) for p in self.parts}, index=frame.index)


class _EntityTimeline:
    """Per-entity dense daily arrays used for exact date arithmetic."""

    def __init__(self, frame: pd.DataFrame, entity_keys: Sequence[str], time_column: str) -> None:
        days = pd.to_datetime(frame[time_column]).to_numpy("datetime64[D]").astype(np.int64)
        self.groups: list[tuple[np.ndarray, np.ndarray]] = []
        for positions in frame.groupby(list(entity_keys), sort=True, observed=True).indices.values():
            positions = np.asarray(positions)
            d = days[positions]
            if np.unique(d).size != d.size:
                raise ValueError("duplicate entity/timestamp rows; validate the dataset first")
            offsets = d - d.min()
            self.groups.append((positions, offsets))
        self.n_rows = len(frame)

    def dense(self, values: np.ndarray, positions: np.ndarray, offsets: np.ndarray) -> np.ndarray:
        arr = np.full(int(offsets.max()) + 1, np.nan)
        arr[offsets] = values[positions]
        return arr


class LagFeatures(FeatureTransformer):
    """Value of ``source_column`` exactly ``k`` days earlier for the same entity."""

    def __init__(
        self,
        source_column: str,
        *,
        entity_keys: Sequence[str],
        time_column: str,
        lags_days: Sequence[int],
        task: ForecastTask,
    ) -> None:
        super().__init__()
        if not lags_days:
            raise ValueError("at least one lag is required")
        short = [k for k in lags_days if k < task.min_lag_days]
        if short:
            raise LeakageError(f"lags {short} are shorter than min_lag_days={task.min_lag_days}")
        self.source_column = source_column
        self.entity_keys = tuple(entity_keys)
        self.time_column = time_column
        self.lags_days = tuple(sorted(set(lags_days)))
        self.min_lag_days = task.min_lag_days

    @property
    def required_history_days(self) -> int:
        return max(self.lags_days)

    def name_for(self, lag: int) -> str:
        return f"{self.source_column}_lag_{lag}d"

    def output_features(self) -> list[FeatureDefinition]:
        return [
            FeatureDefinition(name=self.name_for(k), availability=FeatureAvailability.LAGGED,
                              description=f"{self.source_column} observed {k} days before the target date")
            for k in self.lags_days
        ]

    def describe(self) -> dict[str, Any]:
        return {"transformer": "LagFeatures", "source": self.source_column, "lags_days": list(self.lags_days)}

    def _compute(self, frame: pd.DataFrame) -> pd.DataFrame:
        timeline = _EntityTimeline(frame, self.entity_keys, self.time_column)
        values = pd.to_numeric(frame[self.source_column], errors="coerce").to_numpy(dtype=float)
        out = {k: np.full(len(frame), np.nan) for k in self.lags_days}
        for positions, offsets in timeline.groups:
            dense = timeline.dense(values, positions, offsets)
            for k in self.lags_days:
                idx = offsets - k
                ok = idx >= 0
                out[k][positions[ok]] = dense[idx[ok]]
        return pd.DataFrame({self.name_for(k): out[k] for k in self.lags_days}, index=frame.index)


class RollingFeatures(FeatureTransformer):
    """Rolling statistics of ``source_column`` over windows ending ``min_lag_days`` before the target."""

    def __init__(
        self,
        source_column: str,
        *,
        entity_keys: Sequence[str],
        time_column: str,
        windows_days: Sequence[int],
        statistics: Sequence[str],
        task: ForecastTask,
        min_periods: int | None = None,
    ) -> None:
        super().__init__()
        if not windows_days or not statistics:
            raise ValueError("windows and statistics are required")
        unknown = sorted(set(statistics) - set(_ROLLING_STATS))
        if unknown:
            raise ValueError(f"unknown rolling statistics: {unknown}")
        if any(w < 1 for w in windows_days):
            raise ValueError("windows must be positive")
        self.source_column = source_column
        self.entity_keys = tuple(entity_keys)
        self.time_column = time_column
        self.windows_days = tuple(sorted(set(windows_days)))
        self.statistics = tuple(statistics)
        self.offset_days = task.min_lag_days
        self.min_periods = min_periods

    @property
    def required_history_days(self) -> int:
        return self.offset_days + max(self.windows_days) - 1

    def name_for(self, window: int, stat: str) -> str:
        return f"{self.source_column}_roll_{stat}_{window}d_off{self.offset_days}d"

    def _min_periods(self, window: int) -> int:
        mp = window if self.min_periods is None else self.min_periods
        if "std" in self.statistics:
            mp = max(mp, 2)
        return min(mp, window) if window > 1 else 1

    def output_features(self) -> list[FeatureDefinition]:
        return [
            FeatureDefinition(
                name=self.name_for(w, s),
                availability=FeatureAvailability.LAGGED,
                description=f"{s} of {self.source_column} over {w} days ending {self.offset_days} days before the target",
            )
            for w in self.windows_days
            for s in self.statistics
        ]

    def describe(self) -> dict[str, Any]:
        return {
            "transformer": "RollingFeatures",
            "source": self.source_column,
            "windows_days": list(self.windows_days),
            "statistics": list(self.statistics),
            "offset_days": self.offset_days,
            "min_periods": self.min_periods,
        }

    def _compute(self, frame: pd.DataFrame) -> pd.DataFrame:
        timeline = _EntityTimeline(frame, self.entity_keys, self.time_column)
        values = pd.to_numeric(frame[self.source_column], errors="coerce").to_numpy(dtype=float)
        out = {(w, s): np.full(len(frame), np.nan) for w in self.windows_days for s in self.statistics}
        for positions, offsets in timeline.groups:
            dense = pd.Series(timeline.dense(values, positions, offsets))
            idx = offsets - self.offset_days
            ok = idx >= 0
            for w in self.windows_days:
                rolling = dense.rolling(w, min_periods=self._min_periods(w))
                for s in self.statistics:
                    series = getattr(rolling, s)().to_numpy()
                    out[(w, s)][positions[ok]] = series[idx[ok]]
        return pd.DataFrame(
            {self.name_for(w, s): out[(w, s)] for w in self.windows_days for s in self.statistics}, index=frame.index
        )
