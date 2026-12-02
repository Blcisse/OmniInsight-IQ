"""Train-only categorical encoding."""
from __future__ import annotations

from typing import Any, Sequence

import numpy as np
import pandas as pd

from ..contracts import FeatureAvailability, FeatureDefinition, FeatureKind
from .base import FeatureTransformer

UNKNOWN_CODE = -1


class CategoricalCodeEncoder(FeatureTransformer):
    """Maps category labels to stable integer codes learned from train rows only.

    Labels first seen after the train window map to ``UNKNOWN_CODE``.
    """

    stateful = True

    def __init__(self, columns: Sequence[str], *, availability: FeatureAvailability = FeatureAvailability.STATIC) -> None:
        super().__init__()
        if not columns:
            raise ValueError("at least one column is required")
        self.columns = tuple(columns)
        self.availability = availability
        self.vocabulary_: dict[str, dict[str, int]] = {}

    def output_features(self) -> list[FeatureDefinition]:
        return [
            FeatureDefinition(name=f"{c}_code", kind=FeatureKind.CATEGORICAL, availability=self.availability,
                              description=f"train-fitted integer code of {c}")
            for c in self.columns
        ]

    def describe(self) -> dict[str, Any]:
        return {"transformer": "CategoricalCodeEncoder", "columns": list(self.columns)}

    def _fit(self, frame: pd.DataFrame) -> None:
        self.vocabulary_ = {
            c: {label: i for i, label in enumerate(sorted(frame[c].dropna().astype(str).unique()))}
            for c in self.columns
        }

    def _compute(self, frame: pd.DataFrame) -> pd.DataFrame:
        out = {}
        for c in self.columns:
            mapped = frame[c].astype(str).map(self.vocabulary_[c])
            mapped[frame[c].isna()] = np.nan
            out[f"{c}_code"] = mapped.fillna(UNKNOWN_CODE).astype(np.int64).to_numpy()
        return pd.DataFrame(out, index=frame.index)
