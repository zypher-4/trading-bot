"""Import a strategy by its config name. Adding a strategy needs no edit outside its own module."""

from __future__ import annotations

import importlib
import inspect
import re

from tradingbot.config import StrategyConfig
from tradingbot.strategies.base import Strategy, StrategyError

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_NOT_STRATEGIES = {"base", "loader"}


def load_strategy(cfg: StrategyConfig) -> Strategy:
    name = cfg.name
    if not _NAME_RE.match(name) or name in _NOT_STRATEGIES:
        raise StrategyError(f"Invalid strategy name {name!r}. Use a module name in tradingbot/strategies/.")
    module_name = f"tradingbot.strategies.{name}"
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name != module_name:
            raise
        raise StrategyError(f"Unknown strategy {name!r}: no module tradingbot/strategies/{name}.py.") from exc

    classes = [
        obj
        for _, obj in inspect.getmembers(module, inspect.isclass)
        if issubclass(obj, Strategy) and obj is not Strategy
        and obj.__module__ == module_name and not inspect.isabstract(obj)
    ]
    if len(classes) != 1:
        raise StrategyError(
            f"{module_name} must define exactly one concrete Strategy subclass, found {len(classes)}."
        )
    try:
        return classes[0](**cfg.params)
    except TypeError as exc:
        raise StrategyError(f"Bad params for strategy {name!r}: {exc}") from exc
