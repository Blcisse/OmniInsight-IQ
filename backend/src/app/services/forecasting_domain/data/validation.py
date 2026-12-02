"""Generic dataset validation, quality reporting and fingerprinting."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict

from ..contracts import DatasetSpec, FeatureKind


class DataQualityReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset_name: str
    n_rows: int
    n_entities: int
    n_timestamps: int
    time_min: date | None
    time_max: date | None
    duplicate_key_rows: int
    missing_values: dict[str, int]
    invalid_values: dict[str, int]
    panel_completeness: float
    input_chronologically_sorted: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    fingerprint: str | None = None

    @property
    def ok(self) -> bool:
        return not self.errors


class DatasetValidationError(ValueError):
    def __init__(self, message: str, report: DataQualityReport | None = None) -> None:
        super().__init__(message)
        self.report = report


@dataclass(frozen=True)
class ValidatedDataset:
    """A canonical, typed copy of the data: sorted by entity keys then time."""

    frame: pd.DataFrame
    spec: DatasetSpec
    report: DataQualityReport

    @property
    def fingerprint(self) -> str:
        assert self.report.fingerprint is not None
        return self.report.fingerprint


def dataset_fingerprint(frame: pd.DataFrame, spec: DatasetSpec) -> str:
    """sha256 over column names, dtypes and values of the spec's columns in canonical order."""
    cols = [c for c in spec.all_columns if c in frame.columns]
    canon = frame.loc[:, cols].sort_values([*spec.entity_keys, spec.time_column], kind="mergesort")
    digest = hashlib.sha256()
    digest.update(spec.model_dump_json().encode("utf-8"))
    for col in cols:
        digest.update(f"{col}:{canon[col].dtype}\n".encode("utf-8"))
    digest.update(pd.util.hash_pandas_object(canon, index=False).to_numpy().tobytes())
    return digest.hexdigest()


def _is_sorted(frame: pd.DataFrame, keys: list[str], time_col: str) -> bool:
    if frame.empty:
        return True
    ordered = frame.groupby(keys, sort=False, observed=True)[time_col].apply(lambda s: s.is_monotonic_increasing)
    return bool(ordered.all())


