"""Risk monitor: kill triggers, the drawdown ladder, daily loss and stops.

Every trigger id in `risk/limits.py` with scope `monitor` has a case here, and
`test_limits_coverage.py` fails the suite if one is added without a case.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pytest

from broker.types import Bar
from risk import monitor as monitor_mod
from strategy.market import MarketView
from strategy.state import Holding, StrategyState
from tests import helpers

START_NAV = 100_000.0


def _state(nav: float = START_NAV, holdings=None, **overrides) -> StrategyState:
    state = StrategyState.bootstrap(helpers.SESSION_DAY, START_NAV)
    state.roll_day(helpers.SESSION_DAY, START_NAV)
    for symbol, (qty, price) in (holdings or {}).items():
        state.holdings[symbol] = Holding(symbol, qty, price, helpers.SESSION_DAY, price)
    for key, value in overrides.items():
        setattr(state, key, value)
    return state


def _evaluate(state, market=None, nav=None, account=None, **kwargs):
    cfg = helpers.cfg()
    market = market or helpers.market_view(cfg)
    nav = nav if nav is not None else START_NAV
    account = account or helpers.account(nav=nav, cash=nav)
    return cfg, monitor_mod.evaluate(state, market, account, cfg, **kwargs)


def _fired(**kwargs) -> set[str]:
    state = kwargs.pop("state", None) or _state()
    _, result = _evaluate(state, **kwargs)
    return set(result.fired())


# --------------------------------------------------------------------------- cases
def baseline() -> set[str]:
    return _fired()


def case_m1_m2_daily_loss() -> set[str]:
    return _fired(nav=97_000.0)


def case_m3_halve_gross() -> set[str]:
    return _fired(nav=96_500.0)


def case_m4_flatten_and_halt() -> set[str]:
    return _fired(nav=94_000.0)


def case_m5_consecutive_stop_outs() -> set[str]:
    return _fired(state=_state(consecutive_stop_outs=3))


def case_m6_correlation() -> set[str]:
    cfg = helpers.cfg()
    bars = helpers.bars_ending(helpers.SESSION_DAY, seed=9)
    market = helpers.market_view(cfg)
    market.bars["SPY"] = bars
    market.bars["QQQ"] = [Bar(b.day, b.open, b.high, b.low, b.close, b.volume) for b in bars]
    state = _state(holdings={"SPY": (100, bars[-1].close), "QQQ": (100, bars[-1].close)})
    return _fired(state=state, market=market)


def case_m7_underperformance() -> set[str]:
    cfg = helpers.cfg()
    market = helpers.market_view(cfg, prices={"SPY": 410.0, **{s: 100.0 for s in cfg.trading_symbols if s != "SPY"}})
    state = _state(benchmark_start_price=400.0)
    return _fired(state=state, market=market, nav=96_000.0)


def test_m7_does_not_halt_when_the_benchmark_is_also_down():
    """M7's spec is a conjunction: the portfolio at or below -3% *and* the benchmark up.
    A market-wide fall is not underperformance, so the halt must stay silent.
    """
    cfg = helpers.cfg()
    market = helpers.market_view(
        cfg, prices={"SPY": 390.0, **{s: 100.0 for s in cfg.trading_symbols if s != "SPY"}}
    )
    state = _state(benchmark_start_price=400.0)  # SPY -2.5%
    assert "M7" not in _fired(state=state, market=market, nav=96_000.0)


def test_m7_fires_at_exactly_minus_three_percent():
    """The window limit is inclusive ("at or below"), and the benchmark merely has to be
    positive, not ahead of us.
    """
    cfg = helpers.cfg()
    market = helpers.market_view(
        cfg, prices={"SPY": 400.0, **{s: 100.0 for s in cfg.trading_symbols if s != "SPY"}}
    )
    state = _state(benchmark_start_price=400.0)  # SPY flat
    assert "M7" not in _fired(state=state, market=market, nav=97_000.0), "benchmark is not up"

    market = helpers.market_view(
        cfg, prices={"SPY": 402.0, **{s: 100.0 for s in cfg.trading_symbols if s != "SPY"}}
    )
    assert "M7" in _fired(state=state, market=market, nav=97_000.0), "exactly -3% is at the limit"


def case_m8_sleeve_loss() -> set[str]:
    return _fired(state=_state(hedge_cum_pnl=-1_100.0))


def case_k_order_errors() -> set[str]:
    return _fired(order_errors=3)


def case_k_kill_file() -> set[str]:
    return _fired(kill_file_present=True)


def case_k_config_flag() -> set[str]:
    return _fired(config_flag=True)


def case_k_not_paper() -> set[str]:
    account = helpers.account(nav=START_NAV, cash=START_NAV, environment="live")
    return _fired(account=account)


def case_k_not_competition() -> set[str]:
    account = helpers.account(nav=START_NAV, cash=START_NAV, label="Personal Paper Account")
    return _fired(account=account)


def case_k_negative_cash() -> set[str]:
    account = helpers.account(nav=START_NAV, cash=-1.0)
    return _fired(account=account)


def case_k_ledger_mismatch() -> set[str]:
    state = _state(holdings={"SPY": (100, 400.0)})
    return _fired(state=state, ledger_qty={"SPY": 99})


def case_k_stale_quote() -> set[str]:
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    old = helpers.NOW_ET - timedelta(seconds=900)
    market.quotes = {s: helpers.quote(s, q.last, old) for s, q in market.quotes.items()}
    return _fired(state=_state(holdings={"SPY": (100, 400.0)}), market=market)


def case_k_missing_bar() -> set[str]:
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    market.bars["SPY"] = market.bars["SPY"][:-1]
    return _fired(state=_state(holdings={"SPY": (100, 400.0)}), market=market)


CASES = {
    "M1": case_m1_m2_daily_loss,
    "M2": case_m1_m2_daily_loss,
    "M3": case_m3_halve_gross,
    "M4": case_m4_flatten_and_halt,
    "M5": case_m5_consecutive_stop_outs,
    "M6": case_m6_correlation,
    "M7": case_m7_underperformance,
    "M8": case_m8_sleeve_loss,
    "K_kill_file": case_k_kill_file,
    "K_config_flag": case_k_config_flag,
    "K_not_paper": case_k_not_paper,
    "K_not_competition": case_k_not_competition,
    "K_negative_cash": case_k_negative_cash,
    "K_ledger_mismatch": case_k_ledger_mismatch,
    "K_stale_quote": case_k_stale_quote,
    "K_missing_bar": case_k_missing_bar,
    "K_order_errors": case_k_order_errors,
}


# --------------------------------------------------------------------------- tests
def test_baseline_is_clean():
    assert baseline() == set()


@pytest.mark.parametrize("trigger_id", sorted(CASES))
def test_trigger_fires(trigger_id):
    assert trigger_id in CASES[trigger_id]()


def test_daily_loss_blocks_entries_before_it_flattens():
    cfg, result = _evaluate(_state(), nav=98_700.0)  # -1.3%: neither
    assert not result.entries_blocked
    assert not result.flatten
    _, result = _evaluate(_state(), nav=98_300.0)  # -1.7%: block only
    assert result.entries_blocked and not result.flatten
    _, result = _evaluate(_state(), nav=97_900.0)  # -2.1%: flatten
    assert result.flatten


def test_drawdown_ladder_halves_before_it_halts():
    _, result = _evaluate(_state(), nav=96_600.0)
    assert result.halve_gross and not result.kill
    _, result = _evaluate(_state(), nav=94_500.0)
    assert result.kill and result.halt and result.flatten


def test_kill_sets_the_full_shutdown_actions():
    _, result = _evaluate(_state(), kill_file_present=True)
    assert result.kill
    assert result.cancel_open_orders
    assert result.pause_schedules
    assert result.incident_required
    assert result.flatten
    assert result.entries_blocked


def test_correlation_breach_caps_gross_instead_of_flattening():
    cfg = helpers.cfg()
    bars = helpers.bars_ending(helpers.SESSION_DAY, seed=9)
    market = helpers.market_view(cfg)
    market.bars["SPY"] = bars
    market.bars["QQQ"] = [Bar(b.day, b.open, b.high, b.low, b.close, b.volume) for b in bars]
    state = _state(holdings={"SPY": (100, bars[-1].close), "QQQ": (100, bars[-1].close)})
    _, result = _evaluate(state, market=market)
    assert result.gross_cap == pytest.approx(cfg.get("risk.correlation_guard.gross_cap_when_breached"))
    assert not result.kill


def test_trailing_stop_produces_an_exit():
    cfg = helpers.cfg()
    bars = helpers.bars_ending(helpers.SESSION_DAY, seed=9)
    price = bars[-1].close
    state = _state(holdings={"SPY": (100, price)})
    market = helpers.market_view(cfg, prices={"SPY": price * 0.5, **{s: price for s in cfg.trading_symbols if s != "SPY"}})
    _, result = _evaluate(state, market=market)
    assert [e.symbol for e in result.stop_exits] == ["SPY"]
    assert result.stop_exits[0].stop_price > 0
    assert result.breached


def _daily_bar_market(stamp: str, last_day: str | None) -> MarketView:
    now = datetime.fromisoformat(stamp)
    now = now.replace(tzinfo=helpers.ET) if now.tzinfo is None else now
    bars = [] if last_day is None else [Bar(date.fromisoformat(last_day), 100, 101, 99, 100, 1000)]
    return MarketView(
        now_et=now,
        session_date=now.astimezone(helpers.ET).date(),
        bars={s: list(bars) for s in ("SH", "SGOV")},
        quotes={s: helpers.quote(s, 100, now) for s in ("SH", "SGOV")},
    )


@pytest.mark.parametrize("stamp,expected", [
    ("2026-11-17T05:00:00", "2026-11-16"),  # SH/SGOV incident
    ("2026-11-17T09:29:59", "2026-11-16"),
    ("2026-11-17T09:30:00", "2026-11-16"),  # a completed candle is not due at open
    ("2026-11-17T15:59:59", "2026-11-16"),
    ("2026-11-17T16:00:00", "2026-11-17"),
    ("2026-11-17T19:00:00", "2026-11-17"),
    ("2026-11-14T12:00:00", "2026-11-13"),  # Saturday
    ("2026-11-15T12:00:00", "2026-11-13"),  # Sunday
    ("2026-11-16T05:00:00", "2026-11-13"),  # Monday premarket
    ("2026-11-26T17:00:00", "2026-11-25"),  # Thanksgiving
    ("2026-11-27T05:00:00", "2026-11-25"),
    ("2026-11-27T12:59:59", "2026-11-25"),  # half day
    ("2026-11-27T13:00:00", "2026-11-27"),
    ("2026-01-01T17:00:00", "2025-12-31"),  # year boundary
    ("2026-01-02T05:00:00", "2025-12-31"),
    ("2026-01-20T05:00:00", "2026-01-16"),  # MLK holiday + weekend
    ("2026-02-17T05:00:00", "2026-02-13"),  # Presidents Day
    ("2026-04-06T05:00:00", "2026-04-02"),  # Good Friday + weekend
    ("2026-05-26T05:00:00", "2026-05-22"),  # Memorial Day
    ("2026-06-22T05:00:00", "2026-06-18"),  # Juneteenth
    ("2026-07-06T05:00:00", "2026-07-02"),  # observed July 4
    ("2026-09-08T05:00:00", "2026-09-04"),  # Labor Day
    ("2026-12-28T05:00:00", "2026-12-24"),  # Christmas
    ("2025-01-10T05:00:00", "2025-01-08"),  # exceptional Carter closure
    ("2026-03-09T09:00:00+00:00", "2026-03-06"),  # DST premarket
    ("2026-03-09T20:00:00+00:00", "2026-03-09"),  # DST close
    ("2026-11-02T20:59:59+00:00", "2026-10-30"),  # standard-time close
    ("2026-11-02T21:00:00+00:00", "2026-11-02"),
    ("2026-11-18T01:00:00+08:00", "2026-11-16"),  # noon ET, local date differs
    ("2026-11-18T06:00:00+08:00", "2026-11-17"),  # after the ET close
])
def test_daily_bar_expected_session_calendar(stamp, expected):
    market = _daily_bar_market(stamp, expected)
    assert market.missing_bars(["SH", "SGOV"]) == []
    assert market.bar_freshness(["SH", "SGOV"]) == {
        s: {"actual": expected, "expected": expected, "status": "fresh"}
        for s in ("SGOV", "SH")
    }


@pytest.mark.parametrize("stamp,actual,status", [
    ("2026-11-17T05:00:00", "2026-11-13", "stale"),
    ("2026-11-17T05:00:00", None, "absent"),
    ("2026-11-17T05:00:00", "2026-11-18", "future"),
    ("2026-11-17T16:00:00", "2026-11-16", "stale"),
    ("2026-11-27T13:00:00", "2026-11-25", "stale"),
    ("2026-11-16T05:00:00", "2026-11-12", "stale"),
    ("2026-11-16T05:00:00", "2026-11-15", "non_session"),
    ("2026-11-27T05:00:00", "2026-11-24", "stale"),
    ("2026-11-27T05:00:00", "2026-11-26", "non_session"),
])
def test_daily_bar_rejects_absent_stale_and_invalid_dates(stamp, actual, status):
    market = _daily_bar_market(stamp, actual)
    assert market.missing_bars(["SH", "SGOV"]) == ["SGOV", "SH"]
    assert market.bar_freshness(["SH"])["SH"]["status"] == status
    del market.bars["SGOV"]
    assert market.bar_freshness(["SGOV"])["SGOV"]["status"] == "absent"


@pytest.mark.parametrize("hour", [5, 10, 15, 16, 19])
def test_daily_bar_accepts_current_session_if_already_available(hour):
    market = _daily_bar_market(f"2026-11-17T{hour:02}:00:00", "2026-11-17")
    assert market.missing_bars(["SH", "SGOV"]) == []


@pytest.mark.parametrize("actual,status", [
    ("2026-11-16", "fresh"), ("2026-11-13", "stale"), (None, "absent"),
])
def test_sh_sgov_premarket_monitor_records_actual_and_expected_dates(actual, status):
    market = _daily_bar_market("2026-11-17T05:00:00", actual)
    positions = {"SH": (444, 100), "SGOV": (49, 100)}
    _, result = _evaluate(
        _state(holdings=positions), market=market,
        account=helpers.account(positions=positions),
    )
    trigger = next(t for t in result.triggers if t.id == "K_missing_bar")
    failed = status != "fresh"
    assert trigger.fired == failed
    assert result.kill == failed
    assert result.flatten == failed
    assert result.halt == failed
    details = json.loads(trigger.as_dict()["detail"])
    assert details == {
        "bars": {s: {"actual": actual, "expected": "2026-11-16", "status": status}
                 for s in positions},
        "missing": ["SGOV", "SH"] if failed else [],
    }


def test_daily_bar_calendar_failure_is_not_silently_accepted(monkeypatch):
    from strategy import market as market_mod

    def unavailable(_year):
        raise ValueError("calendar unavailable")

    monkeypatch.setattr(market_mod, "_us_equity_calendar", unavailable)
    market = _daily_bar_market("2026-11-17T05:00:00", "2026-11-16")
    with pytest.raises(ValueError, match="calendar unavailable"):
        market.missing_bars(["SH"])


def test_daily_bar_naive_clock_is_et_and_empty_symbols_need_no_calendar():
    market = _daily_bar_market("2026-11-17T05:00:00", "2026-11-16")
    market.now_et = market.now_et.replace(tzinfo=None)
    assert market.missing_bars(["SH"]) == []
    assert market.bar_freshness([]) == {}


def test_stop_uses_completed_bars_only():
    cfg = helpers.cfg()
    bars = helpers.bars_ending(helpers.SESSION_DAY, sessions=30, seed=9)
    holding = Holding("SPY", 100, bars[-1].close, helpers.SESSION_DAY, bars[-1].close)
    status = monitor_mod.compute_stop(holding, bars[:-1], cfg)
    assert status.stop_price is not None
    status = monitor_mod.compute_stop(holding, bars[:5], cfg)
    assert status.stop_price is None
    assert "ATR unavailable" in status.reason
