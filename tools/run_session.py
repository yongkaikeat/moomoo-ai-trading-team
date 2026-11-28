"""Run one paper session against cached bars, end to end, with nothing sent.

This is the runnable entry point: account -> market view -> risk monitor -> plan ->
gate -> journal -> equity row. Orders are planned and gated for real; they are only
*placed* when `--no-dry-run` is passed AND a broker adapter is configured.

Two brokers are available:

    mock    in-memory, fills against the cached close. Default. No network.
  moomoo  the Moomoo remote MCP adapter (paper account only). Needs the OAuth
          token named by `moomoo.token_file` and agent_config/mcp_tools.json.

Usage:
    python -m tools.run_session                    # last cached session, dry run
    python -m tools.run_session --as-of 2026-11-17
    python -m tools.run_session --broker moomoo --rehearsal     # declared non-competition account
    python -m tools.run_session --broker moomoo --no-dry-run   # blocked until GO LIVE

`--rehearsal` points the run at `account.rehearsal_account_id` — a paper account that is
not the competition account — and sends its logs and state to `logs/rehearsal`
and `state/rehearsal`, so it can prove the live path without touching the
competition record or its kill latch. It refuses if `moomoo.acc_id` is not the declared id.
Placing a fill there needs `account.rehearsal_orders_allowed: true` — an operator decision,
not an agent edit — and the OAuth grant has to carry `trade:write`.

`--as-of` is a mock-only flag: it exists for the mock broker, whose prices come from the
cache. A live broker session always runs at the current time, because a quote stamped now
cannot honestly be aged against a synthetic past session clock.

The live gate, not this script, decides whether an order may exist. This script
cannot approve, resize or skip anything.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import settings
from backtest import data as data_mod
from broker.mock import MockBroker
from broker.runner import LOOKBACK_SESSIONS, Session
from strategy import indicators as ind

WARMUP_DAYS = 600
SESSION_HOUR_ET = 10
ET = ZoneInfo("America/New_York")


def apply_rehearsal_scope(cfg, broker_name: str) -> str:
    """Point this run at the declared rehearsal account, in its own directories.

    The label swap happens in memory only: config.yaml keeps the competition label, so a
    plain `--broker moomoo` run can never inherit this scope. Returns the label used.
    A missing declaration, or an acc_id that is not the declared one, is a refusal, not
    a warning: the whole point is that this scope can only ever touch one account.
    """
    label = str(cfg.get("account.rehearsal_account_label") or "").strip()
    declared = str(cfg.get("account.rehearsal_account_id") or "").strip()
    if not label or not declared:
        raise SystemExit(
            "! --rehearsal needs account.rehearsal_account_label and account.rehearsal_account_id"
        )
    if broker_name != "moomoo":
        raise SystemExit("! --rehearsal exists to exercise the live path; it needs --broker moomoo")
    actual = str(cfg.get("moomoo.acc_id") or "").strip()
    if actual != declared:
        raise SystemExit(
            f"! --rehearsal refused: moomoo.acc_id={actual!r} is not the declared "
            f"account.rehearsal_account_id={declared!r}"
        )
    cfg.raw["paths"]["log_dir"] = cfg.get("account.rehearsal_log_dir")
    cfg.raw["paths"]["state_dir"] = cfg.get("account.rehearsal_state_dir")
    cfg.raw["account"]["competition_account_label"] = label
    return label


def placement_refusal(cfg, *, broker: str, rehearsal: bool, no_dry_run: bool) -> str | None:
    """Why this invocation must not place an order, or None when it may.

    Kept pure so the three ways in are testable without a broker: the mock broker, the
    rehearsal scope (its own opt-in, independent of GO LIVE), and the competition path
    (gated on `schedules.enabled`).
    """
    if not no_dry_run:
        return None
    if broker == "mock":
        return "the mock broker is a rehearsal only; refusing to treat its fills as real"
    if rehearsal:
        if not cfg.get("account.rehearsal_orders_allowed"):
            return (
                "rehearsal scope refuses to place orders until account.rehearsal_orders_allowed "
                "is true (operator decision, never an agent edit)"
            )
        return None
    if not cfg.get("schedules.enabled"):
        return "live placement is gated on GO LIVE: set schedules.enabled=true only after the operator says GO LIVE"
    return None


def _cached_last_session(cache_dir: Path) -> date | None:
    path = cache_dir / "SPY.csv"
    if not path.exists():
        return None
    bars = data_mod._read_cache(path)
    return bars[-1].day if bars else None


def _load_bars(cfg, as_of: date, cache_dir: Path) -> dict:
    start = as_of - timedelta(days=WARMUP_DAYS)
    bars = data_mod.load_universe(cfg.trading_symbols, start, as_of, cache_dir=cache_dir, offline=True)
    trimmed = {s: [b for b in series if b.day <= as_of] for s, series in bars.items()}
    return {s: series for s, series in trimmed.items() if series}


def missing_account_id(cfg) -> str | None:
    """Why a live run cannot start, when no account id is configured.

    Account ids are operator data and are not committed (`settings.ACCOUNT_ID_ENV`,
    `config.local.yaml`). Refusing here beats sending an empty acc_id to the broker, where
    the symptom would be A2 failing and the kill switch latching for the wrong reason.
    """
    if str(cfg.get("moomoo.acc_id") or "").strip():
        return None
    return (
        "moomoo.acc_id is empty: set MOOMOO_ACC_ID or fill config.local.yaml "
        "(see config.local.example.yaml) before a live run; account ids are deliberately "
        "not in the committed config"
    )


def record_overlay_outputs(session: Session, result) -> None:
    """Journal the live overlay and append its non-executing comparison plan."""
    overlay = result.plan.overlay
    if overlay is None:
        return

    session.journal.decision(
        session_date=result.session_date,
        actor="RiskOfficer",
        action="overlay_default" if overlay.default_fallback else "overlay",
        reason=overlay.fallback_reason if overlay.default_fallback else overlay.rationale,
        rule="strategy.ai_risk_overlay",
        inputs={
            "multiplier": overlay.risk_multiplier,
            "blocked_symbols": list(overlay.no_new_entry),
            "rationale": overlay.rationale,
            "sources": list(overlay.sources),
            "confidence": overlay.confidence,
            "expires": overlay.expires,
            "default_fallback": overlay.default_fallback,
        },
        outcome="default" if overlay.default_fallback else "applied",
    )

    shadow = result.plan.shadow_no_overlay
    if shadow is None:
        return
    payload = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "session": result.session_date.isoformat(),
        "actor": "RiskOfficer",
        "action": "shadow_no_overlay",
        "symbol": None,
        "rule": "strategy.ai_risk_overlay.shadow",
        "reason": "counterfactual plan with multiplier 1.0 and no blocked entries; never executed",
        "outcome": "shadow_only",
        "inputs": {"plan": shadow.as_dict()},
    }
    session.journal._append(session.journal.dir / "shadow_no_overlay.jsonl", payload)


def market_closed_reason(cfg, today: date) -> str | None:
    """Why there is nothing to do today, when the exchange is shut.

    A weekday cron fires on Thanksgiving. Without this the live path would fetch the previous
    session's closes, treat them as today's, and plan orders against a closed market. The
    dates come from config because the calendar is a fact about the competition window, not
    something to infer from stale bars.
    """
    closed = {date.fromisoformat(str(d)) for d in cfg.get("competition_rules.market_closed_dates", [])}
    if today in closed:
        return f"{today} is a market holiday (competition_rules.market_closed_dates): nothing to do"
    return None


def _broker(name: str, cfg, bars: dict, as_of: date):
    if name == "mock":
        broker = MockBroker(cfg=cfg, cash=float(cfg.get("account.starting_nav_usd")))
        broker.set_bars(bars)
        stamp = datetime.combine(as_of, time(SESSION_HOUR_ET), tzinfo=ET)
        broker.set_quotes({s: series[-1].close for s, series in bars.items()}, ts=stamp)
        return broker
    if name == "moomoo":
        # Tool names come from agent_config/mcp_tools.json, which records what
        # `tools/list` actually returned for https://mcp.moomoo.com/mcp.
        from broker.moomoo_mcp import MoomooMcpBroker
        from broker.moomoo_mcp_client import MoomooMcpClient

        client = MoomooMcpClient.from_config(cfg)
        return MoomooMcpBroker.from_config(cfg, client)
    raise SystemExit(f"unknown broker {name!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one paper session")
    parser.add_argument("--as-of", default=None, help="YYYY-MM-DD (default: last cached session)")
    parser.add_argument("--broker", default="mock", choices=("mock", "moomoo"))
    parser.add_argument("--cache-dir", default=None)
    parser.add_argument("--no-dry-run", action="store_true", help="actually place approved orders")
    parser.add_argument(
        "--rehearsal",
        action="store_true",
        help="run against account.rehearsal_account_id, in its own logs/state (never the competition record)",
    )
    parser.add_argument("--json", default=None, help="write the session result to this path")
    args = parser.parse_args(argv)
    # MOOMOO_TOKEN_JSON is the Vault grant of a QCA session. There only tools.run_cloud_session may trade: it
    # holds the store lock and saves a refreshed grant back to the Vault. This laptop command would trade on
    # the clone's stale state and could leave every later run an outdated grant (24 Nov 14:00 ET: a
    # coordinator ran it instead of its deployment's command).
    if os.environ.get("MOOMOO_TOKEN_JSON"):
        print("! BLOCKED: tools.run_session is the laptop command. In a QCA session run "
              "`python3 -m tools.run_cloud_session --restore-only .`, then delegate the deployment's "
              "`python3 -m tools.run_cloud_session --deployment-id <id> --mirror . --execute`", file=sys.stderr)
        return 2

    cfg = settings.get()
    rehearsal_label = apply_rehearsal_scope(cfg, args.broker) if args.rehearsal else ""
    if args.broker == "moomoo" and args.as_of:
        print(
            "! --as-of is a mock-only flag: a live broker session always runs at the current time",
            file=sys.stderr,
        )
        return 2

    # Every refusal that only needs the config happens before a broker exists, so a
    # mistaken flag never reaches the network, the token file or the account.
    refusal = placement_refusal(
        cfg, broker=args.broker, rehearsal=args.rehearsal, no_dry_run=args.no_dry_run
    )
    if refusal:
        print(f"! {refusal}", file=sys.stderr)
        return 2

    cache_dir = Path(args.cache_dir or cfg.get("backtest.data_dir"))
    bench = cfg.universe["benchmark"]
    bars: dict = {}
    if args.broker == "mock":
        as_of = date.fromisoformat(args.as_of) if args.as_of else _cached_last_session(cache_dir)
        if as_of is None:
            print("no cached bars; run `python -m backtest.run --offline` first", file=sys.stderr)
            return 2
        bars = _load_bars(cfg, as_of, cache_dir)
        missing = [s for s in cfg.trading_symbols if s not in bars]
        if missing:
            print(f"! no cached bars for {missing}", file=sys.stderr)
        if bench not in bars:
            print("no benchmark bars; cannot run", file=sys.stderr)
            return 2
        # Rehearsal clock: the cached session at 10:00 ET, aware, matching the quote stamp.
        now_et = datetime.combine(as_of, time(SESSION_HOUR_ET), tzinfo=ET)
    else:
        now_et = datetime.now(ET)

    if args.broker != "mock":
        closed = market_closed_reason(cfg, now_et.date())
        if closed:
            print(f"✓ {closed}")
            return 0
        missing = missing_account_id(cfg)
        if missing:
            print(f"! {missing}")
            return 2

    broker = _broker(args.broker, cfg, bars, now_et.date())
    if args.broker == "moomoo":
        # The benchmark series is one symbol and the transport caches it, so the session
        # reuses this fetch; it exists only to label the regime line truthfully.
        bars = broker.daily_bars([bench], LOOKBACK_SESSIONS)

    session = Session(cfg, broker, now_et=now_et, dry_run=not args.no_dry_run)
    result = session.run()
    record_overlay_outputs(session, result)

    payload = result.as_dict()
    payload["source"] = "dry_run" if not args.no_dry_run else "live"
    payload["broker"] = args.broker
    payload["scope"] = "rehearsal" if args.rehearsal else "competition"
    payload["bars_per_symbol"] = {s: len(series) for s, series in sorted(bars.items())}
    payload["benchmark_trend"] = _benchmark_trend(cfg, bars)
    if args.rehearsal:
        payload["notes"].insert(
            0,
            f"rehearsal scope: {rehearsal_label} ({cfg.get('account.rehearsal_account_id')}), "
            f"logs in {cfg.get('paths.log_dir')}; not a competition result",
        )
    if args.broker == "moomoo":
        payload["notes"].append("live: only the benchmark series is listed under bars_per_symbol")
    text = json.dumps(payload, indent=2, default=str)
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(text + "\n", encoding="utf-8")

    _print_summary(payload)
    return 0


def _benchmark_trend(cfg, bars: dict) -> str:
    bench = cfg.universe["benchmark"]
    closes = [b.close for b in bars.get(bench, [])]
    window = int(cfg.get("strategy.regime.sma_window"))
    if len(closes) < window:
        return "unknown"
    average = ind.sma(closes, window)
    if average is None:
        return "unknown"
    return "risk_on" if closes[-1] > average > 0 else "risk_off"


def _print_summary(payload: dict) -> None:
    plan = payload["plan"]
    gate = payload["gate"]
    monitor = payload.get("monitor") or {}
    print()
    print(f"session {payload['session']}  mode={payload['mode']}  dry_run={payload['dry_run']}  broker={payload['broker']}")
    print(f"regime {payload['benchmark_trend']}  gross_cap={monitor.get('gross_cap')}  halt={monitor.get('halt')}  kill={monitor.get('kill')}")
    print(f"orders planned {len(plan['orders'])}  approved {gate['approved']}  vetoed {len(gate['vetoes'])}")
    for order in plan["orders"][:10]:
        print(f"  {order['side']:<4} {order['symbol']:<5} {order['qty']:>6} @ {order['limit_price']:>9.2f}  {order['sleeve']}/{order['intent']}")
    if gate["vetoes"]:
        for veto in gate["vetoes"]:
            print(f"  veto {veto['symbol']} {veto['checks']}")
    plans = [c for c in gate.get("plan_checks") or []]
    failed = [c for c in plans if not c.get("passed", True)]
    print(f"plan checks {len(plans) - len(failed)}/{len(plans)} passed")
    for note in payload["notes"]:
        print(f"  note: {note}")
    print()


if __name__ == "__main__":
    raise SystemExit(main())
