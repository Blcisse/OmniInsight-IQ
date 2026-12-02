"""CD1 gate 2: configuration loading, validation and deterministic hashing."""
from __future__ import annotations

import json

import pytest

from src.app.services.forecasting_domain.config import (
    ConfigError,
    ExperimentConfig,
    capture_environment,
    config_hash,
    load_experiment_config,
    parse_experiment_config,
    repo_root,
    resolve_path,
)

from ..conftest import BASELINE_CONFIG, REPO_ROOT


def test_baseline_config_loads():
    cfg = load_experiment_config(BASELINE_CONFIG)
    assert cfg.experiment_id == "retail_baseline"
    assert cfg.task.horizon_days == 7 and cfg.task.min_lag_days == 7
    assert cfg.partitions.gap_days == 7
    assert cfg.implementation.name == "retail"
    assert cfg.reproducibility.seed == 42


def test_minimal_config_defaults(minimal_config):
    cfg = parse_experiment_config(minimal_config)
    assert cfg.task.horizon_days == 7
    assert cfg.features.target_lags_days == (7, 14, 21, 28)
    assert cfg.models == ()


def test_hash_is_deterministic_and_order_independent(tmp_path, minimal_config):
    a = parse_experiment_config(minimal_config)
    b = parse_experiment_config(json.loads(json.dumps(minimal_config, sort_keys=True)))
    assert config_hash(a) == config_hash(b) == config_hash(parse_experiment_config(minimal_config))
    path = tmp_path / "c.json"
    path.write_text(json.dumps(dict(reversed(list(minimal_config.items()))), indent=4))
    assert config_hash(load_experiment_config(path)) == config_hash(a)
    assert len(config_hash(a)) == 64


def test_explicit_defaults_hash_like_implicit_ones(minimal_config):
    explicit = dict(minimal_config, reproducibility={"seed": 42}, partitions={"gap_days": 7})
    assert config_hash(parse_experiment_config(explicit)) == config_hash(parse_experiment_config(minimal_config))


def test_hash_changes_with_any_value(minimal_config):
    base = config_hash(parse_experiment_config(minimal_config))
    changed = dict(minimal_config, reproducibility={"seed": 43})
    assert config_hash(parse_experiment_config(changed)) != base
    changed = dict(minimal_config, implementation={"name": "toy", "params": {"k": 2}})
    assert config_hash(parse_experiment_config(changed)) != base


def test_horizon_is_configurable(minimal_config):
    cfg = parse_experiment_config(
        dict(minimal_config, task={"horizon_days": 14}, partitions={"gap_days": 14}, features={"target_lags_days": [14, 28]})
    )
    assert cfg.task.min_lag_days == 14


@pytest.mark.parametrize(
    "patch",
    [
        {"task": {"horizon_days": 14}},  # default gap 7 < horizon 14
        {"features": {"target_lags_days": [1, 7]}},  # lag shorter than min lag
        {"partitions": {"gap_days": 3}},
        {"models": [{"name": "m"}]},  # missing explicit artifact version
        {"models": [{"name": "m", "artifact_version": "v1"}, {"name": "m", "artifact_version": "v2"}]},
        {"surprise": True},
        {"experiment_id": "Bad Id"},
        {"features": {"rolling_statistics": ["median"]}},
    ],
)
def test_invalid_configs_rejected(minimal_config, patch):
    with pytest.raises(ConfigError):
        parse_experiment_config(dict(minimal_config, **patch))


def test_explicit_model_versions_accepted(minimal_config):
    cfg = parse_experiment_config(
        dict(minimal_config, models=[{"name": "m", "label": "m_a", "artifact_version": "v1", "seed": 1}])
    )
    assert cfg.models[0].artifact_ref().version == "v1"


def test_load_errors(tmp_path):
    with pytest.raises(ConfigError):
        load_experiment_config(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(ConfigError):
        load_experiment_config(bad)
    arr = tmp_path / "arr.json"
    arr.write_text("[]")
    with pytest.raises(ConfigError):
        load_experiment_config(arr)


def test_paths_and_environment():
    assert repo_root() == REPO_ROOT
    assert resolve_path("domains/forecasting") == REPO_ROOT / "domains" / "forecasting"
    env = capture_environment()
    assert set(env) == {"python_version", "library_versions", "git_commit"}
    assert env["library_versions"]["scikit-learn"] == "1.7.1"


def test_config_model_is_frozen(minimal_config):
    cfg = parse_experiment_config(minimal_config)
    assert isinstance(cfg, ExperimentConfig)
    with pytest.raises(Exception):
        cfg.experiment_id = "x"
