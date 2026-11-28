"""A whole session against the in-memory broker: dry run, live, idempotency, kill."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from broker.ledger import OrderHistory, rebuild
from broker.mock import MockBroker
from broker.runner import Session
from broker.types import Fill, Intent, Order, Side
from risk import gate
from risk.journal import Journal
from risk.killswitch import KillSwitch
from strategy import engine
from strategy.state import StateStore
from tests import helpers
from tools.run_session import market_closed_reason, missing_account_id


def _setup(tmp_path, dry_run: bool, **broker_overrides):
    cfg = helpers.cfg()
    cfg.raw["paths"]["log_dir"] = str(tmp_path / "logs")
    cfg.raw["paths"]["state_dir"] = str(tmp_path / "state")

    broker = MockBroker(cfg=cfg, cash=100_000.0, **broker_overrides)
    bars = {
        symbol: helpers.bars_ending(helpers.SESSION_DAY, seed=i + 4)
        for i, symbol in enumerate(cfg.trading_symbols)
    }
    broker.set_bars(bars)
    broker.set_quotes({s: b[-1].close for s, b in bars.items()}, ts=helpers.NOW_ET)

    journal = Journal(cfg.get("paths.log_dir"))
    session = Session(
        cfg,
        broker,
        journal=journal,
        store=StateStore(cfg.get("paths.state_dir")),
        kill=KillSwitch(
            kill_file=str(tmp_path / "KILL"),
            state_file=str(tmp_path / "state" / "kill_state.json"),
            journal=journal,
        ),
        now_et=helpers.NOW_ET,
        dry_run=dry_run,
        sleep=lambda _seconds: None,
    )
    return cfg, broker, journal, session


def test_dry_run_plans_and_gates_but_sends_nothing(tmp_path):
    cfg, broker, journal, session = _setup(tmp_path, dry_run=True)
    result = session.run()

    assert result.dry_run
    assert result.plan.orders
    assert result.gate_results
    assert broker.fills == []
    assert any("dry run" in note for note in result.notes)

    decisions = {d["action"] for d in journal.read_decisions()}
    assert "gate_approve" in decisions
    assert journal.read_equity(), "the equity row is written even on a dry run"


def test_live_run_fills_every_approved_order(tmp_path):
    cfg, broker, journal, session = _setup(tmp_path, dry_run=False)
    result = session.run()

    assert result.fills
    assert len(result.fills) == len(result.approved_orders)
    assert journal.read_fills()
    assert broker.account().cash >= -1e-6

    for fill in result.fills:
        assert fill.fees > 0  # the handbook platform fee is charged


def test_rerunning_the_same_session_does_not_duplicate_orders(tmp_path):
    cfg, broker, journal, session = _setup(tmp_path, dry_run=False)
    session.run()
    first_count = len(journal.read_fills())

    again = Session(
        cfg,
        broker,
        journal=journal,
        store=StateStore(cfg.get("paths.state_dir")),
        kill=KillSwitch(
            kill_file=str(tmp_path / "KILL"),
            state_file=str(tmp_path / "state" / "kill_state.json"),
            journal=journal,
        ),
        now_et=helpers.NOW_ET,
        dry_run=False,
        sleep=lambda _seconds: None,
    ).run()

    assert len(journal.read_fills()) == first_count
    assert again.plan.orders == [] or again.fills == []


def test_kill_file_blocks_execution_and_flattens(tmp_path):
    cfg, broker, journal, session = _setup(tmp_path, dry_run=False)
    session.run()  # build a position first
    held = dict(broker.qty)
    assert held

    (tmp_path / "KILL").write_text("stop", encoding="utf-8")
    flat = Session(
        cfg,
        broker,
        journal=journal,
        store=StateStore(cfg.get("paths.state_dir")),
        kill=KillSwitch(
            kill_file=str(tmp_path / "KILL"),
            state_file=str(tmp_path / "state" / "kill_state.json"),
            journal=journal,
        ),
        now_et=helpers.NOW_ET,
        dry_run=False,
        sleep=lambda _seconds: None,
    ).run()

    assert flat.kill_engaged
    assert flat.mode == "flatten"
    assert all(order.side.value == "sell" for order in flat.plan.orders)
    assert any("kill" in d["action"] for d in journal.read_decisions())


def test_wrong_account_is_killed_before_any_order(tmp_path):
    cfg, broker, journal, session = _setup(tmp_path, dry_run=False, label="Personal Paper Account")
    result = session.run()
    assert result.kill_engaged
    assert result.fills == []


def test_partial_fill_residual_is_retried_once(tmp_path):
    cfg, broker, journal, session = _setup(tmp_path, dry_run=False, fill_ratio=0.5)
    result = session.run()
    assert result.fills
    attempted = {f.order_key for f in result.fills}
    assert attempted
    actions = [d["action"] for d in journal.read_decisions()]
    assert "partial_fill" in actions


@pytest.mark.parametrize("last_day,expected_status", [
    (date(2026, 11, 16), "fresh"), (date(2026, 11, 13), "stale"), (None, "absent"),
])
def test_premarket_bar_dates_are_journalled_without_placing_orders(tmp_path, last_day, expected_status):
    cfg, broker, journal, session = _setup(tmp_path, dry_run=True)
    session.now_et = helpers.NOW_ET.replace(hour=5, minute=0)
    broker.qty = {"SH": 444, "SGOV": 49}
    broker.cash = 50_700.0
    broker.avg_price = {s: 100.0 for s in broker.qty}
    for symbol, qty in broker.qty.items():
        broker.bars[symbol] = (
            helpers.bars_ending(last_day, daily_drift=0, noise=0) if last_day else []
        )
        journal.fill(
            Fill(order_key=f"seed:{symbol}", symbol=symbol, side=Side.BUY,
                 qty=qty, price=100.0, ts=session.now_et, reason="test holding"),
            helpers.SESSION_DAY,
        )
    broker.set_quotes({s: 100.0 for s in cfg.trading_symbols}, ts=session.now_et)
    result = session.run()
    assert result.fills == []
    assert broker.fills == []
    assert result.monitor.kill == (expected_status != "fresh")
    records = [d for d in journal.read_decisions() if d["action"] == "daily_bar_freshness"]
    assert len(records) == 1
    record = records[0]
    assert record["outcome"] == ("pass" if expected_status == "fresh" else "fail")
    assert record["inputs"]["as_of"] == session.now_et.isoformat()
    details = json.loads(record["checks"][0]["detail"])
    assert details["bars"] == {
        s: {"actual": last_day.isoformat() if last_day else None,
            "expected": "2026-11-16", "status": expected_status}
        for s in broker.qty
    }
    risk = json.loads((tmp_path / "state" / "risk_state.json").read_text())
    saved = next(t for t in risk["triggers"] if t["trigger"] == "K_missing_bar")
    assert saved["detail"] == record["checks"][0]["detail"]


def test_fresh_bars_do_not_reset_an_existing_kill_latch(tmp_path):
    _, broker, _, session = _setup(tmp_path, dry_run=True)
    session.kill.engage("prior incident", helpers.SESSION_DAY, ["flatten"])
    before = session.kill.state_file.read_bytes()
    session.run()
    assert session.kill.is_active()
    assert session.kill.state_file.read_bytes() == before
    assert broker.fills == []


def test_a_market_holiday_stops_the_live_path_before_the_broker(tmp_path):
    """A weekday schedule fires on Thanksgiving; the runner must not plan against stale bars."""
    cfg = helpers.cfg()
    assert market_closed_reason(cfg, date(2026, 11, 26)) is not None
    assert market_closed_reason(cfg, date(2026, 11, 25)) is None
    # The half day is a session, not a holiday: we trade it and flatten at 12:30 ET.
    assert market_closed_reason(cfg, date(2026, 11, 27)) is None


def test_a_live_run_refuses_when_no_account_id_is_configured():
    """Ids are not committed. An empty one must stop the run before the broker sees it,
    because the visible symptom otherwise is A2 failing and the kill switch latching.
    """
    cfg = helpers.cfg()
    cfg.raw["moomoo"]["acc_id"] = ""
    reason = missing_account_id(cfg)
    assert reason and "MOOMOO_ACC_ID" in reason

    cfg.raw["moomoo"]["acc_id"] = "4866255"
    assert missing_account_id(cfg) is None


@pytest.mark.parametrize("start,first,count", [
    ("0400", "05:00", 60), ("0613", "06:15", 55),
    ("0615", "06:15", 55), ("0616", "06:30", 54),
    ("0845", "08:45", 45), ("1945", "19:45", 1), ("1946", None, 0),
])
def test_local_schedule_quarter_hours_and_named_sessions(tmp_path, start, first, count):
    script = Path(__file__).resolve().parents[1] / "tools" / "local_schedule.sh"
    # Sourcing must not load credentials or write any operational files.
    commands = '''
source "$1"
schedule_start_et="$2"
log() { :; }
wait_until_et() { printf 'WAIT %02d:%02d\\n' "$1" "$2"; }
run_logged_command() { printf 'RUN %s |' "$1"; shift; printf ' %s' "$@"; printf '\\n'; }
run_schedule
'''
    result = subprocess.run(
        ["bash", "-c", commands, "test", str(script), start],
        cwd=tmp_path, capture_output=True, text=True, timeout=5, check=True,
    )
    lines = result.stdout.splitlines()
    waits = [line.removeprefix("WAIT ") for line in lines if line.startswith("WAIT ")]
    runs = [line for line in lines if line.startswith("RUN ")]
    assert len(waits) == len(runs) == count
    assert (waits[0] if waits else None) == first
    assert waits == sorted(set(waits))
    minutes = [int(slot[:2]) * 60 + int(slot[3:]) for slot in waits]
    assert all(b - a == 15 for a, b in zip(minutes, minutes[1:]))
    named = {
        "08:45": "pre-market-08:45 session",
        "10:00": "rebalance-10:00 session",
        "16:15": "close-16:15 session",
        "16:30": "research dry-run mark",
    }
    for index, (slot, run) in enumerate(zip(waits, runs)):
        assert lines[index * 2] == f"WAIT {slot}"
        label = named.get(slot, f"monitor check at {slot} ET")
        assert run.startswith(f"RUN {label} | python -m tools.run_session --broker moomoo")
        assert ("--no-dry-run" in run) == (slot != "16:30")
    assert not (tmp_path / "logs").exists()


def test_local_schedule_stops_after_failed_command(tmp_path):
    script = Path(__file__).resolve().parents[1] / "tools" / "local_schedule.sh"
    result = subprocess.run(
        ["bash", "-c", '''
source "$1"
schedule_start_et=0615
log() { :; }
wait_until_et() { :; }
run_logged_command() { printf 'attempt\\n'; return 7; }
run_schedule
''', "test", str(script)],
        cwd=tmp_path, capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 7
    assert result.stdout.splitlines() == ["attempt"]


def _history_fill(symbol, side, qty, day=helpers.SESSION_DAY, key=None):
    return {"symbol": symbol, "side": side, "qty": qty, "session": day.isoformat(),
            "order_key": key or f"{day}:{symbol}:{side}"}


def test_cycles_advance_only_after_full_exit_and_survive_legacy_keys():
    records = [_history_fill("SH", "buy", 10), _history_fill("SH", "sell", 4)]
    history = OrderHistory.from_fills(records, helpers.SESSION_DAY)
    assert history.position_cycles.get("SH", 0) == 0
    records.append(_history_fill("SH", "sell", 6))
    history = OrderHistory.from_fills(records, helpers.SESSION_DAY)
    assert history.position_cycles == {"SH": 1}
    assert "2026-11-17:SH:buy" in history.executed_keys
    assert "2026-11-17:SH:buy:cycle1" not in history.executed_keys
    # Even an imported legacy re-entry without a suffix reserves its inferred cycle.
    records.append(_history_fill("SH", "buy", 3))
    history = OrderHistory.from_fills(records, helpers.SESSION_DAY)
    assert history.position_cycles == {"SH": 1}
    assert "2026-11-17:SH:buy:cycle1" in history.executed_keys
    records.append(_history_fill("SH", "sell", 3, key="2026-11-17:SH:sell:cycle1"))
    assert OrderHistory.from_fills(records, helpers.SESSION_DAY).position_cycles == {"SH": 2}
    assert OrderHistory.from_fills(records, helpers.SESSION_DAY).executed_count == len(records)


def test_overnight_inventory_and_new_day_use_compatible_keys():
    yesterday = helpers.SESSION_DAY - timedelta(days=1)
    records = [_history_fill("SH", "buy", 10, yesterday)]
    assert OrderHistory.from_fills(records, helpers.SESSION_DAY).position_cycles == {}
    records.append(_history_fill("SH", "sell", 10))
    assert OrderHistory.from_fills(records, helpers.SESSION_DAY).position_cycles == {"SH": 1}
    next_day = helpers.SESSION_DAY + timedelta(days=1)
    history = OrderHistory.from_fills(records, next_day)
    assert history.position_cycles == {} and history.executed_keys == set()


@pytest.mark.parametrize("records", [
    [_history_fill("SH", "sell", 1)],
    [_history_fill("SH", "buy", 1), _history_fill("SH", "sell", 2)],
    [_history_fill("SH", "buy", 1.5)],
    [_history_fill("SH", "buy", True)],
    [_history_fill("SH", "buy", 0)],
    [_history_fill("SH", "buy", 1, helpers.SESSION_DAY + timedelta(days=1))],
    [_history_fill("SH", "buy", 1), _history_fill("SH", "buy", 1, helpers.SESSION_DAY - timedelta(days=1))],
])
def test_invalid_fill_history_cannot_unlock_reentry(records):
    with pytest.raises(ValueError):
        OrderHistory.from_fills(records, helpers.SESSION_DAY)


def _reentry_session(tmp_path, monkeypatch, *, dry_run=False, partial=False):
    cfg, broker, journal, session = _setup(tmp_path, dry_run=dry_run)
    broker.set_bars({s: helpers.bars_ending(helpers.SESSION_DAY, daily_drift=0, noise=0)
                     for s in cfg.trading_symbols})
    broker.set_quotes({s: 100.0 for s in cfg.trading_symbols}, spread_bps=0, ts=helpers.NOW_ET)
    broker.qty = {"IEF": 55}
    broker.avg_price = {"IEF": 100.0}
    broker.cash = 94_500.0
    broker.fill_ratio = 0.5 if partial else 1.0
    for symbol, side, qty in (("SH", Side.BUY, 10), ("SGOV", Side.BUY, 10),
                              ("SH", Side.SELL, 10), ("SGOV", Side.SELL, 10), ("IEF", Side.BUY, 55)):
        journal.fill(Fill(f"{helpers.SESSION_DAY}:{symbol}:{side.value}", symbol, side, qty,
                          100.0, helpers.NOW_ET, reason="synthetic prior trade"), helpers.SESSION_DAY)
    def plan(*args, **kwargs):
        return engine.Plan(helpers.SESSION_DAY, "rebalance", orders=[
            Order("SH", Side.BUY, 100, 100, Intent.HEDGE, "test hedge", "hedge", "preserve-tag"),
            Order("SGOV", Side.BUY, 50, 100, Intent.OPEN, "test padding", "padding"),
        ])
    monkeypatch.setattr(engine, "plan_session", plan)
    return cfg, broker, journal, session


def test_sh_sgov_reentry_preserves_fills_and_duplicate_protection(tmp_path, monkeypatch):
    cfg, broker, journal, session = _reentry_session(tmp_path, monkeypatch)
    before = journal.fills_path.read_bytes()
    first = session.run()
    assert len(first.fills) == 2
    expected = {f"{helpers.SESSION_DAY}:{s}:buy:cycle1" for s in ("SH", "SGOV")}
    assert {f.order_key for f in first.fills} == expected
    assert journal.fills_path.read_bytes().startswith(before)
    assert len(journal.read_fills()) == 7
    assert rebuild(100000, journal.dir).reconcile(broker.account()) == {}
    assert all(o.position_cycle == 1 for o in first.approved_orders)
    assert first.plan.as_dict()["orders"][0]["position_cycle"] == 1
    # Reconstruct Session from disk, not the previous in-memory state.
    again = Session(cfg, broker, journal=journal, store=session.store, kill=session.kill,
                    now_et=helpers.NOW_ET, dry_run=False, sleep=lambda _: None).run()
    assert again.fills == []
    assert all("R3" in {v.id for v in r.vetoes} for r in again.gate_results)
    assert len(broker.fills) == 2
    assert {r.order.idempotency_key(helpers.SESSION_DAY) for r in again.gate_results} == expected


def test_reentry_can_be_closed_again_and_next_cycle_is_distinct(tmp_path, monkeypatch):
    cfg, broker, journal, session = _reentry_session(tmp_path, monkeypatch)
    # Test multiple round trips independently of the production daily order limit.
    cfg.raw["internal"]["min_executed_orders_per_day_cap"] = 100
    session.run()
    results, fills = session.flatten_positions()
    assert all(r.approved for r in results)
    assert {f.order_key for f in fills if f.symbol in ("SH", "SGOV")} == {
        "2026-11-17:SH:sell:cycle1", "2026-11-17:SGOV:sell:cycle1"}
    history = OrderHistory.from_fills(journal.read_fills(), helpers.SESSION_DAY)
    assert history.position_cycles == {"SH": 2, "SGOV": 2, "IEF": 1}
    assert not broker.qty
    session.dry_run = True
    next_plan = session.run()
    assert all(o.position_cycle == 2 for o in next_plan.plan.orders)


def test_reentry_partial_retries_keep_same_cycle_and_metadata(tmp_path, monkeypatch):
    _, broker, journal, session = _reentry_session(tmp_path, monkeypatch, partial=True)
    attempted = []
    place = broker.place_order
    def record(order, day):
        attempted.append(order)
        return place(order, day)
    broker.place_order = record
    result = session.run()
    assert result.fills
    assert all(order.position_cycle == 1 for order in attempted)
    assert all(order.tag == "preserve-tag" for order in attempted if order.symbol == "SH")
    assert {f.order_key for f in result.fills} == {
        "2026-11-17:SH:buy:cycle1", "2026-11-17:SGOV:buy:cycle1"}
    assert all(key.endswith(":cycle1") for key in broker.cancelled)
    count = len(journal.read_fills())
    again = session.run()
    assert again.fills == [] and len(journal.read_fills()) == count


def test_unfilled_reentry_does_not_mint_new_keys_on_each_attempt(tmp_path, monkeypatch):
    _, broker, journal, session = _reentry_session(tmp_path, monkeypatch)
    attempted = []
    def unfilled(order, day):
        attempted.append(order.idempotency_key(day))
        return None
    broker.place_order = unfilled
    session.run()
    session.run()
    assert len(attempted) == 8  # two symbols, two attempts, two sessions
    assert set(attempted) == {"2026-11-17:SH:buy:cycle1", "2026-11-17:SGOV:buy:cycle1"}
    assert len(journal.read_fills()) == 5


@pytest.mark.parametrize("restriction,check_id", [("kill", "A3"), ("halt", "A4"),
                                                   ("entries", "R1"), ("count", "N2"),
                                                   ("mismatch", "A5")])
def test_reentry_never_bypasses_other_gates(restriction, check_id):
    cfg = helpers.cfg()
    order = Order("SH", Side.BUY, 10, 100, Intent.HEDGE, "reentry", position_cycle=1)
    overrides = {"position_cycles": {"SH": 1}, "existing_order_keys": frozenset({"2026-11-17:SH:buy"})}
    overrides.update({
        "kill": {"kill_switch_active": True}, "halt": {"halted": True},
        "entries": {"entries_blocked": True}, "count": {"orders_executed_today": 12},
        "mismatch": {"ledger_qty": {"SH": 1}},
    }[restriction])
    ctx = helpers.gate_ctx(cfg, helpers.account(), {"SH": 100}, **overrides)
    result = gate.check_order(order, ctx, cfg)
    assert check_id in {v.id for v in result.vetoes}


def test_gate_rejects_arbitrary_cycle_and_duplicates_in_one_plan():
    cfg = helpers.cfg()
    order = Order("SH", Side.BUY, 10, 100, Intent.HEDGE, "reentry", position_cycle=1)
    ctx = helpers.gate_ctx(cfg, helpers.account(), {"SH": 100})
    assert "R3" in {v.id for v in gate.check_order(order, ctx, cfg).vetoes}
    ctx = replace(ctx, position_cycles={"SH": 1})
    results, _ = gate.run([order, order], ctx, cfg)
    assert results[0].approved
    assert "R3" in {v.id for v in results[1].vetoes}
    assert "R3" in {v.id for v in gate.check_order(replace(order, position_cycle=2), ctx, cfg).vetoes}
    assert "R3" in {v.id for v in gate.check_order(order, replace(ctx, ledger_qty=None), cfg).vetoes}


def test_broker_remark_fill_and_cancellation_share_the_cycle_key():
    from broker.moomoo_mcp import MoomooMcpBroker
    calls = []
    def call(tool, args):
        calls.append((tool, args))
        return {"code": 0, "dealt_qty": 10, "dealt_avg_price": 100}
    broker = MoomooMcpBroker(helpers.cfg(), call, {"place_order": "place", "cancel_order": "cancel"})
    order = Order("SH", Side.BUY, 10, 100, Intent.HEDGE, "test reentry", position_cycle=1)
    fill = broker.place_order(order, helpers.SESSION_DAY)
    assert fill.order_key == "2026-11-17:SH:buy:cycle1"
    assert broker.cancel_order(order, helpers.SESSION_DAY)
    assert calls[0][1]["remark"] == calls[1][1]["remark"] == "qoder:2026-11-17:SH:buy:cycle1"


@pytest.mark.parametrize("cycle", [-1, True, 1.5, "1"])
def test_order_rejects_invalid_position_cycle(cycle):
    with pytest.raises(ValueError, match="position cycle"):
        Order("SH", Side.BUY, 10, 100, Intent.HEDGE, "test", position_cycle=cycle)


def test_broker_error_burst_is_counted_and_journalled(tmp_path):
    cfg, broker, journal, session = _setup(tmp_path, dry_run=False)
    broker.reject_symbols = frozenset(cfg.trading_symbols)
    result = session.run()
    assert any(d["action"] == "order_error" for d in journal.read_decisions())
    assert result.fills == []


def test_a_live_run_saves_each_position_with_its_value_and_gain(tmp_path):
    cfg, broker, journal, session = _setup(tmp_path, dry_run=False)
    session.run()
    saved = json.loads((tmp_path / "state" / "positions.json").read_text())
    rows = {r["symbol"]: r for r in saved["positions"]}
    held = {s: p for s, p in broker.account().positions.items() if p.qty}
    assert set(rows) == set(held) and rows
    for symbol, row in rows.items():
        assert row["qty"] == held[symbol].qty
        assert row["value"] == round(row["qty"] * row["price"], 2)
        assert row["pnl"] == round(row["value"] - row["qty"] * held[symbol].avg_price, 2)


def test_each_run_adds_the_benchmark_price_for_the_dashboard(tmp_path):
    cfg, broker, journal, session = _setup(tmp_path, dry_run=False)
    session.run()
    session.run()
    lines = (journal.dir / "benchmark.csv").read_text().splitlines()
    assert lines[0] == "ts,symbol,price" and len(lines) == 3
    assert lines[1].split(",")[1] == "SPY" and float(lines[1].split(",")[2]) > 0


def test_outside_market_hours_display_prices_use_the_newest_15_minute_bar(tmp_path, capsys):
    cfg, broker, journal, session = _setup(tmp_path, dry_run=False)
    session.run()
    account = broker.account()
    market = session._market(account, cfg.trading_symbols, helpers.NOW_ET)
    fund = next(s for s, p in account.positions.items() if p.qty and s != "SPY")
    last = {s: market.price(s) for s in session._display_prices(account, market, helpers.NOW_ET)}
    evening, asked = helpers.NOW_ET.replace(hour=18, minute=1), []

    def latest_bars(symbols):
        asked.append(symbols)
        return {"SPY": (evening.replace(minute=0), 700.0), fund: (evening - timedelta(hours=9), 1.0)}

    broker.latest_bars = latest_bars
    assert session._display_prices(account, market, helpers.NOW_ET) == last and not asked, "in hours: last price"
    prices = session._display_prices(account, market, evening)
    assert prices["SPY"] == 700.0, "a current bar replaces the last regular-hours trade"
    assert prices[fund] == last[fund], "a bar from 9 hours ago is not current"
    said = capsys.readouterr().out
    assert "no current bar at 18:01 ET, last price kept (newest bar): " in said
    assert f"{fund} {evening:%m-%d} 09:01 1.0" in said
    assert "SPY" not in said.split("newest bar")[-1], "a current bar is not reported"
    broker.latest_bars = lambda symbols: 1 / 0
    assert session._display_prices(account, market, evening) == last
    assert "last prices kept: ZeroDivisionError" in capsys.readouterr().out


def test_a_failed_positions_snapshot_never_fails_the_run(tmp_path, monkeypatch, capsys):
    cfg, broker, journal, session = _setup(tmp_path, dry_run=False)
    monkeypatch.setattr(session.store, "save_positions", lambda payload: 1 / 0)
    session.run()  # must not raise
    assert "positions snapshot not saved: ZeroDivisionError" in capsys.readouterr().out


def test_once_the_runs_time_for_fills_is_used_an_order_waits_for_the_next_run(tmp_path):
    # 23 Nov: an unfilled pre-market order kept a cloud run past QCA's 300 s, the command went to the
    # background, and the session ended mid-order. Past its time for fills, a run sends no more orders.
    import time

    cfg, broker, journal, session = _setup(tmp_path, dry_run=False)
    session.fill_deadline = time.monotonic() - 1
    result = session.run()
    assert result.approved_orders and not result.fills
    assert '"action": "order_deferred"' in (journal.dir / "decisions.jsonl").read_text()
    assert not any(p.qty for p in broker.account().positions.values()), "no order reached the broker"
