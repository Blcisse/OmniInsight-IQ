"""Retail forecasting command line.

Run from the repository root:

    PYTHONPATH=backend python -m src.app.services.forecasting_retail.run \
        --config domains/forecasting/configs/retail/baseline.json --stage generate
    PYTHONPATH=backend python -m src.app.services.forecasting_retail.run \
        --config domains/forecasting/configs/retail/baseline.json --stage prepare [--data path.csv]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from src.app.services.forecasting_domain.config import resolve_path

from .dataset import DATA_FILENAME, load_retail_csv, save_generated_dataset, to_validated_retail
from .scenarios import RetailScenario
from .synthetic import generate_synthetic_retail


def run_generate(scenario: RetailScenario, output_dir: Path | None = None) -> dict[str, Any]:
    data = generate_synthetic_retail(scenario.params.generator)
    validated = to_validated_retail(
        data.frame, exogenous_known_in_advance=scenario.params.exogenous_known_in_advance, require_complete_panel=True
    )
    prepared = scenario.prepare(validated, synthetic=True)  # verifies partitions + shift alignment
    paths = save_generated_dataset(
        data,
        output_dir or scenario.generated_data_dir,
        validated=validated,
        extra_manifest={
            "experiment_id": scenario.config.experiment_id,
            "config_hash": scenario.config_hash,
            "partitions": prepared.partitions.summary(),
        },
    )
    return {"stage": "generate", "config_hash": scenario.config_hash, "data_path": str(paths.data),
            "manifest_path": str(paths.manifest), **prepared.summary()}


def run_prepare(scenario: RetailScenario, data_path: Path | None = None) -> dict[str, Any]:
    synthetic = data_path is None
    path = data_path or scenario.generated_data_dir / DATA_FILENAME
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found; run --stage generate first or pass --data")
    validated = load_retail_csv(path, exogenous_known_in_advance=scenario.params.exogenous_known_in_advance)
    prepared = scenario.prepare(validated, synthetic=synthetic)
    return {"stage": "prepare", "config_hash": scenario.config_hash, "data_path": str(path),
            "quality_warnings": list(validated.report.warnings), **prepared.summary()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OIIQ retail forecasting")
    parser.add_argument("--config", required=True)
    parser.add_argument("--stage", required=True, choices=["generate", "prepare"])
    parser.add_argument("--data", help="retail CSV for --stage prepare (defaults to the generated dataset)")
    parser.add_argument("--output-dir", help="directory for --stage generate (defaults to the domain data dir)")
    args = parser.parse_args(argv)

    scenario = RetailScenario.from_file(resolve_path(args.config))
    if args.stage == "generate":
        out = run_generate(scenario, resolve_path(args.output_dir) if args.output_dir else None)
    else:
        out = run_prepare(scenario, resolve_path(args.data) if args.data else None)
    json.dump(out, sys.stdout, indent=2, default=str)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