def validate_dataset(
    frame: pd.DataFrame,
    spec: DatasetSpec,
    *,
    require_complete_panel: bool = False,
    min_rows: int = 1,
) -> ValidatedDataset:
    """Validate ``frame`` against ``spec`` and return a canonical typed copy.

    Raises ``DatasetValidationError`` (carrying the quality report) on any error.
    """
    if not isinstance(frame, pd.DataFrame):
        raise TypeError("frame must be a pandas DataFrame")
    missing_cols = [c for c in spec.required_columns if c not in frame.columns]
    if missing_cols:
        raise DatasetValidationError(f"missing required columns: {missing_cols}")
    if len(frame) < min_rows:
        raise DatasetValidationError(f"dataset has {len(frame)} rows; at least {min_rows} required")

    errors: list[str] = []
    warnings: list[str] = []
    missing: dict[str, int] = {}
    invalid: dict[str, int] = {}
    keys = list(spec.entity_keys)
    tcol, ycol = spec.time_column, spec.target_column

    present = [c for c in spec.all_columns if c in frame.columns]
    absent_optional = [f.name for f in spec.features if not f.required and f.name not in frame.columns]
    if absent_optional:
        warnings.append(f"optional feature columns absent: {absent_optional}")
    work = frame.loc[:, present].copy()

    # Entity keys -----------------------------------------------------------
    for k in keys:
        n_null = int(work[k].isna().sum())
        missing[k] = n_null
        if n_null:
            errors.append(f"entity key {k!r} has {n_null} missing values")
        work[k] = work[k].astype("string").str.strip().astype(object)
        n_blank = int((work[k] == "").sum())
        if n_blank:
            invalid[k] = n_blank
            errors.append(f"entity key {k!r} has {n_blank} blank values")

    # Timestamps ------------------------------------------------------------
    raw_t = work[tcol]
    parsed = pd.to_datetime(raw_t, errors="coerce")
    if isinstance(parsed.dtype, pd.DatetimeTZDtype):
        errors.append(f"time column {tcol!r} is timezone-aware; supply naive local dates")
        parsed = parsed.dt.tz_localize(None)
    n_bad_t = int(parsed.isna().sum())
    missing[tcol] = int(raw_t.isna().sum())
    invalid[tcol] = n_bad_t - missing[tcol]
    if n_bad_t:
        errors.append(f"time column {tcol!r} has {n_bad_t} missing or unparseable values")
    if spec.frequency == "D":
        off_grid = int((parsed.dropna() != parsed.dropna().dt.normalize()).sum())
        if off_grid:
            invalid[tcol] += off_grid
            errors.append(f"time column {tcol!r} has {off_grid} values with a time-of-day for daily frequency")
    work[tcol] = parsed.astype("datetime64[ns]")
    keys_ok = not work[keys].isna().any().any() and not n_bad_t
    input_sorted = _is_sorted(work, keys, tcol) if keys_ok else False

    # Target ----------------------------------------------------------------
    y_num = pd.to_numeric(work[ycol], errors="coerce")
    n_missing_y = int(work[ycol].isna().sum())
    n_non_numeric = int(y_num.isna().sum()) - n_missing_y
    y_arr = y_num.to_numpy(dtype=float)
    n_inf = int(np.isinf(y_arr).sum())
    n_neg = int((y_arr < 0).sum()) if spec.non_negative_target else 0
    missing[ycol] = n_missing_y
    invalid[ycol] = n_non_numeric + n_inf + n_neg
    if n_missing_y:
        errors.append(f"target {ycol!r} has {n_missing_y} missing values")
    if n_non_numeric:
        errors.append(f"target {ycol!r} has {n_non_numeric} non-numeric values")
    if n_inf:
        errors.append(f"target {ycol!r} has {n_inf} infinite values")
    if n_neg:
        errors.append(f"target {ycol!r} has {n_neg} negative values")
    work[ycol] = y_num.astype(float)

    # Features --------------------------------------------------------------
    for feat in spec.features:
        if feat.name not in work.columns:
            continue
        col = work[feat.name]
        n_missing = int(col.isna().sum())
        missing[feat.name] = n_missing
        if feat.kind == FeatureKind.NUMERIC:
            num = pd.to_numeric(col, errors="coerce")
            n_bad = int(num.isna().sum()) - n_missing
            n_inf_f = int(np.isinf(num.to_numpy(dtype=float)).sum())
            invalid[feat.name] = n_bad + n_inf_f
            if n_bad:
                errors.append(f"feature {feat.name!r} has {n_bad} non-numeric values")
            if n_inf_f:
                errors.append(f"feature {feat.name!r} has {n_inf_f} infinite values")
            work[feat.name] = num.astype(float)
        else:
            invalid[feat.name] = 0
            work[feat.name] = col.astype("string").str.strip().astype(object).where(col.notna(), None)
        if n_missing:
            msg = f"feature {feat.name!r} has {n_missing} missing values"
            (errors if feat.required and n_missing == len(work) else warnings).append(msg)

    # Duplicates, ordering, completeness -------------------------------------
    dupes = int(work.duplicated(subset=[*keys, tcol], keep=False).sum())
    if dupes:
        errors.append(f"{dupes} rows share an entity/timestamp key")
    if not input_sorted:
        warnings.append("input rows were not chronologically ordered within entities; canonical order applied")

    work = work.sort_values([*keys, tcol], kind="mergesort").reset_index(drop=True)
    valid_t = work[tcol].dropna()
    n_entities = int(work.groupby(keys, observed=True).ngroups) if not work[keys].isna().any().any() else 0
    completeness = 0.0
    if not errors and len(work):
        spans = work.groupby(keys, observed=True)[tcol].agg(["min", "max"])
        expected = int(((spans["max"] - spans["min"]).dt.days + 1).sum())
        completeness = round(len(work) / expected, 6) if expected else 0.0
        if require_complete_panel and completeness < 1.0:
            errors.append(f"panel is incomplete (completeness={completeness}); complete daily coverage required")

    report = DataQualityReport(
        dataset_name=spec.name,
        n_rows=int(len(work)),
        n_entities=n_entities,
        n_timestamps=int(valid_t.nunique()),
        time_min=None if valid_t.empty else valid_t.min().date(),
        time_max=None if valid_t.empty else valid_t.max().date(),
        duplicate_key_rows=dupes,
        missing_values=missing,
        invalid_values=invalid,
        panel_completeness=completeness,
        input_chronologically_sorted=input_sorted,
        errors=tuple(errors),
        warnings=tuple(warnings),
        fingerprint=None if errors else dataset_fingerprint(work, spec),
    )
    if errors:
        raise DatasetValidationError("; ".join(errors), report)
    return ValidatedDataset(frame=work, spec=spec, report=report)
