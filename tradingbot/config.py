"""Load and validate config.yaml and secrets from .env.

Two objects come out of this module:

* ``AppConfig``: everything in config.yaml. Safe to log and snapshot.
* ``Secrets``: Alpaca keys from the environment. Never logged or snapshotted.

Keeping them separate means a config snapshot can never leak a key.
"""

from __future__ import annotations

import os
from datetime import date, time
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

PAPER_BASE_URL = "https://paper-api.alpaca.markets"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"


class ConfigError(ValueError):
    """Raised when configuration is missing, malformed, or unsafe."""


class _Strict(BaseModel):
    """Base model: reject unknown keys and make instances immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ExecutionConfig(_Strict):
    dry_run: bool = True


class StrategyConfig(_Strict):
    name: str = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)


class DataConfig(_Strict):
    history_calendar_days: int = Field(default=365, ge=30)
    max_retries: int = Field(default=3, ge=1, le=10)
    retry_backoff_seconds: float = Field(default=2.0, ge=0)
    max_staleness_days: int = Field(default=5, ge=1)


class RiskConfig(_Strict):
    kill_switch: bool = False
    long_only: bool = True
    max_position_weight: float = Field(gt=0, le=1)
    max_total_exposure: float = Field(gt=0, le=1)
    cash_buffer: float = Field(ge=0, lt=1)
    daily_loss_limit: float = Field(gt=0, lt=1)

    @property
    def effective_exposure_cap(self) -> float:
        """The tighter of the exposure cap and the cash-buffer cap."""
        return min(self.max_total_exposure, 1.0 - self.cash_buffer)


class OrdersConfig(_Strict):
    min_trade_notional: float = Field(default=50.0, ge=0)
    min_drift: float = Field(default=0.01, ge=0, lt=1)
    time_in_force: Literal["day"] = "day"


class BrokerConfig(_Strict):
    paper: bool = True
    base_url: str = PAPER_BASE_URL
    simulated_starting_cash: float = Field(default=100_000.0, gt=0)
    request_timeout_seconds: float = Field(default=15.0, gt=0, le=60)

    @field_validator("paper")
    @classmethod
    def _must_be_paper(cls, v: bool) -> bool:
        if v is not True:
            raise ValueError("broker.paper must be true. This bot only trades on Alpaca paper.")
        return v

    @field_validator("base_url")
    @classmethod
    def _must_be_paper_url(cls, v: str) -> str:
        if v.rstrip("/") != PAPER_BASE_URL:
            raise ValueError(f"broker.base_url must be {PAPER_BASE_URL!r}, got {v!r}.")
        return v.rstrip("/")


class LoggingConfig(_Strict):
    db_path: str = "data/runs.db"
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @property
    def resolved_db_path(self) -> Path:
        p = Path(self.db_path)
        return p if p.is_absolute() else PROJECT_ROOT / p


class TrialConfig(_Strict):
    armed: bool = False
    name: str = Field(default="paper-trial", pattern=r"^[a-zA-Z0-9_-]{1,40}$")
    start: date | None = None
    recovery_deadline: time = time(10, 45)
    max_attempts: int = Field(default=3, ge=1, le=12)

    @model_validator(mode="after")
    def _valid_trial(self):
        if self.armed and self.start is None:
            raise ValueError("An armed trial requires a start date.")
        if self.recovery_deadline.tzinfo or not time(9, 45) < self.recovery_deadline <= time(15, 59):
            raise ValueError("Recovery deadline must be a New York time after 09:45 and before 16:00.")
        return self


class AppConfig(_Strict):
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    strategy: StrategyConfig
    universe: list[str] = Field(min_length=1)
    data: DataConfig = Field(default_factory=DataConfig)
    risk: RiskConfig
    orders: OrdersConfig = Field(default_factory=OrdersConfig)
    broker: BrokerConfig = Field(default_factory=BrokerConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    trial: TrialConfig = Field(default_factory=TrialConfig)

    @field_validator("universe")
    @classmethod
    def _normalize_universe(cls, v: list[str]) -> list[str]:
        tickers = [t.strip().upper() for t in v]
        if any(not t for t in tickers):
            raise ValueError("universe contains an empty ticker.")
        if len(set(tickers)) != len(tickers):
            raise ValueError("universe contains duplicate tickers.")
        return tickers

    @model_validator(mode="after")
    def _position_cap_fits_exposure_cap(self) -> AppConfig:
        if self.trial.armed and not self.execution.dry_run and not Path(self.logging.db_path).is_absolute():
            raise ValueError("An armed trial requires an absolute persistent SQLite path.")
        if self.risk.max_position_weight > self.risk.effective_exposure_cap:
            raise ValueError(
                "risk.max_position_weight exceeds the effective exposure cap "
                f"({self.risk.effective_exposure_cap:.2f}). Check the risk settings."
            )
        return self

    def snapshot(self) -> dict[str, Any]:
        """JSON-safe dict of the full config, for the run log. Contains no secrets."""
        return self.model_dump(mode="json")


class Secrets(BaseModel):
    """Alpaca credentials from the environment. Optional, so dry runs work without keys."""

    model_config = ConfigDict(frozen=True)

    api_key: SecretStr | None = None
    secret_key: SecretStr | None = None
    base_url: str | None = None
    account_id: SecretStr | None = None
    scored_account_id: SecretStr | None = None  # verification must use a different paper account

    @property
    def has_alpaca_keys(self) -> bool:
        return bool(self.api_key and self.secret_key)


def load_config(path: str | Path = DEFAULT_CONFIG_PATH) -> AppConfig:
    """Read and validate config.yaml. Raises ConfigError with a readable message."""
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Could not parse {path}: {exc}") from exc
    try:
        return AppConfig.model_validate(raw)
    except Exception as exc:  # pydantic.ValidationError, re-raised with context
        raise ConfigError(f"Invalid config in {path}:\n{exc}") from exc


def load_secrets(env_path: str | Path = DEFAULT_ENV_PATH) -> Secrets:
    """Load Alpaca keys from .env (if present) and the process environment.

    Existing environment variables take precedence over .env. Empty values count as unset.
    """
    load_dotenv(env_path, override=False)

    def _get(name: str) -> str | None:
        value = os.getenv(name, "").strip()
        return value or None

    api_key = _get("ALPACA_API_KEY")
    secret_key = _get("ALPACA_SECRET_KEY")
    return Secrets(
        api_key=SecretStr(api_key) if api_key else None,
        secret_key=SecretStr(secret_key) if secret_key else None,
        base_url=_get("ALPACA_BASE_URL"),
        account_id=SecretStr(v) if (v := _get("ALPACA_ACCOUNT_ID")) else None,
        scored_account_id=SecretStr(v) if (v := _get("ALPACA_SCORED_ACCOUNT_ID")) else None,
    )


if __name__ == "__main__":
    # Quick manual check: python -m tradingbot.config
    cfg = load_config()
    secrets = load_secrets()
    print(f"Config OK: strategy={cfg.strategy.name}, universe={cfg.universe}")
    print(f"dry_run={cfg.execution.dry_run}, kill_switch={cfg.risk.kill_switch}")
    print(f"effective exposure cap={cfg.risk.effective_exposure_cap:.2f}")
    print(f"Alpaca keys present: {secrets.has_alpaca_keys}")
