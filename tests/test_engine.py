"""Order planning: the planner must produce a plan the gate will actually approve."""

from __future__ import annotations

from types import SimpleNamespace

from broker.types import Intent, Quote, Side
from risk import gate as gate_mod
from strategy import engine
from strategy.hedge import HedgeDecision
from strategy.signals import Regime, Selection
from strategy.state import Holding, StrategyState
from tests import helpers


def _monitor(**overrides) -> SimpleNamespace:
    defaults = dict(
        flatten=False,
        halt=False,
        gross_cap=None,
        disable_hedge=False,
        disable_hedge_reason="",
        stop_exits=[],
        entries_blocked=False,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _state(**overrides) -> StrategyState:
    state = StrategyState.bootstrap(helpers.SESSION_DAY, 100_000.0)
    state.roll_day(helpers.SESSION_DAY, 100_000.0)
    for key, value in overrides.items():
        setattr(state, key, value)
    return state


def _account(nav=100_000.0, cash=None, positions=None):
    return helpers.account(nav=nav, cash=cash, positions=positions)


def _gate_all(plan, cfg, account, market):
    ctx = helpers.gate_ctx(cfg, account, market.prices(), quotes=market.quotes)
    results, book = gate_mod.run(plan.orders, ctx, cfg)
    return results, book, gate_mod.check_plan(plan.orders, ctx, cfg)


def test_full_gross_plan_is_approved_and_leaves_cash_non_negative():
    """The planner budgets against the limit price, so a 100%-gross plan still gates."""
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    account = _account(nav=100_000.0, cash=100_000.0)
    plan = engine.plan_session(_state(), market, account, cfg)

    assert plan.mode == "rebalance"
    assert plan.rebalanced
    assert len({o.symbol for o in plan.orders}) >= cfg.get("strategy.padding.min_tickers")

    results, book, plan_checks = _gate_all(plan, cfg, account, market)
    assert all(r.approved for r in results), [r.as_dict() for r in results if not r.approved]
    assert book.cash >= 0
    assert all(c.passed for c in plan_checks), [c.as_dict() for c in plan_checks if not c.passed]


def test_every_limit_sits_inside_the_price_band():
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    plan = engine.plan_session(_state(), market, _account(cash=100_000.0), cfg)
    band = float(cfg.get("internal.price_band_bps_from_mid")) / 10_000.0
    for order in plan.orders:
        mid = market.quotes[order.symbol].mid
        deviation = (order.limit_price - mid) / mid
        if order.side is Side.BUY:
            assert -band <= deviation <= band + 1e-9
        else:
            assert -band - 1e-9 <= deviation <= band


def _spread_quotes(market, last_at_ask: bool) -> None:
    """Give every quoted symbol a one-cent spread with the last print on one side."""
    for symbol, q in list(market.quotes.items()):
        low, high = (q.last - 0.01, q.last) if last_at_ask else (q.last, q.last + 0.01)
        market.quotes[symbol] = Quote(symbol=symbol, bid=low, ask=high, last=q.last, ts=q.ts)


def test_buys_clear_the_band_when_the_last_print_is_at_the_ask():
    """Live 1-cent spreads put the last trade at the ask, half a spread above the mid.

    O6 measures the limit against the mid, so pricing it off the last trade spends the
    band twice and every buy is vetoed by a fraction of a cent.
    """
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    _spread_quotes(market, last_at_ask=True)
    account = _account(cash=100_000.0)
    plan = engine.plan_session(_state(), market, account, cfg)

    assert plan.orders
    results, _, plan_checks = _gate_all(plan, cfg, account, market)
    assert all(c.passed for c in plan_checks), [c.as_dict() for c in plan_checks if not c.passed]
    assert all(r.approved for r in results), [r.as_dict() for r in results if not r.approved]


def test_sells_clear_the_band_when_the_last_print_is_at_the_bid():
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    _spread_quotes(market, last_at_ask=False)
    account = _account(
        nav=140_000.0, cash=60_000.0, positions={"SPY": (100, 400.0), "TLT": (200, 100.0)}
    )
    state = _state(
        holdings={
            "SPY": Holding("SPY", 100, 400.0, helpers.SESSION_DAY, 400.0),
            "TLT": Holding("TLT", 200, 100.0, helpers.SESSION_DAY, 100.0),
        }
    )
    plan = engine.plan_session(state, market, account, cfg, _monitor(flatten=True))

    assert plan.orders
    results, _, _ = _gate_all(plan, cfg, account, market)
    assert all(r.approved for r in results), [r.as_dict() for r in results if not r.approved]


def test_no_short_or_levered_orders_are_ever_planned():
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    plan = engine.plan_session(_state(), market, _account(cash=100_000.0), cfg)
    for order in plan.orders:
        assert order.intent in (Intent.OPEN, Intent.CLOSE, Intent.HEDGE)
        assert order.limit_price > 0


def test_flatten_mode_sells_everything_and_buys_nothing():
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    account = _account(nav=140_000.0, cash=60_000.0, positions={"SPY": (100, 400.0), "TLT": (200, 100.0)})
    account.positions["SPY"] = account.positions["SPY"].with_price(market.price("SPY"))
    account.positions["TLT"] = account.positions["TLT"].with_price(market.price("TLT"))
    state = _state(holdings={
        "SPY": Holding("SPY", 100, 400.0, helpers.SESSION_DAY, 400.0),
        "TLT": Holding("TLT", 200, 100.0, helpers.SESSION_DAY, 100.0),
    })
    plan = engine.plan_session(state, market, account, cfg, _monitor(flatten=True))
    assert plan.mode == "flatten"
    assert {o.symbol for o in plan.orders} == {"SPY", "TLT"}
    assert all(o.side is Side.SELL and o.intent is Intent.CLOSE for o in plan.orders)


def test_halt_mode_plans_nothing():
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    plan = engine.plan_session(_state(), market, _account(cash=100_000.0), cfg, _monitor(halt=True))
    assert plan.mode == "halted"
    assert plan.orders == []


def test_entries_blocked_keeps_exits_but_plans_no_buys():
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    price = market.price("SPY")
    account = _account(nav=140_000.0, cash=100_000.0, positions={"SPY": (100, price)})
    state = _state(
        holdings={"SPY": Holding("SPY", 100, price, helpers.SESSION_DAY, price)},
        last_rebalance=helpers.SESSION_DAY,
    )
    plan = engine.plan_session(state, market, account, cfg, _monitor(entries_blocked=True))
    assert all(o.side is Side.SELL for o in plan.orders)


def test_stop_exits_are_sells_planned_before_anything_else():
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    price = market.price("SPY")
    account = _account(nav=140_000.0, cash=100_000.0, positions={"SPY": (100, price)})
    state = _state(holdings={"SPY": Holding("SPY", 100, price, helpers.SESSION_DAY, price)})
    exit_ = SimpleNamespace(symbol="SPY", stop_price=price * 0.9, reference_price=price, reason="trailing stop touched")
    plan = engine.plan_session(state, market, account, cfg, _monitor(stop_exits=[exit_]))
    assert plan.orders[0].symbol == "SPY"
    assert plan.orders[0].side is Side.SELL
    assert "trailing stop" in plan.orders[0].reason


def test_a_hedge_only_risk_off_book_is_padded_to_the_ticker_floor(monkeypatch):
    """COMPETITION_RULES D5: three distinct tickers whenever invested, and SH counts.

    Risk-off with no momentum candidate used to hold the hedge sleeve alone. The planner
    now pads with SGOV then IEF inside the risk-off ceiling, so the book can both satisfy
    the organisers and pass P2.
    """
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    account = _account(nav=100_000.0, cash=100_000.0)

    risk_off = Regime(
        as_of=helpers.SESSION_DAY,
        instrument="SPY",
        close=390.0,
        sma=400.0,
        risk_on=False,
        detail="test: risk-off",
    )
    monkeypatch.setattr(
        engine.signals,
        "select",
        lambda *a, **k: Selection(
            as_of=helpers.SESSION_DAY,
            regime=risk_off,
            candidates=(),
            selected=(),
            padded=(),
            defensive_mode=True,
            notes=("test: no momentum candidates",),
        ),
    )
    monkeypatch.setattr(
        engine.hedge_mod,
        "decide",
        lambda *a, **k: HedgeDecision(
            active=True,
            weight=0.15,
            symbol="SH",
            disabled=False,
            disabled_reason="",
            atr_pct=0.02,
            stop_budget_weight=0.15,
        ),
    )

    plan = engine.plan_session(_state(), market, account, cfg)

    assert set(plan.desired) == {"SH", "SGOV", "IEF"}, plan.desired
    assert len(plan.desired) >= cfg.get("strategy.padding.min_tickers")
    # Pads sit inside the risk-off ceiling, not on top of it.
    assert sum(plan.desired.values()) <= engine.hedge_mod.gross_cap_risk_off(cfg) + 1e-9
    assert any("ticker floor" in note for note in plan.notes), plan.notes


def test_an_all_cash_book_stays_all_cash(monkeypatch):
    """The floor applies to an *invested* book. Padding a flat book would invent exposure
    the strategy did not ask for, so an empty plan must stay flat.
    """
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    account = _account(nav=100_000.0, cash=100_000.0)
    risk_off = Regime(
        as_of=helpers.SESSION_DAY,
        instrument="SPY",
        close=390.0,
        sma=400.0,
        risk_on=False,
        detail="test: risk-off",
    )
    monkeypatch.setattr(
        engine.signals,
        "select",
        lambda *a, **k: Selection(
            as_of=helpers.SESSION_DAY,
            regime=risk_off,
            candidates=(),
            selected=(),
            padded=(),
            defensive_mode=True,
            notes=("test: no momentum candidates",),
        ),
    )
    monkeypatch.setattr(
        engine.hedge_mod,
        "decide",
        lambda *a, **k: HedgeDecision(
            active=False,
            weight=0.0,
            symbol="SH",
            disabled=False,
            disabled_reason="",
            atr_pct=0.02,
            stop_budget_weight=0.15,
        ),
    )

    plan = engine.plan_session(_state(), market, account, cfg)

    assert plan.desired == {}
    assert plan.orders == []


def test_hedge_is_sold_before_any_equity_is_bought_on_a_regime_flip():
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    sh_price = market.price("SH")
    account = _account(nav=100_000.0, cash=85_000.0, positions={"SH": (1_000, sh_price)})
    account.positions["SH"] = account.positions["SH"].with_price(sh_price)
    state = _state(
        holdings={"SH": Holding("SH", 1_000, sh_price, helpers.SESSION_DAY, sh_price, sleeve="hedge")},
        last_rebalance=None,
    )
    plan = engine.plan_session(state, market, account, cfg)
    assert plan.orders[0].symbol == "SH"
    assert plan.orders[0].side is Side.SELL
    assert "hedge exit" in plan.orders[0].reason
    buys = [o for o in plan.orders if o.side is Side.BUY]
    assert "SH" not in {o.symbol for o in buys}
    assert buys


def test_hedge_sized_at_its_cap_still_passes_the_hedge_limit():
    """Sizing the sleeve at the mid put the order 0.015% over the 15% cap once the
    limit price was applied, so the gate vetoed the only hedge order of the session.
    """
    cfg = helpers.cfg()
    market = helpers.market_view(cfg)
    down = {
        s: helpers.bars_ending(helpers.SESSION_DAY, sessions=160, daily_drift=-0.0015, seed=i + 5)
        for i, s in enumerate(cfg.trading_symbols)
    }
    market.bars = down
    market.quotes = {s: helpers.quote(s, down[s][-1].close) for s in down}
    account = _account(nav=100_000.0, cash=100_000.0)
    plan = engine.plan_session(_state(), market, account, cfg)

    hedge_orders = [o for o in plan.orders if o.sleeve == "hedge"]
    assert hedge_orders, plan.notes
    cap = float(cfg.get("hedge_sleeve.max_weight_pct_nav"))
    for order in hedge_orders:
        assert order.qty * order.limit_price <= cap * account.nav + 1e-6

    results, _, plan_checks = _gate_all(plan, cfg, account, market)
    assert all(r.approved for r in results), [r.as_dict() for r in results if not r.approved]
    assert all(c.passed for c in plan_checks), [c.as_dict() for c in plan_checks if not c.passed]


def test_sync_holdings_adopts_corrects_and_removes():
    state = _state(holdings={"TLT": Holding("TLT", 5, 100.0, helpers.SESSION_DAY, 100.0)})
    account = _account(nav=100_000.0, positions={"SPY": (10, 400.0), "TLT": (7, 100.0)})
    notes = engine.sync_holdings(state, account, helpers.SESSION_DAY)
    assert set(state.holdings) == {"SPY", "TLT"}
    assert state.holdings["SPY"].qty == 10
    assert state.holdings["TLT"].qty == 7
    assert any("adopted" in n for n in notes)
    assert any("corrected" in n for n in notes)


def test_end_of_window_has_no_flatten_and_runs_to_the_last_day():
    cfg = helpers.cfg()
    assert cfg.get("strategy.end_of_window.flatten_date") == "2026-12-10"
    assert cfg.get("strategy.end_of_window.flatten_enabled") is False


def test_an_approved_cut_of_100_percent_sells_every_fund_including_the_hedge(monkeypatch, tmp_path):
    """`approve 100` in Slack writes a 0.0 overlay: the book, SH included, goes to cash for the day."""
    import json

    cfg = helpers.cfg()
    cfg.raw["paths"]["state_dir"] = str(tmp_path)
    market = helpers.market_view(cfg)
    prices = {s: market.price(s) for s in ("SH", "SGOV", "IEF")}
    account = _account(nav=100_000.0, positions={s: (100, p) for s, p in prices.items()})
    holdings = {s: Holding(s, 100, p, helpers.SESSION_DAY, p, sleeve="hedge" if s == "SH" else "padding")
                for s, p in prices.items()}
    risk_off = Regime(as_of=helpers.SESSION_DAY, instrument="SPY", close=390.0, sma=400.0, risk_on=False,
                      detail="test: risk-off")
    monkeypatch.setattr(engine.signals, "select", lambda *a, **k: Selection(
        as_of=helpers.SESSION_DAY, regime=risk_off, candidates=(), selected=(), padded=(),
        defensive_mode=True, notes=("test",)))
    monkeypatch.setattr(engine.hedge_mod, "decide", lambda *a, **k: HedgeDecision(
        active=True, weight=0.15, symbol="SH", disabled=False, disabled_reason="", atr_pct=0.02,
        stop_budget_weight=0.15))
    (tmp_path / "overlay.json").write_text(json.dumps({
        "risk_multiplier": 0.0, "no_new_entry": [], "rationale": "approved: 100% less risk",
        "sources": ["https://example.test/a"], "confidence": 0.6, "expires": helpers.SESSION_DAY.isoformat()}))

    plan = engine.plan_session(_state(holdings=dict(holdings)), market, account, cfg)

    assert {o.symbol: o.qty for o in plan.orders if o.side is Side.SELL} == {"SH": 100, "SGOV": 100, "IEF": 100}
    assert not [o for o in plan.orders if o.side is Side.BUY]
