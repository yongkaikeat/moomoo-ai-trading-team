"""State belongs to one account.

The accident this guards against: a rehearsal against a mock 100,000 account, then a
real dry run against a 1,000,000 paper account. Without an account key the second run
inherits `peak_nav=100,000` and records a +900% day, and a third run against the real
100,000 competition account would inherit `peak_nav=1,000,000`, read as a -90% drawdown
and trip `M4` on its first session.
"""

from __future__ import annotations

from datetime import date

from broker.mock import MockBroker
from broker.runner import Session, account_identity
from risk.journal import Journal
from risk.killswitch import KillSwitch
from strategy.state import StateStore, StrategyState
from tests import helpers

OTHER_ACCOUNT = "US Margin Account [Paper Trading]"


def _session(tmp_path, cash: float, label: str) -> tuple[Session, Journal]:
    cfg = helpers.cfg()
    cfg.raw["paths"]["log_dir"] = str(tmp_path / "logs")
    cfg.raw["paths"]["state_dir"] = str(tmp_path / "state")

    broker = MockBroker(cfg=cfg, cash=cash, label=label)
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
        dry_run=True,
        sleep=lambda _seconds: None,
    )
    return session, journal


def test_rebase_resets_performance_memory_but_not_control_latches():
    state = StrategyState.bootstrap(date(2026, 11, 16), 100_000.0)
    state.account_id = "old|paper"
    current = state.rebase_for_account("new|paper", date(2026, 11, 17), 1_000_000.0)

    assert current == "old|paper"
    assert state.account_id == "new|paper"
    assert state.peak_nav == 1_000_000.0
    assert state.starting_nav == 1_000_000.0
    assert state.drawdown(1_000_000.0) == 0.0
    assert state.window_start == date(2026, 11, 17)


def test_rebase_keeps_halt_and_hedge_latches():
    state = StrategyState.bootstrap(date(2026, 11, 16), 100_000.0)
    state.account_id = "old|paper"
    state.halt("drawdown ladder")
    state.hedge_disabled = True
    state.hedge_disabled_reason = "sleeve lost 1%"

    state.rebase_for_account("new|paper", date(2026, 11, 17), 100_000.0)

    assert state.halted and state.halt_reason == "drawdown ladder"
    assert state.hedge_disabled and state.hedge_disabled_reason == "sleeve lost 1%"


def test_same_account_keeps_the_track_record():
    state = StrategyState.bootstrap(date(2026, 11, 16), 100_000.0)
    state.account_id = "acct|paper"
    state.mark(120_000.0)

    assert state.rebase_for_account("acct|paper", date(2026, 11, 17), 118_000.0) is None
    assert state.peak_nav == 120_000.0


def test_unknown_account_triggers_a_rebase_not_a_guess():
    # A state written before the field existed must not be treated as this account.
    state = StrategyState.bootstrap(date(2026, 11, 16), 100_000.0)
    state.mark(1_000_000.0)

    assert state.rebase_for_account("acct|paper", date(2026, 11, 17), 100_000.0) == "unlabelled"
    assert state.peak_nav == 100_000.0


def test_state_round_trip_keeps_the_account_id():
    state = StrategyState.bootstrap(date(2026, 11, 16), 100_000.0)
    state.account_id = "acct|paper"

    assert StrategyState.from_dict(state.to_dict()).account_id == "acct|paper"


def test_a_first_run_binds_the_account_without_a_rebase(tmp_path):
    # No state file means no previous owner: binding it is not a re-base.
    session, journal = _session(tmp_path, cash=100_000.0, label=helpers.COMPETITION_LABEL)
    result = session.run()

    after = StateStore(str(tmp_path / "state")).load(helpers.SESSION_DAY, 100_000.0)
    assert after.account_id == account_identity(session.broker.account())
    assert not [d for d in journal.read_decisions() if d["action"] == "state_rebase"]
    assert not any("re-based" in note for note in result.notes)


def test_a_second_account_does_not_inherit_the_first_peak(tmp_path):
    first, _ = _session(tmp_path, cash=100_000.0, label=helpers.COMPETITION_LABEL)
    first.run()

    store = StateStore(str(tmp_path / "state"))
    before = store.load(helpers.SESSION_DAY, 100_000.0)
    assert before.account_id == account_identity(first.broker.account())
    assert before.peak_nav == 100_000.0

    second, journal = _session(tmp_path, cash=1_000_000.0, label=OTHER_ACCOUNT)
    result = second.run()

    after = store.load(helpers.SESSION_DAY, 100_000.0)
    assert after.account_id == account_identity(second.broker.account())
    assert after.account_id != before.account_id
    assert after.peak_nav == 1_000_000.0, "the richer account must not read as a 10x gain"
    assert after.drawdown(1_000_000.0) == 0.0, "and must not trip M4 either"

    rebases = [d for d in journal.read_decisions() if d["action"] == "state_rebase"]
    assert rebases and rebases[-1]["inputs"]["previous"] == before.account_id
    assert any("re-based" in note for note in result.notes)

    last_row = journal.read_equity()[-1]
    assert float(last_row["day_pnl_pct"]) == 0.0, "no +900% day from a switched account"
