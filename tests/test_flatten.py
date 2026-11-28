"""Flattening the rehearsal book: it sells what is held, and nothing when nothing is held."""

from __future__ import annotations

from datetime import datetime, time

from broker.mock import MockBroker
from broker.runner import Session
from broker.types import Fill, Side
from risk.journal import Journal
from risk.killswitch import KillSwitch
from strategy.state import StateStore
from tests import helpers
from tools import flatten_rehearsal

ET = helpers.ET


def _session(tmp_path, dry_run: bool, now_et=helpers.NOW_ET, positions=None, **overrides):
    cfg = helpers.cfg()
    cfg.raw["paths"]["log_dir"] = str(tmp_path / "logs")
    cfg.raw["paths"]["state_dir"] = str(tmp_path / "state")

    qty = dict(positions or {})
    broker = MockBroker(
        cfg=cfg,
        cash=float(cfg.get("account.starting_nav_usd")) - sum(q * 100.0 for q in qty.values()),
        qty=qty,
        avg_price={symbol: 100.0 for symbol in qty},
        **overrides,
    )
    bars = {s: helpers.bars_ending(helpers.SESSION_DAY, seed=i + 4) for i, s in enumerate(cfg.trading_symbols)}
    broker.set_bars(bars)
    prices = {s: b[-1].close for s, b in bars.items()}
    broker.set_quotes(prices, ts=now_et)

    journal = Journal(cfg.get("paths.log_dir"))
    # The ledger has to know how the book was opened, or `A5` (broker positions match the
    # ledger) vetoes the sell — which is the gate doing its job, not a test defect.
    for symbol, quantity in qty.items():
        journal.fill(
            Fill(
                order_key=f"seed:{symbol}",
                symbol=symbol,
                side=Side.BUY,
                qty=quantity,
                price=100.0,
                ts=now_et,
                reason="opened before the flatten",
            ),
            helpers.SESSION_DAY,
        )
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
        now_et=now_et,
        dry_run=dry_run,
        sleep=lambda _seconds: None,
    )
    return cfg, broker, journal, session


def test_an_account_holding_only_cash_sells_nothing(tmp_path):
    cfg, broker, journal, session = _session(tmp_path, dry_run=False, positions={})

    results, fills = session.flatten_positions()

    assert results == [] and fills == []
    assert broker.fills == [], "no order may be invented to look busy"
    decision = next(d for d in journal.read_decisions() if d["action"] == "flatten")
    assert decision["outcome"] == "noop"
    assert "cash only" in decision["reason"]


def test_it_sells_exactly_the_holding_and_never_more(tmp_path):
    cfg, broker, journal, session = _session(tmp_path, dry_run=False, positions={"QQQ": 12})

    results, fills = session.flatten_positions()

    assert len(results) == 1
    order = results[0].order
    assert (order.symbol, order.side.value, order.qty, order.intent.value) == (
        "QQQ",
        "sell",
        12,
        "close",
    )
    checks = {c.id: c.passed for c in results[0].checks}
    assert checks["O2b"], "the no-short check is in play, not bypassed"
    assert results[0].approved, f"vetoed by {sorted(c.id for c in results[0].vetoes)}"
    assert [(f.symbol, f.side.value, f.qty) for f in fills] == [("QQQ", "sell", 12)]
    assert [(f.symbol, f.qty) for f in broker.fills] == [("QQQ", 12)]


def test_a_dry_run_flatten_reads_and_gates_but_sends_nothing(tmp_path):
    cfg, broker, journal, session = _session(tmp_path, dry_run=True, positions={"QQQ": 5})

    results, fills = session.flatten_positions()

    assert len(results) == 1 and results[0].approved
    assert fills == [] and broker.fills == []


def test_flatten_obeys_the_execution_window(tmp_path):
    """Outside 04:00-20:00 ET the sells are vetoed, exactly like any other order."""
    after_hours = datetime.combine(helpers.SESSION_DAY, time(22, 38), tzinfo=ET)
    cfg, broker, journal, session = _session(
        tmp_path, dry_run=False, now_et=after_hours, positions={"QQQ": 5}
    )

    results, fills = session.flatten_positions()

    assert results and not results[0].approved
    assert "O4" in {c.id for c in results[0].vetoes}
    assert fills == [] and broker.fills == []


def test_the_tool_refuses_outside_the_rehearsal_scope(capsys):
    assert flatten_rehearsal.main(["--no-dry-run"]) == 2
    assert "outside --rehearsal" in capsys.readouterr().err
