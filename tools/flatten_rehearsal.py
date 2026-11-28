"""Sell every long position in the rehearsal account back to cash.

There was no way to close the book: `flatten` existed only as a monitor decision and a
kill-switch action label, while the runner executes the planner's orders, and the planner
targets a book rather than flat. This closes the gap for the rehearsal scope only.

It sells what the broker reports, and nothing else: an account holding cash produces no
orders, and `O2b` refuses any sell larger than the holding. Every order goes through
`risk/gate.py` as a `CLOSE` intent, including `O4` (inside 04:00-20:00 ET, the permitted
session) and `O3` (limit only).

    python -m tools.flatten_rehearsal                 # dry run: what it would sell
    python -m tools.flatten_rehearsal --no-dry-run    # actually sell

`--rehearsal` is not optional: this tool refuses any scope but the declared rehearsal
account, so it cannot be pointed at the competition book or a live one.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import settings
from broker.moomoo_mcp import MoomooMcpBroker
from broker.moomoo_mcp_client import MoomooMcpClient
from broker.runner import Session
from tools.run_session import apply_rehearsal_scope, placement_refusal

ET = ZoneInfo("America/New_York")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sell the rehearsal account back to cash.")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument(
        "--rehearsal",
        action="store_true",
        help="required: this tool only ever acts on account.rehearsal_account_id",
    )
    parser.add_argument("--no-dry-run", action="store_true", help="place the sells")
    parser.add_argument("--json", default="", help="write the result here")
    args = parser.parse_args(argv)

    cfg = settings.load(args.config)
    if not args.rehearsal:
        print(
            "! flatten refuses to run outside --rehearsal: the competition account is closed "
            "only by a plan or by the operator",
            file=sys.stderr,
        )
        return 2

    label = apply_rehearsal_scope(cfg, "moomoo")
    refusal = placement_refusal(
        cfg, broker="moomoo", rehearsal=True, no_dry_run=args.no_dry_run
    )
    if refusal:
        print(f"! {refusal}", file=sys.stderr)
        return 2

    client = MoomooMcpClient.from_config(cfg)
    broker = MoomooMcpBroker.from_config(cfg, client)
    session = Session(cfg, broker, now_et=datetime.now(ET), dry_run=not args.no_dry_run)
    results, fills = session.flatten_positions()

    print(
        f"rehearsal scope : {label} ({cfg.get('account.rehearsal_account_id')}), "
        f"logs in {cfg.get('paths.log_dir')}"
    )
    if not results:
        print("positions       : none. Nothing to sell, no order sent.")
    for result in results:
        order = result.order
        verdict = "approved" if result.approved else f"veto {sorted(c.id for c in result.vetoes)}"
        print(
            f"  sell {order.symbol:<6} {order.qty:>6} @ {order.limit_price:>10.2f}  {verdict}"
        )
    print(f"fills           : {len(fills)}")
    for fill in fills:
        print(f"  {fill.symbol} {fill.qty} @ {fill.price:.2f}  fees {fill.fees:.2f}")

    payload = {
        "scope": "rehearsal",
        "account": label,
        "dry_run": not args.no_dry_run,
        "orders": [
            {
                "symbol": r.order.symbol,
                "qty": r.order.qty,
                "limit_price": r.order.limit_price,
                **r.as_dict(),
            }
            for r in results
        ],
        "fills": [
            {"symbol": f.symbol, "qty": f.qty, "price": f.price, "fees": f.fees} for f in fills
        ],
    }
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
