"""Retail dataset adapter: generated or user-supplied CSV → validated generic dataset."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from src.app.services.forecasting_domain import core_bridge
from src.app.services.forecasting_domain.config import canonical_json
from src.app.services.forecasting_domain.data.validation import (
    DatasetValidationError,
    ValidatedDataset,
    validate_dataset,
)

from .schema import (
    CANONICAL_COLUMNS,
    DATE,
    OPTIONAL_COLUMNS,
    PROMO,
    REQUIRED_COLUMNS,
    RetailColumnMapping,
    retail_dataset_spec,
)
from .synthetic import SyntheticRetailData

DATA_FILENAME = "retail_data.csv"
MANIFEST_FILENAME = "manifest.json"


def to_validated_retail(
    frame: pd.DataFrame,
    *,
    mapping: RetailColumnMapping | None = None,
    exogenous_known_in_advance: bool = True,
    require_complete_panel: bool = False,
) -> ValidatedDataset:
    """Rename source columns to the retail schema and validate against the generic contract."""
    mapping = mapping or RetailColumnMapping()
    work = frame.rename(columns=mapping.rename_map())
    missing = [c for c in REQUIRED_COLUMNS if c not in work.columns]
    if missing:
        raise DatasetValidationError(f"retail data is missing required columns: {missing}")
    optional = [c for c in OPTIONAL_COLUMNS if c in work.columns]
    if PROMO in work.columns:
        bad = ~work[PROMO].isin([0, 1, True, False]) & work[PROMO].notna()
        if bad.any():
            raise DatasetValidationError(f"{PROMO!r} must be 0/1; found {int(bad.sum())} other values")
    spec = retail_dataset_spec(exogenous_known_in_advance=exogenous_known_in_advance, optional_columns=optional)
    return validate_dataset(work, spec, require_complete_panel=require_complete_panel)


def load_retail_csv(
    path: str | Path,
    *,
    mapping: RetailColumnMapping | None = None,
    exogenous_known_in_advance: bool = True,
    require_complete_panel: bool = False,
) -> ValidatedDataset:
    """Load a generated or user-supplied retail CSV through the core tabular loader."""
    frame = core_bridge.load_tabular(path)
    return to_validated_retail(
        frame,
        mapping=mapping,
        exogenous_known_in_advance=exogenous_known_in_advance,
        require_complete_panel=require_complete_panel,
    )


@dataclass(frozen=True)
class GeneratedDatasetPaths:
    directory: Path
    data: Path
    manifest: Path


def save_generated_dataset(
    data: SyntheticRetailData,
    directory: str | Path,
    *,
    validated: ValidatedDataset,
    extra_manifest: dict[str, Any] | None = None,
) -> GeneratedDatasetPaths:
    """Write the dataset (CSV, canonical columns) and a manifest of its known generation parameters."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    data_path = directory / DATA_FILENAME
    frame = data.frame.loc[:, list(CANONICAL_COLUMNS)].copy()
    frame[DATE] = frame[DATE].dt.strftime("%Y-%m-%d")
    frame.to_csv(data_path, index=False, lineterminator="\n")
    q = validated.report
    manifest = {
        "dataset_fingerprint": validated.fingerprint,
        "rows": q.n_rows,
        "entities": q.n_entities,
        "time_min": str(q.time_min),
        "time_max": str(q.time_max),
        "columns": list(CANONICAL_COLUMNS),
        "known_generation_parameters": data.truth.to_manifest(),
        **(extra_manifest or {}),
    }
    manifest_path = directory / MANIFEST_FILENAME
    manifest_path.write_text(json.dumps(json.loads(canonical_json(manifest)), indent=2) + "\n", encoding="utf-8")
    return GeneratedDatasetPaths(directory=directory, data=data_path, manifest=manifest_path)
