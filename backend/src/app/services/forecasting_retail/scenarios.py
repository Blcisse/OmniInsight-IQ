"""Retail experiment scenarios built from a generic ExperimentConfig."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.app.services.forecasting_domain.config import (
    ConfigError,
    ExperimentConfig,
    config_hash,
    domain_home,
    load_experiment_config,
)
from src.app.services.forecasting_domain.contracts import DatasetSpec, PartitionName, PartitionSpec
from src.app.services.forecasting_domain.data.validation import ValidatedDataset
from src.app.services.forecasting_domain.features import FeaturePipeline
from src.app.services.forecasting_domain.preparation import PreparedDataset, prepare_dataset

from .dataset import DATA_FILENAME, load_retail_csv, to_validated_retail
from .features import RetailFeatureParams, build_retail_feature_pipeline
from .schema import OPTIONAL_COLUMNS, retail_dataset_spec
from .synthetic import SyntheticRetailConfig, generate_synthetic_retail

IMPLEMENTATION_NAME = "retail"


class RetailScenarioParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset_name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    exogenous_known_in_advance: bool = True
    features: RetailFeatureParams = Field(default_factory=RetailFeatureParams)
    generator: SyntheticRetailConfig = Field(default_factory=SyntheticRetailConfig)


class ShiftAlignmentError(ValueError):
    pass


class DatasetIntegrityError(RuntimeError):
    """The stored dataset does not match the dataset its configuration regenerates."""


@dataclass(frozen=True)
class RetailScenario:
    config: ExperimentConfig
    params: RetailScenarioParams

    @classmethod
    def from_config(cls, config: ExperimentConfig) -> "RetailScenario":
        if config.implementation.name != IMPLEMENTATION_NAME:
            raise ConfigError(f"implementation {config.implementation.name!r} is not {IMPLEMENTATION_NAME!r}")
        try:
            params = RetailScenarioParams.model_validate(config.implementation.params)
        except ValidationError as exc:
            raise ConfigError(f"invalid retail parameters: {exc}") from exc
        return cls(config=config, params=params)

    @classmethod
    def from_file(cls, path: str | Path) -> "RetailScenario":
        return cls.from_config(load_experiment_config(path))

    @property
    def config_hash(self) -> str:
        return config_hash(self.config)

    @property
    def generated_data_dir(self) -> Path:
        return domain_home() / "data" / "generated" / "retail" / self.params.dataset_name

    def dataset_spec(self, optional_columns=OPTIONAL_COLUMNS) -> DatasetSpec:
        return retail_dataset_spec(
            exogenous_known_in_advance=self.params.exogenous_known_in_advance, optional_columns=optional_columns
        )

    def feature_pipeline(self, spec: DatasetSpec) -> FeaturePipeline:
        return build_retail_feature_pipeline(spec, self.config.task, self.config.features, self.params.features)

    def check_shift_alignment(self, partition_spec: PartitionSpec) -> None:
        """The shift must start after baseline_eval and no later than recent_diagnostic's first day."""
        shift = self.params.generator.shift
        if not shift.enabled:
            return
        base_end = partition_spec.window(PartitionName.BASELINE_EVAL).end
        diag_start = partition_spec.window(PartitionName.RECENT_DIAGNOSTIC).start
        if not (base_end < shift.start_date <= diag_start):  # type: ignore[operator]
            raise ShiftAlignmentError(
                f"shift starts {shift.start_date}; it must fall after baseline_eval ends ({base_end}) "
                f"and on or before recent_diagnostic starts ({diag_start})"
            )

    def load_verified_dataset(self, data_dir: Path | None = None) -> ValidatedDataset:
        """Load the generated CSV and verify its fingerprint against a fresh regeneration from config."""
        path = (data_dir or self.generated_data_dir) / DATA_FILENAME
        if not path.is_file():
            raise FileNotFoundError(f"{path} not found; run the 'generate' stage first")
        stored = load_retail_csv(path, exogenous_known_in_advance=self.params.exogenous_known_in_advance,
                                 require_complete_panel=True)
        expected = to_validated_retail(generate_synthetic_retail(self.params.generator).frame,
                                       exogenous_known_in_advance=self.params.exogenous_known_in_advance)
        if stored.fingerprint != expected.fingerprint:
            raise DatasetIntegrityError(
                f"{path} fingerprint {stored.fingerprint[:12]} != configured dataset {expected.fingerprint[:12]}; "
                "regenerate it with the 'generate' stage"
            )
        return stored

    def prepare(self, validated: ValidatedDataset, *, synthetic: bool) -> PreparedDataset:
        """Partition and featurise. ``synthetic=True`` also enforces shift/partition alignment."""
        spec = validated.spec
        prepared = prepare_dataset(
            validated, spec=spec, task=self.config.task, layout=self.config.partitions,
            pipeline=self.feature_pipeline(spec),
        )
        if synthetic:
            self.check_shift_alignment(prepared.partition_spec)
        return prepared
