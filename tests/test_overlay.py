"""AI risk overlay: fail-safe loading, risk-only application, and shadow logging."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from broker.types import Side
from risk.journal import Journal
from strategy import engine
from strategy.state import Holding, StrategyState
from tests import helpers
from tools.run_session import record_overlay_outputs


def _payload(**overrides) -> dict:
    payload = {
        "risk_multiplier": 0.75,
        "no_new_entry": ["XLE"],
        "rationale": "Reduce exposure while event risk is elevated.",
        "sources": ["https://example.com/risk-note"],
        "confidence": 0.8,
        "expires": helpers.SESSION_DAY.isoformat(),
    }
    payload.update(overrides)
    return payload


def _write(path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _state(holdings=None) -> StrategyState:
    state = StrategyState.bootstrap(helpers.SESSION_DAY, 100_000.0)
    state.roll_day(helpers.SESSION_DAY, 100_000.0)
    state.holdings = holdings or {}
    return state


def test_multiplier_above_one_is_clamped_and_cannot_increase_weights(tmp_path):
    path = tmp_path / "overlay.json"
    _write(path, _payload(risk_multiplier=1.5))

    overlay = engine.load_risk_overlay(path, helpers.SESSION_DAY)
    before = {"SPY": 0.25, "SGOV": 0.10}
    after = engine.apply_risk_overlay(before, overlay)

    assert overlay.risk_multiplier == 1.0
    assert not overlay.default_fallback
    assert after == before
    assert all(after[symbol] <= before[symbol] for symbol in after)


def test_invalid_json_defaults_to_no_effect(tmp_path):
    path = tmp_path / "overlay.json"
    path.write_text("{not-json", encoding="utf-8")

    overlay = engine.load_risk_overlay(path, helpers.SESSION_DAY)

    assert overlay.default_fallback
    assert overlay.risk_multiplier == 1.0
    assert overlay.no_new_entry == ()
    assert "invalid JSON" in overlay.fallback_reason


def test_expired_overlay_defaults_to_no_effect(tmp_path):
    path = tmp_path / "overlay.json"
    _write(path, _payload(expires="2026-11-16"))

    overlay = engine.load_risk_overlay(path, helpers.SESSION_DAY)

    assert overlay.default_fallback
    assert overlay.risk_multiplier == 1.0
    assert overlay.no_new_entry == ()
    assert "expired" in overlay.fallback_reason


def test_missing_overlay_defaults_to_no_effect(tmp_path):
    overlay = engine.load_risk_overlay(tmp_path / "missing.json", helpers.SESSION_DAY)

    assert overlay.default_fallback
    assert overlay.risk_multiplier == 1.0
    assert overlay.no_new_entry == ()
    assert "missing" in overlay.fallback_reason


def test_overlay_cannot_add_symbols_not_in_original_plan():
    before = {"SPY": 0.25, "TLT": 0.15}
    overlay = engine.RiskOverlay(
        risk_multiplier=0.75,
        no_new_entry=("NOT_IN_PLAN",),
        rationale="test",
        sources=(),
        confidence=1.0,
        expires=helpers.SESSION_DAY.isoformat(),
    )

    after = engine.apply_risk_overlay(before, overlay)

    assert set(after) == set(before)
    assert "NOT_IN_PLAN" not in after


def test_valid_overlay_reduces_every_target_weight(tmp_path):
    path = tmp_path / "overlay.json"
    _write(path, _payload(risk_multiplier=0.5))
    overlay = engine.load_risk_overlay(path, helpers.SESSION_DAY)
    before = {"QQQ": 0.22, "SGOV": 0.05, "SH": 0.10}

    after = engine.apply_risk_overlay(before, overlay)

    assert not overlay.default_fallback
    assert after == pytest.approx({symbol: weight * 0.5 for symbol, weight in before.items()})


def test_no_new_entry_blocks_a_new_buy_but_preserves_the_target(tmp_path):
    cfg = helpers.cfg()
    cfg.raw["paths"]["state_dir"] = str(tmp_path / "state")
    market = helpers.market_view(cfg)
    account = helpers.account(cash=100_000.0)
    baseline = engine.plan_session(_state(), market, account, cfg, apply_overlay=False)
    baseline_buys = [order.symbol for order in baseline.orders if order.side is Side.BUY]
    assert baseline_buys
    blocked = baseline_buys[0]
    _write(tmp_path / "state" / "overlay.json", _payload(risk_multiplier=1.0, no_new_entry=[blocked]))

    plan = engine.plan_session(_state(), market, account, cfg)

    assert blocked in plan.desired
    assert blocked not in {order.symbol for order in plan.orders if order.side is Side.BUY}
    assert any(f"{blocked}: new buy blocked" in note for note in plan.notes)
    assert plan.shadow_no_overlay is not None
    assert blocked in {order.symbol for order in plan.shadow_no_overlay.orders if order.side is Side.BUY}


def test_overlay_does_not_change_stop_or_hedge_exits(tmp_path):
    cfg = helpers.cfg()
    cfg.raw["paths"]["state_dir"] = str(tmp_path / "state")
    market = helpers.market_view(cfg)
    spy_price = market.price("SPY")
    sh_price = market.price("SH")
    positions = {"SPY": (100, spy_price), "SH": (100, sh_price)}
    account = helpers.account(nav=150_000.0, positions=positions)
    holdings = {
        "SPY": Holding("SPY", 100, spy_price, helpers.SESSION_DAY, spy_price),
        "SH": Holding("SH", 100, sh_price, helpers.SESSION_DAY, sh_price, sleeve="hedge"),
    }
    stop = SimpleNamespace(
        symbol="SPY",
        stop_price=spy_price * 0.9,
        reference_price=spy_price,
        reason="test stop",
    )
    monitor = SimpleNamespace(
        flatten=False,
        halt=False,
        gross_cap=None,
        disable_hedge=False,
        disable_hedge_reason="",
        stop_exits=[stop],
        entries_blocked=False,
    )
    baseline = engine.plan_session(
        _state(dict(holdings)), market, account, cfg, monitor, apply_overlay=False
    )
    _write(
        tmp_path / "state" / "overlay.json",
        _payload(risk_multiplier=0.5, no_new_entry=["SPY", "SH"]),
    )

    plan = engine.plan_session(_state(dict(holdings)), market, account, cfg, monitor)

    def mandatory_exits(candidate):
        return [
            (order.symbol, order.side, order.qty, order.limit_price, order.reason)
            for order in candidate.orders
            if "trailing stop" in order.reason or "hedge exit" in order.reason
        ]

    assert mandatory_exits(plan) == mandatory_exits(baseline)
    assert {symbol for symbol, *_ in mandatory_exits(plan)} == {"SPY", "SH"}
    assert all(side is Side.SELL for _, side, *_ in mandatory_exits(plan))


def test_overlay_decision_and_shadow_use_journal_entry_format(tmp_path):
    journal = Journal(tmp_path / "logs")
    overlay = engine.load_risk_overlay(tmp_path / "missing.json", helpers.SESSION_DAY)
    shadow = engine.Plan(session_date=helpers.SESSION_DAY, mode="noop")
    plan = engine.Plan(
        session_date=helpers.SESSION_DAY,
        mode="noop",
        overlay=overlay,
        shadow_no_overlay=shadow,
    )
    result = SimpleNamespace(session_date=helpers.SESSION_DAY, plan=plan)

    record_overlay_outputs(SimpleNamespace(journal=journal), result)

    decision = journal.read_decisions()[-1]
    assert decision["action"] == "overlay_default"
    assert decision["inputs"]["default_fallback"] is True
    shadow_path = journal.dir / "shadow_no_overlay.jsonl"
    shadow_row = json.loads(shadow_path.read_text(encoding="utf-8").splitlines()[-1])
    expected_fields = {"ts", "session", "actor", "action", "symbol", "rule", "reason", "outcome", "inputs"}
    assert expected_fields == set(shadow_row)
    assert shadow_row["action"] == "shadow_no_overlay"
    assert shadow_row["inputs"]["plan"]["orders"] == []


def test_the_multiplier_may_be_any_step_of_five_percent_down_to_all_cash(tmp_path):
    from datetime import date
    from strategy.engine import apply_risk_overlay, load_risk_overlay
    path = tmp_path / "overlay.json"
    base = {"no_new_entry": [], "rationale": "r", "sources": ["https://x"], "confidence": 0.5, "expires": "2026-11-19"}
    for value, accepted in ((0.7, True), (0.0, True), (0.05, True), (0.33, False), (-0.1, False)):
        path.write_text(json.dumps({**base, "risk_multiplier": value}))
        overlay = load_risk_overlay(path, date(2026, 11, 19))
        assert overlay.default_fallback is (not accepted), value
    path.write_text(json.dumps({**base, "risk_multiplier": 0.0}))
    plan = {"TLT": 0.135, "IEF": 0.135, "SGOV": 0.045, "SH": 0.135}
    assert apply_risk_overlay(plan, load_risk_overlay(path, date(2026, 11, 19))) == {s: 0.0 for s in plan}


def test_the_plan_keeps_the_normal_weights_every_cut_is_measured_from(tmp_path):
    cfg = helpers.cfg()
    cfg.raw["paths"]["state_dir"] = str(tmp_path / "state")
    market, account = helpers.market_view(cfg), helpers.account(cash=100_000.0)
    baseline = engine.plan_session(_state(), market, account, cfg, apply_overlay=False)
    _write(tmp_path / "state" / "overlay.json", _payload(risk_multiplier=0.6, no_new_entry=[]))

    plan = engine.plan_session(_state(), market, account, cfg)

    assert plan.normal == baseline.desired and plan.normal
    assert plan.desired == pytest.approx({s: w * 0.6 for s, w in plan.normal.items()})


def test_an_approved_cut_trades_at_the_next_run_even_under_the_drift_limit(tmp_path):
    # 23 Nov: a 15% cut moved each bond fund by 2.0% of NAV, pre-market prices left it under the
    # 2.00% drift limit, and the approved cut sold nothing. A new or changed cut now always trades.
    cfg = helpers.cfg()
    cfg.raw["paths"]["state_dir"] = str(tmp_path / "state")
    market = helpers.market_view(cfg)
    baseline = engine.plan_session(_state(), market, helpers.account(cash=100_000.0), cfg, apply_overlay=False)
    qty = {s: int(w * 100_000 / market.price(s)) for s, w in baseline.desired.items()}
    account = helpers.account(positions={s: (q, market.price(s)) for s, q in qty.items()})
    hedge = cfg.universe["hedge_instrument"]

    def held():
        state = _state({s: Holding(s, q, market.price(s), helpers.SESSION_DAY, market.price(s),
                                   sleeve="hedge" if s == hedge else "core") for s, q in qty.items()})
        state.last_rebalance = helpers.SESSION_DAY
        return state

    _write(tmp_path / "state" / "overlay.json", _payload(risk_multiplier=0.95, no_new_entry=[]))
    plan = engine.plan_session(held(), market, account, cfg)
    assert plan.rebalanced and "cut_changed=True" in " ".join(plan.notes)
    assert plan.orders and all(o.side is Side.SELL for o in plan.orders)  # the 5% cut is sold

    traded = held()
    traded.rebalance_multiplier = 0.95  # the runner records it once every approved order filled
    assert not engine.plan_session(traded, market, account, cfg).rebalanced
    assert StrategyState.from_dict(traded.to_dict()).rebalance_multiplier == 0.95
