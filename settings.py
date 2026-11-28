"""config.yaml loader and startup validation.

The loader is intentionally strict: a missing key, a looser internal limit than the
handbook allows, or a universe that does not contain a symbol the strategy trades is
a startup error, not a silent default.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import yaml

DEFAULT_PATH = os.environ.get("MOOMOO_CONFIG", "config.yaml")

REQUIRED_SECTIONS = (
    "meta",
    "account",
    "competition_rules",
    "internal",
    "universe",
    "eligibility",
    "strategy",
    "hedge_sleeve",
    "risk",
    "execution",
    "paths",
)

_MISSING = object()


class ConfigError(RuntimeError):
    """Raised when configuration is absent, malformed or self-contradictory."""


@dataclass
class Config:
    raw: dict
    path: str = DEFAULT_PATH

    def get(self, dotted: str, default: Any = _MISSING) -> Any:
        node: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                if default is _MISSING:
                    raise ConfigError(f"config key not found: {dotted}")
                return default
            node = node[part]
        return node

    def section(self, name: str) -> dict:
        value = self.get(name)
        if not isinstance(value, dict):
            raise ConfigError(f"config section {name} must be a mapping")
        return value

    # Convenience accessors used across the codebase.
    @property
    def universe(self) -> dict:
        return self.section("universe")

    @property
    def rules(self) -> dict:
        return self.section("competition_rules")

    @property
    def internal(self) -> dict:
        return self.section("internal")

    @property
    def fees(self) -> dict:
        return self.rules["fees"]

    @property
    def trading_symbols(self) -> list[str]:
        return list(self.universe["trading_symbols"])


def _merge(base: dict, extra: dict) -> None:
    """Overlay `extra` onto `base` section by section; a leaf in `extra` wins."""
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value


def _local_path(resolved: str) -> str | None:
    """Where the operator's overlay lives, or None when it is switched off.

    `MOOMOO_CONFIG_LOCAL` names the file (relative names resolve beside the config) and
    an empty value disables it. The test suite sets it empty: the overlay holds this
    machine's account ids and label, and a suite that reads it is not hermetic.
    """
    name = os.environ.get("MOOMOO_CONFIG_LOCAL")
    if name is None:
        name = "config.local.yaml"
    if not name:
        return None
    if not os.path.isabs(name):
        name = os.path.join(os.path.dirname(os.path.abspath(resolved)), name)
    return name


def _apply_local(raw: dict, resolved: str) -> None:
    """Merge the operator overlay, if it exists. Gitignored by design."""
    local = _local_path(resolved)
    if local is None or not os.path.exists(local):
        return
    with open(local, "r", encoding="utf-8") as fh:
        overlay = yaml.safe_load(fh) or {}
    if not isinstance(overlay, dict):
        raise ConfigError(f"{local}: top level must be a mapping")
    _merge(raw, overlay)


# Account ids identify the operator's own accounts, so they are not committed. The
# committed config carries an empty placeholder and these fill it in. Precedence:
# environment > config.local.yaml > config.yaml.
ACCOUNT_ID_ENV = (
    ("MOOMOO_ACC_ID", "moomoo", "acc_id"),
    ("MOOMOO_REHEARSAL_ACC_ID", "account", "rehearsal_account_id"),
)


def _apply_env_overrides(raw: dict) -> None:
    for env_name, section, key in ACCOUNT_ID_ENV:
        value = os.environ.get(env_name, "").strip()
        if value:
            raw.setdefault(section, {})
            raw[section][key] = value


def load(path: str | None = None) -> Config:
    resolved = path or DEFAULT_PATH
    if not os.path.exists(resolved):
        raise ConfigError(f"config file not found: {resolved}")
    with open(resolved, "r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    if not isinstance(raw, dict):
        raise ConfigError(f"{resolved}: top level must be a mapping")
    _apply_local(raw, resolved)
    _apply_env_overrides(raw)
    cfg = Config(raw=raw, path=resolved)
    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    for section in REQUIRED_SECTIONS:
        if section not in cfg.raw:
            raise ConfigError(f"missing required section: {section}")

    rules = cfg.rules
    internal = cfg.internal

    # Handbook outer bounds.
    for key in (
        "min_share_price_usd",
        "min_market_cap_usd",
        "max_executed_orders_per_day",
        "max_open_positions",
        "min_distinct_tickers",
        "max_single_asset_pct_nav",
        "margin_long_initial",
        "margin_short_initial",
        "financing_long_apr",
        "financing_short_apr",
    ):
        if key not in rules:
            raise ConfigError(f"competition_rules.{key} missing")
    if not cfg.get("competition_rules_verbatim"):
        raise ConfigError("competition_rules_verbatim must carry the handbook text")

    # Internal limits must sit inside the handbook limits.
    if internal["max_single_asset_pct_nav"] > rules["max_single_asset_pct_nav"]:
        raise ConfigError("internal single-asset cap is looser than the handbook cap")
    if internal["max_positions"] > rules["max_open_positions"]:
        raise ConfigError("internal position ceiling exceeds the handbook ceiling")
    if internal["min_executed_orders_per_day_cap"] > rules["max_executed_orders_per_day"]:
        raise ConfigError("internal order cap exceeds the handbook cap")
    if internal["min_distinct_tickers_when_invested"] < rules["min_distinct_tickers"]:
        raise ConfigError("internal distinct-ticker floor is looser than the competition floor")
    if cfg.get("strategy.padding.min_tickers", 0) < internal["min_distinct_tickers_when_invested"]:
        raise ConfigError("padding target is below the distinct-ticker floor")
    if cfg.get("hedge_sleeve.max_weight_pct_nav", 0.0) > internal["max_single_asset_pct_nav"]:
        raise ConfigError("hedge sleeve weight exceeds the internal single-asset cap")
    if cfg.get("strategy.padding.min_tickers", 0) > internal["max_positions"]:
        raise ConfigError("cannot pad to more tickers than the position ceiling")
    if cfg.get("strategy.top_n") > internal["max_positions"]:
        raise ConfigError("strategy.top_n exceeds the internal position ceiling")

    # Universe integrity.
    syms = set(cfg.trading_symbols)
    needed = set(cfg.universe["ranking"]) | {cfg.universe["cash_proxy"], cfg.universe["hedge_instrument"]}
    missing = needed - syms
    if missing:
        raise ConfigError(f"trading_symbols missing universe members: {sorted(missing)}")
    if cfg.universe["hedge_instrument"] not in syms:
        raise ConfigError("hedge instrument must be tradable")
    defensive = set(cfg.universe["defensive_eligible"])
    if not defensive <= syms:
        raise ConfigError(f"defensive symbols not tradable: {sorted(defensive - syms)}")

    # Risk ladder must be ordered.
    ladder = cfg.get("risk.drawdown_ladder")
    if ladder["halve_gross_pct"] >= ladder["flatten_and_halt_pct"]:
        raise ConfigError("drawdown ladder: halve threshold must be above flatten threshold")
    daily = cfg.get("risk.daily_loss")
    if daily["block_new_entries_pct_nav"] >= daily["flatten_all_pct_nav"]:
        raise ConfigError("daily loss: block threshold must be above flatten threshold")

    # Execution consistency.
    if cfg.get("execution.min_notional_usd") != internal["min_order_notional_usd"]:
        raise ConfigError("execution and internal min-notional disagree")

    if cfg.get("account.environment") != "paper":
        raise ConfigError("account.environment must be paper")
    if not cfg.get("internal.cash_must_stay_non_negative"):
        raise ConfigError("cash_must_stay_non_negative is mandatory")


_cached: Config | None = None


def get(path: str | None = None) -> Config:
    """Process-wide cached config."""
    global _cached
    if path is not None:
        return load(path)
    if _cached is None:
        _cached = load()
    return _cached


def reset_cache() -> None:
    global _cached
    _cached = None
