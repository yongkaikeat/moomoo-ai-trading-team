"""Universe eligibility, per handbook §3 and the internal ETF extension.

Handbook wording applies the USD 1 floor to *stocks* and the USD 500 m floor to
*companies*; ETFs fall outside both. We apply them to every universe member anyway
(stricter, never looser) and record that as an internal extension in
docs/COMPETITION_RULES.md §14 divergence D2.
"""

from __future__ import annotations

from dataclasses import dataclass

from settings import Config


@dataclass(frozen=True)
class EligibilityResult:
    symbol: str
    eligible: bool
    code: str
    detail: str

    def __bool__(self) -> bool:  # convenience for `if result:`
        return self.eligible


def check(symbol: str, price: float | None, cfg: Config) -> EligibilityResult:
    rules = cfg.rules
    internal = cfg.internal

    if symbol not in set(cfg.trading_symbols):
        return EligibilityResult(symbol, False, "not_tradable", "symbol outside the configured universe")

    if internal.get("allowed_instruments") != "etf_only":
        return EligibilityResult(symbol, False, "instrument_policy", "only etf_only is implemented")

    if price is None or price <= 0:
        return EligibilityResult(symbol, False, "no_price", "no usable last price")

    min_price = float(rules["min_share_price_usd"])
    if price < min_price:
        return EligibilityResult(
            symbol, False, "price_floor", f"price {price:.2f} < {min_price:.2f} USD"
        )

    caps = cfg.get("eligibility.reference_market_cap_usd")
    cap = caps.get(symbol)
    if cap is None:
        # Strict: an unverified market cap is a failure, not a pass.
        return EligibilityResult(symbol, False, "market_cap_unknown", "no verified market cap / AUM")
    min_cap = float(rules["min_market_cap_usd"])
    if cap < min_cap:
        return EligibilityResult(
            symbol, False, "market_cap_floor", f"AUM {cap:,.0f} < {min_cap:,.0f} USD"
        )

    return EligibilityResult(symbol, True, "ok", "eligible")


def eligible_symbols(cfg: Config, prices: dict[str, float]) -> tuple[list[str], dict[str, EligibilityResult]]:
    results = {s: check(s, prices.get(s), cfg) for s in cfg.trading_symbols}
    return [s for s, r in results.items() if r.eligible], results
