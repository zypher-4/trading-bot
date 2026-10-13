"""Config loading and validation. Unsafe or malformed config must fail at load time."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from tradingbot.config import ConfigError, load_config, load_secrets

REPO_CONFIG = Path(__file__).resolve().parent.parent / "config.yaml"


@pytest.fixture
def base_raw() -> dict:
    return yaml.safe_load(REPO_CONFIG.read_text())


def _write(tmp_path: Path, raw: dict) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


def test_repo_config_loads():
    cfg = load_config(REPO_CONFIG)
    assert cfg.execution.dry_run is True, "dry run must be the default"
    assert cfg.broker.paper is True
    assert len(cfg.universe) == 8


def test_effective_cap_is_tighter_of_exposure_and_buffer(tmp_path, base_raw):
    raw = copy.deepcopy(base_raw)
    raw["risk"].update(max_total_exposure=0.98, cash_buffer=0.10)
    assert load_config(_write(tmp_path, raw)).risk.effective_exposure_cap == pytest.approx(0.90)
    raw["risk"].update(max_total_exposure=0.80, cash_buffer=0.05)
    assert load_config(_write(tmp_path, raw)).risk.effective_exposure_cap == pytest.approx(0.80)


def test_unknown_key_rejected(tmp_path, base_raw):
    raw = copy.deepcopy(base_raw)
    raw["risk"]["max_positon_weight"] = 0.2  # typo
    with pytest.raises(ConfigError, match="max_positon_weight"):
        load_config(_write(tmp_path, raw))


@pytest.mark.parametrize(
    "broker_override",
    [
        {"paper": False},
        {"base_url": "https://api.alpaca.markets"},  # live endpoint
        {"base_url": "https://paper-api.alpaca.markets.evil.com"},
    ],
)
def test_non_paper_broker_rejected(tmp_path, base_raw, broker_override):
    raw = copy.deepcopy(base_raw)
    raw["broker"].update(broker_override)
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, raw))


@pytest.mark.parametrize(
    "risk_override",
    [
        {"max_position_weight": 1.5},
        {"max_position_weight": 0},
        {"cash_buffer": -0.1},
        {"daily_loss_limit": 0},
        {"max_position_weight": 0.5, "max_total_exposure": 0.4},  # position cap above exposure cap
    ],
)
def test_invalid_risk_values_rejected(tmp_path, base_raw, risk_override):
    raw = copy.deepcopy(base_raw)
    raw["risk"].update(risk_override)
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, raw))


def test_duplicate_tickers_rejected(tmp_path, base_raw):
    raw = copy.deepcopy(base_raw)
    raw["universe"] = ["SPY", "spy"]
    with pytest.raises(ConfigError, match="duplicate"):
        load_config(_write(tmp_path, raw))


def test_snapshot_is_json_safe_and_has_no_secrets(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "PKTESTKEY")
    cfg = load_config(REPO_CONFIG)
    snap = cfg.snapshot()
    assert "PKTESTKEY" not in str(snap)
    assert snap["risk"]["max_position_weight"] == cfg.risk.max_position_weight


def test_secrets_optional_and_masked(tmp_path, monkeypatch):
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    empty_env = tmp_path / ".env"
    empty_env.write_text("ALPACA_API_KEY=\nALPACA_SECRET_KEY=\n")
    assert load_secrets(empty_env).has_alpaca_keys is False

    monkeypatch.setenv("ALPACA_API_KEY", "PKABC")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "shh")
    secrets = load_secrets(empty_env)
    assert secrets.has_alpaca_keys is True
    assert "shh" not in repr(secrets)
