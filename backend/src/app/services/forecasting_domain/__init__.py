"""OIIQ Forecasting Domain — industry-agnostic forecasting foundation.

Industry implementations depend on this package; this package never depends on
an industry implementation, on another OIIQ domain, on the database layer or on
the frontend. OIIQ core utilities are reached only through ``core_bridge``.
"""
from .contracts import (
    MIN_GAP_FLOOR_DAYS,
    MIN_LAG_FLOOR_DAYS,
    PARTITION_ORDER,
    ArtifactRef,
    DatasetSpec,
    EvaluationResult,
    EvaluationStage,
    FeatureAvailability,
    FeatureDefinition,
    FeatureKind,
    ForecastTask,
    MetricSet,
    ModelSpec,
    PartitionName,
    PartitionSpec,
    PartitionWindow,
    RunRecord,
)

__all__ = [
    "MIN_GAP_FLOOR_DAYS",
    "MIN_LAG_FLOOR_DAYS",
    "PARTITION_ORDER",
    "ArtifactRef",
    "DatasetSpec",
    "EvaluationResult",
    "EvaluationStage",
    "FeatureAvailability",
    "FeatureDefinition",
    "FeatureKind",
    "ForecastTask",
    "MetricSet",
    "ModelSpec",
    "PartitionName",
    "PartitionSpec",
    "PartitionWindow",
    "RunRecord",
]
