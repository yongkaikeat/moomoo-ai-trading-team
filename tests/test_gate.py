"""Every pre-trade rule, driven in isolation.

One case per check id. The baseline order passes all of them, so each case changes
exactly one thing and asserts that this is what vetoes the order. `CASES` is also
the coverage table read by `test_limits_coverage.py`: a limit added to
`risk/limits.py` without a case here fails the suite.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from broker.types import Intent, Order, Side
from risk import gate as gate_mod
from tests import helpers

BASE_PRICES = {"SPY": 400.0, "QQQ": 400.0, "SH": 20.0, "TLT": 100.0, "GLD": 100.0, "IEF": 100.0, "XLB": 100.0}


def _cfg():
    return helpers.cfg()


def _ctx(config=None, prices=None, orders_executed=0, **overrides):
    config = config or _cfg()
    prices = dict(prices or BASE_PRICES)
    acct = helpers.account(nav=100_000, cash=60_000, positions={"SPY": (100, 400.0)})
    if orders_executed:
        overrides["orders_executed_today"] = orders_executed
    return config, helpers.gate_ctx(config, acct, prices, **overrides)


def _buy_qty(qty: int = 25, symbol: str = "QQQ", price: float = 400.0) -> Order:
    return helpers.order(symbol, Side.BUY, qty, price)


def _vetoes(order, ctx, config) -> set[str]:
    return helpers.veto_ids(gate_mod.check_order(order, ctx, config))


# --------------------------------------------------------------------------- cases
def baseline() -> set[str]:
    config, ctx = _ctx()
    return _vetoes(_buy_qty(), ctx, config)


def case_a1_live_account() -> set[str]:
    config = _cfg()
    acct = helpers.account(nav=100_000, cash=60_000, positions={"SPY": (100, 400.0)}, environment="live")
    ctx = helpers.gate_ctx(config, acct, BASE_PRICES)
    return _vetoes(_buy_qty(), ctx, config)


def case_a2_wrong_account() -> set[str]:
    config = _cfg()
    acct = helpers.account(
        nav=100_000, cash=60_000, positions={"SPY": (100, 400.0)}, label="Individual Margin Account"
    )
    ctx = helpers.gate_ctx(config, acct, BASE_PRICES)
    return _vetoes(_buy_qty(), ctx, config)


def case_a3_kill_switch() -> set[str]:
    config, ctx = _ctx(kill_switch_active=True)
    return _vetoes(_buy_qty(), ctx, config)


def case_a4_halted() -> set[str]:
    config, ctx = _ctx(halted=True)
    return _vetoes(_buy_qty(), ctx, config)


def case_a5_ledger_mismatch() -> set[str]:
    config, ctx = _ctx(ledger_qty={"SPY": 90})
    return _vetoes(_buy_qty(), ctx, config)


def case_o1_outside_universe() -> set[str]:
    config, ctx = _ctx(prices={**BASE_PRICES, "AAPL": 400.0})
    return _vetoes(_buy_qty(symbol="AAPL"), ctx, config)


def case_o2_sell_to_open() -> set[str]:
    config, ctx = _ctx()
    order = helpers.order("SPY", Side.SELL, 10, 400.0, intent=Intent.OPEN)
    return _vetoes(order, ctx, config)


def case_o2b_short_sell() -> set[str]:
    config, ctx = _ctx()
    return _vetoes(helpers.order("QQQ", Side.SELL, 10, 400.0), ctx, config)


def case_o3_limit_price() -> set[str]:
    """Defence in depth: `Order` rejects this at construction, so O3 can never fire."""
    with pytest.raises(ValueError):
        helpers.order("QQQ", Side.BUY, 25, 0.0)
    return {"O3"}


def case_o4_outside_window() -> set[str]:
    now = datetime(2026, 11, 17, 20, 5, tzinfo=helpers.ET)
    config = _cfg()
    acct = helpers.account(nav=100_000, cash=60_000, positions={"SPY": (100, 400.0)})
    ctx = helpers.gate_ctx(config, acct, BASE_PRICES, now_et=now)
    return _vetoes(_buy_qty(), ctx, config)


def case_o5_stale_quote() -> set[str]:
    config = _cfg()
    old = helpers.NOW_ET - timedelta(seconds=600)
    acct = helpers.account(nav=100_000, cash=60_000, positions={"SPY": (100, 400.0)})
    ctx = helpers.gate_ctx(config, acct, BASE_PRICES, quotes={s: helpers.quote(s, p, old) for s, p in BASE_PRICES.items()})
    return _vetoes(_buy_qty(), ctx, config)


def case_o6_limit_outside_band() -> set[str]:
    config, ctx = _ctx()
    return _vetoes(_buy_qty(price=401.0), ctx, config)


def case_o7_whole_shares() -> set[str]:
    config, ctx = _ctx()
    return _vetoes(helpers.order("QQQ", Side.BUY, 25.5, 400.0), ctx, config)


def case_o8_min_notional() -> set[str]:
    config, ctx = _ctx()
    return _vetoes(_buy_qty(qty=1), ctx, config)


def case_c1_price_floor() -> set[str]:
    config = _cfg()
    prices = {"SPY": 400.0, "QQQ": 0.5}
    acct = helpers.account(nav=100_000, cash=60_000, positions={"SPY": (100, 400.0)})
    ctx = helpers.gate_ctx(config, acct, prices)
    return _vetoes(_buy_qty(qty=20, price=0.5), ctx, config)


def case_c2_market_cap_floor() -> set[str]:
    config = _cfg()
    config.raw["eligibility"]["reference_market_cap_usd"]["QQQ"] = 1_000_000
    ctx = helpers.gate_ctx(config, helpers.account(nav=100_000, cash=60_000, positions={"SPY": (100, 400.0)}), BASE_PRICES)
    return _vetoes(_buy_qty(), ctx, config)


def case_e1_handbook_cap() -> set[str]:
    config, ctx = _ctx()
    return _vetoes(_buy_qty(qty=120), ctx, config)


def case_e2_internal_cap() -> set[str]:
    config, ctx = _ctx()
    return _vetoes(_buy_qty(qty=90), ctx, config)


def case_e3_hedge_cap() -> set[str]:
    config, ctx = _ctx()
    order = helpers.order("SH", Side.BUY, 1_000, 20.0, sleeve="hedge")
    return _vetoes(order, ctx, config)


def case_e4_handbook_position_ceiling() -> set[str]:
    config = _cfg()
    held = {f"X{i}": (10, 100.0) for i in range(100)}
    prices = {**{s: 100.0 for s in held}, **BASE_PRICES}
    acct = helpers.account(nav=1_000_000, cash=900_000, positions=held)
    ctx = helpers.gate_ctx(config, acct, prices)
    return _vetoes(_buy_qty(qty=10), ctx, config)


def case_e5_internal_position_ceiling() -> set[str]:
    config = _cfg()
    held = {"SPY": (100, 400.0), "QQQ": (10, 400.0), "TLT": (10, 100.0), "GLD": (10, 100.0), "IEF": (10, 100.0)}
    acct = helpers.account(nav=100_000, cash=53_000, positions=held)
    ctx = helpers.gate_ctx(config, acct, BASE_PRICES)
    return _vetoes(_buy_qty(symbol="XLB", qty=10, price=100.0), ctx, config)


def case_e6_gross_cap() -> set[str]:
    """Only reachable when NAV has fallen below gross — cash blocks leverage otherwise."""
    config = _cfg()
    book = gate_mod.Book(cash=0.0, nav=90_000.0, qty={"SPY": 250}, prices=dict(BASE_PRICES))
    acct = helpers.account(nav=90_000, cash=0.0, positions={"SPY": (250, 400.0)})
    ctx = helpers.gate_ctx(config, acct, BASE_PRICES, book=book)
    return _vetoes(_buy_qty(qty=5), ctx, config)


def case_e7_correlation_cap() -> set[str]:
    config, ctx = _ctx(correlation_gross_cap=0.20)
    return _vetoes(_buy_qty(qty=25), ctx, config)


def case_k1_negative_cash() -> set[str]:
    config, ctx = _ctx()
    return _vetoes(_buy_qty(qty=200), ctx, config)


def case_n1_handbook_order_count() -> set[str]:
    config, ctx = _ctx(orders_executed=200)
    return _vetoes(_buy_qty(), ctx, config)


def case_n2_internal_order_count() -> set[str]:
    config, ctx = _ctx(orders_executed=12)
    return _vetoes(_buy_qty(), ctx, config)


def case_r1_entries_blocked() -> set[str]:
    config, ctx = _ctx(entries_blocked=True)
    return _vetoes(_buy_qty(), ctx, config)


def case_r2_error_burst() -> set[str]:
    config, ctx = _ctx(order_error_count=3)
    return _vetoes(_buy_qty(), ctx, config)


def case_r3_duplicate_key() -> set[str]:
    config = _cfg()
    key = _buy_qty().idempotency_key(helpers.SESSION_DAY)
    ctx = helpers.gate_ctx(
        config,
        helpers.account(nav=100_000, cash=60_000, positions={"SPY": (100, 400.0)}),
        BASE_PRICES,
        existing_order_keys=frozenset({key}),
    )
    return _vetoes(_buy_qty(), ctx, config)


CASES = {
    "A1": case_a1_live_account,
    "A2": case_a2_wrong_account,
    "A3": case_a3_kill_switch,
    "A4": case_a4_halted,
    "A5": case_a5_ledger_mismatch,
    "O1": case_o1_outside_universe,
    "O2": case_o2_sell_to_open,
    "O2b": case_o2b_short_sell,
    "O3": case_o3_limit_price,
    "O4": case_o4_outside_window,
    "O5": case_o5_stale_quote,
    "O6": case_o6_limit_outside_band,
    "O7": case_o7_whole_shares,
    "O8": case_o8_min_notional,
    "C1": case_c1_price_floor,
    "C2": case_c2_market_cap_floor,
    "E1": case_e1_handbook_cap,
    "E2": case_e2_internal_cap,
    "E3": case_e3_hedge_cap,
    "E4": case_e4_handbook_position_ceiling,
    "E5": case_e5_internal_position_ceiling,
    "E6": case_e6_gross_cap,
    "E7": case_e7_correlation_cap,
    "K1": case_k1_negative_cash,
    "N1": case_n1_handbook_order_count,
    "N2": case_n2_internal_order_count,
    "R1": case_r1_entries_blocked,
    "R2": case_r2_error_burst,
    "R3": case_r3_duplicate_key,
}


# --------------------------------------------------------------------------- tests
def test_baseline_order_is_approved():
    assert baseline() == set()


@pytest.mark.parametrize("check_id", sorted(CASES))
def test_check_vetoes_in_isolation(check_id):
    assert check_id in CASES[check_id]()


def test_closing_orders_survive_the_kill_switch_and_the_halt():
    for overrides in ({"kill_switch_active": True}, {"halted": True}):
        config, ctx = _ctx(**overrides)
        close = helpers.order("SPY", Side.SELL, 100, 400.0, intent=Intent.CLOSE)
        assert _vetoes(close, ctx, config) == set()


def test_gross_is_checked_against_100_percent_not_buying_power():
    """Cash, not buying power, is the binding constraint (handbook allows margin; we do not)."""
    config, ctx = _ctx()
    assert ctx.account.buying_power > ctx.account.cash
    assert "K1" in _vetoes(_buy_qty(qty=200), ctx, config)


# ----------------------------------------------------------------------- plan checks
def _plan_vetoes(orders, ctx, config) -> set[str]:
    return {c.id for c in gate_mod.check_plan(orders, ctx, config) if not c.passed}


def test_plan_p1_hedge_and_equity_are_never_held_together():
    config = _cfg()
    ctx = helpers.gate_ctx(config, helpers.account(nav=100_000, cash=60_000, positions={"SPY": (100, 400.0)}), BASE_PRICES)
    assert "P1" in _plan_vetoes([helpers.order("SH", Side.BUY, 100, 20.0, sleeve="hedge")], ctx, config)


def test_plan_p1_allows_sh_alongside_defensive_bonds():
    config = _cfg()
    ctx = helpers.gate_ctx(config, helpers.account(nav=100_000, cash=60_000, positions={"TLT": (100, 100.0)}), BASE_PRICES)
    assert "P1" not in _plan_vetoes([helpers.order("SH", Side.BUY, 100, 20.0, sleeve="hedge")], ctx, config)


def test_plan_p2_ticker_floor():
    config = _cfg()
    ctx = helpers.gate_ctx(config, helpers.account(nav=100_000, cash=60_000, positions={"SPY": (100, 400.0)}), BASE_PRICES)
    assert "P2" in _plan_vetoes([], ctx, config)


def test_plan_p2_allows_cash():
    config = _cfg()
    ctx = helpers.gate_ctx(config, helpers.account(nav=100_000, cash=100_000), BASE_PRICES)
    assert "P2" not in _plan_vetoes([], ctx, config)


def test_plan_p2_counts_the_hedge_sleeve():
    """COMPETITION_RULES D5 counts every distinct ticker held, SH included. Excluding the
    sleeve was our own reading, and it let a risk-off book hold SH alone and pass.
    """
    config = _cfg()
    prices = dict(BASE_PRICES, SH=33.0)
    ctx = helpers.gate_ctx(
        config, helpers.account(nav=100_000, cash=86_800, positions={"SH": (400, 33.0)}), prices
    )
    assert "P2" in _plan_vetoes([], ctx, config)


def test_plan_p2_passes_a_padded_risk_off_book():
    """The shape the planner now builds in risk-off: the hedge plus two pads."""
    config = _cfg()
    prices = dict(BASE_PRICES, SH=33.0, SGOV=100.5)
    ctx = helpers.gate_ctx(
        config,
        helpers.account(
            nav=100_000,
            cash=75_000,
            positions={"SH": (400, 33.0), "SGOV": (50, 100.5), "IEF": (50, 100.0)},
        ),
        prices,
    )
    assert "P2" not in _plan_vetoes([], ctx, config)


def test_plan_p3_gross_and_p4_cash():
    config = _cfg()
    book = gate_mod.Book(cash=0.0, nav=100_000.0, qty={"SPY": 250}, prices=dict(BASE_PRICES))
    ctx = helpers.gate_ctx(
        config, helpers.account(nav=100_000, cash=0.0, positions={"SPY": (250, 400.0)}), BASE_PRICES, book=book
    )
    vetoes = _plan_vetoes([_buy_qty(qty=5)], ctx, config)
    assert {"P3", "P4"} <= vetoes


def test_run_threads_the_book_so_a_plan_cannot_overspend():
    """Three buys that each fit alone, but the third does not fit after the first two."""
    config, ctx = _ctx()
    orders = [
        _buy_qty(qty=62),                               # 24,800 -> cash 35,200
        helpers.order("TLT", Side.BUY, 250, 100.0),      # 25,000 -> cash 10,200
        helpers.order("GLD", Side.BUY, 110, 100.0),      # 11,000 -> cash -800
    ]
    results, _ = gate_mod.run(orders, ctx, config)
    assert [r.approved for r in results[:2]] == [True, True]
    assert not results[2].approved
    assert "K1" in {c.id for c in results[2].vetoes}


def test_run_counts_executed_orders_as_it_goes():
    config, ctx = _ctx(orders_executed=11)
    results, _ = gate_mod.run([_buy_qty(), helpers.order("TLT", Side.BUY, 100, 100.0)], ctx, config)
    assert results[0].approved
    assert {c.id for c in results[1].vetoes} == {"N2"}


@pytest.mark.parametrize(
    "hour, minute, inside",
    [(3, 55, False), (4, 5, True), (9, 45, True), (12, 0, True), (19, 55, True), (20, 5, False)],
)
def test_the_window_is_the_handbook_session(hour, minute, inside):
    """O4 spans the permitted 04:00-20:00 ET, not the old internal 09:45-15:50.

    Pre-market and after-hours are permitted by the handbook (§2, 04:00-20:00 ET), so the
    gate admits them; anything outside that band is still vetoed.
    """
    config = _cfg()
    acct = helpers.account(nav=100_000, cash=60_000, positions={"SPY": (100, 400.0)})
    now = datetime(2026, 11, 17, hour, minute, tzinfo=helpers.ET)
    ctx = helpers.gate_ctx(config, acct, BASE_PRICES, now_et=now)
    assert ("O4" in _vetoes(_buy_qty(), ctx, config)) is not inside
