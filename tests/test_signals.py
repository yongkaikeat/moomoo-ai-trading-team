from datetime import date

from strategy import signals
from tests.helpers import flat_bars, trending_bars


def _mixed_universe(cfg, spy_drift=0.002, strong=None, weak_flat=True):
    strong = strong or {"QQQ": 0.004, "XLK": 0.003}
    bars = {}
    for symbol in cfg.trading_symbols:
        if symbol == "SPY":
            bars[symbol] = trending_bars(date(2025, 1, 6), 220, start_price=400, daily_drift=spy_drift, noise=0.0004, seed=11)
        elif symbol in strong:
            bars[symbol] = trending_bars(date(2025, 1, 6), 220, start_price=300, daily_drift=strong[symbol], noise=0.0002, seed=21)
        elif weak_flat:
            bars[symbol] = flat_bars(date(2025, 1, 6), 220, price=100)
        else:
            bars[symbol] = trending_bars(date(2025, 1, 6), 220, start_price=100, daily_drift=0.0005, noise=0.0002, seed=31)
    return bars


def test_regime_is_risk_on_when_spy_is_above_its_100_day_sma():
    cfg = _cfg()
    bars = _mixed_universe(cfg, spy_drift=0.002)
    selection = signals.select(bars, cfg)
    assert selection.regime.risk_on is True
    assert selection.defensive_mode is False


def test_regime_is_risk_off_when_spy_is_below_its_100_day_sma():
    cfg = _cfg()
    bars = _mixed_universe(cfg, spy_drift=-0.003)
    selection = signals.select(bars, cfg)
    assert selection.regime.risk_on is False
    assert selection.defensive_mode is True
    assert set(selection.selected) <= set(cfg.universe["defensive_eligible"])


def test_ranking_never_includes_the_hedge_instrument():
    cfg = _cfg()
    bars = _mixed_universe(cfg)
    bars["SH"] = trending_bars(date(2025, 1, 6), 220, start_price=30, daily_drift=0.02, noise=0.0005, seed=5)
    selection = signals.select(bars, cfg)
    assert "SH" not in selection.selected
    assert "SH" not in {c.symbol for c in selection.candidates}


def test_top_n_is_respected_and_only_uptrending_names_are_selected():
    cfg = _cfg()
    bars = _mixed_universe(cfg, strong={"QQQ": 0.004, "XLK": 0.003, "XLE": 0.0028, "XLV": 0.0026, "XLI": 0.0024})
    selection = signals.select(bars, cfg)
    assert len(selection.selected) <= cfg.get("strategy.top_n")
    for symbol in selection.selected:
        candidate = next(c for c in selection.candidates if c.symbol == symbol)
        assert candidate.trend_ok is True
    assert "QQQ" in selection.selected


def test_padding_reaches_the_three_ticker_floor():
    cfg = _cfg()
    # A risk-on regime means SPY itself always trends, so SPY + one sector is the
    # smallest honest basket; the third ticker has to come from the padding list.
    bars = _mixed_universe(cfg, strong={"QQQ": 0.004})
    selection = signals.select(bars, cfg)
    assert set(selection.selected) == {"SPY", "QQQ"}
    assert selection.padded == ("SGOV",)
    assert len(selection.tickers) == 3


def test_standing_down_to_cash_when_the_ticker_floor_cannot_be_met():
    cfg = _cfg()
    cfg.raw["eligibility"]["reference_market_cap_usd"]["SGOV"] = 1
    cfg.raw["eligibility"]["reference_market_cap_usd"]["IEF"] = 1
    bars = _mixed_universe(cfg, strong={"QQQ": 0.004})
    selection = signals.select(bars, cfg)
    assert selection.selected == ()
    assert selection.padded == ()
    assert any("standing down to cash" in note for note in selection.notes)


def test_eligible_symbols_must_pass_price_and_market_cap_floors():
    cfg = _cfg()
    bars = _mixed_universe(cfg)
    bars["SPY"] = [b.__class__(b.day, 0.5, 0.55, 0.45, 0.5, b.volume) for b in bars["SPY"]]
    selection = signals.select(bars, cfg)
    spy = next(c for c in selection.candidates if c.symbol == "SPY")
    assert spy.eligible is False
    assert "price_floor" in spy.reject_reason


def _cfg():
    from tests.helpers import cfg as load_cfg

    return load_cfg()
