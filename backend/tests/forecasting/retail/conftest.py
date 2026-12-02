"""Session-scoped retail fixtures built from the committed baseline configuration."""
from __future__ import annotations

import pytest

from src.app.services.forecasting_retail.dataset import to_validated_retail
from src.app.services.forecasting_retail.scenarios import RetailScenario
from src.app.services.forecasting_retail.synthetic import generate_synthetic_retail

from ..conftest import BASELINE_CONFIG


@pytest.fixture(scope="session")
def scenario() -> RetailScenario:
    return RetailScenario.from_file(BASELINE_CONFIG)


@pytest.fixture(scope="session")
def synthetic(scenario):
    return generate_synthetic_retail(scenario.params.generator)


@pytest.fixture(scope="session")
def validated(synthetic, scenario):
    return to_validated_retail(
        synthetic.frame, exogenous_known_in_advance=scenario.params.exogenous_known_in_advance,
        require_complete_panel=True,
    )


@pytest.fixture(scope="session")
def prepared(scenario, validated):
    return scenario.prepare(validated, synthetic=True)
