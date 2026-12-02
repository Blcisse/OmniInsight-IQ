"""Generic dataset preparation: validate → plan partitions → fit features on train → partition."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

import pandas as pd

from .config import PartitionLayout, canonical_json
from .contracts import DatasetSpec, FeatureDefinition, ForecastTask, PartitionName, PartitionSpec
from .data.partitioning import PartitionedData, apply_partitions, plan_partitions
from .data.validation import DataQualityReport, ValidatedDataset, validate_dataset
from .features.base import FeaturePipeline, model_feature_definitions


@dataclass(frozen=True)
class PreparedDataset:
    """Model-ready partitions. The full unpartitioned frame is intentionally not retained."""

    spec: DatasetSpec
    task: ForecastTask
    quality: DataQualityReport
    partition_spec: PartitionSpec
    pipeline: FeaturePipeline
    partitions: PartitionedData
    model_features: tuple[FeatureDefinition, ...]

    @property
    def data_fingerprint(self) -> str:
        assert self.quality.fingerprint is not None
        return self.quality.fingerprint

    @property
    def model_feature_names(self) -> list[str]:
        return [f.name for f in self.model_features]

    @property
    def categorical_feature_names(self) -> list[str]:
        return [f.name for f in self.model_features if f.kind.value == "categorical"]

    @property
    def key_columns(self) -> list[str]:
        return [*self.spec.entity_keys, self.spec.time_column]

    @property
    def partition_fingerprint(self) -> str:
        return self.partitions.fingerprint(self.key_columns)

    @property
    def feature_fingerprint(self) -> str:
        payload = {
            "model_features": [f.model_dump(mode="json") for f in self.model_features],
            "pipeline": self.pipeline.describe(),
            "fit_window": self.pipeline.fit_window.model_dump(mode="json") if self.pipeline.fit_window else None,
        }
        return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()

    def summary(self) -> dict[str, Any]:
        return {
            "dataset": self.spec.name,
            "data_fingerprint": self.data_fingerprint,
            "rows": self.quality.n_rows,
            "entities": self.quality.n_entities,
            "time_min": str(self.quality.time_min),
            "time_max": str(self.quality.time_max),
            "horizon_days": self.task.horizon_days,
            "min_lag_days": self.task.min_lag_days,
            "gap_days": self.partition_spec.gap_days,
            "feature_warmup_days": self.pipeline.required_history_days,
            "partition_fingerprint": self.partition_fingerprint,
            "feature_fingerprint": self.feature_fingerprint,
            "partitions": self.partitions.summary(),
            "gap_rows": self.partitions.gap_rows,
            "n_model_features": len(self.model_features),
            "model_features": self.model_feature_names,
        }


def prepare_dataset(
    data: pd.DataFrame | ValidatedDataset,
    *,
    spec: DatasetSpec,
    task: ForecastTask,
    layout: PartitionLayout,
    pipeline: FeaturePipeline,
) -> PreparedDataset:
    validated = data if isinstance(data, ValidatedDataset) else validate_dataset(data, spec)
    if validated.spec != spec:
        raise ValueError("validated dataset was produced for a different DatasetSpec")
    q = validated.report
    assert q.time_min is not None and q.time_max is not None
    pspec = plan_partitions(q.time_min, q.time_max, layout, task, required_history_days=pipeline.required_history_days)
    pipeline.fit(validated.frame, fit_window=pspec.window(PartitionName.TRAIN))
    features = pipeline.transform(validated.frame)
    partitions = apply_partitions(features, pspec, spec.time_column)
    return PreparedDataset(
        spec=spec,
        task=task,
        quality=q,
        partition_spec=pspec,
        pipeline=pipeline,
        partitions=partitions,
        model_features=tuple(model_feature_definitions(spec, pipeline)),
    )
