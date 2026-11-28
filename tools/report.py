"""Reports rebuilt from logs alone.

Two reports:

  PERFORMANCE.md        the whole window, from logs/equity.csv plus the decision log
  session-<date>.md     one session: what was planned, what the gate did, why

Nothing here reads the network or guesses a number. If a log is missing, the
section says so instead of printing a zero.

Usage:
    python -m tools.report
    python -m tools.report --session 2026-11-16
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

import settings
from risk.journal import Journal


COMPETITION_START = "2026-11-17"


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _rows(journal: Journal) -> list[dict]:
    rows = [
        r
        for r in journal.read_equity()
        if r.get("session") and str(r["session"]) >= COMPETITION_START
    ]
    rows.sort(key=lambda r: (r["session"], r.get("ts", "")))
    return rows


def _daily_nav(rows: list[dict]) -> list[tuple[str, float]]:
    """One NAV per session (the last write of the day wins)."""
    last: dict[str, float] = {}
    for row in rows:
        last[row["session"]] = _num(row.get("nav"))
    return sorted(last.items())


def _drawdowns(series: list[tuple[str, float]]) -> tuple[float, str | None]:
    peak = float("-inf")
    worst, when = 0.0, None
    for session, nav in series:
        peak = max(peak, nav)
        if peak > 0:
            dd = nav / peak - 1.0
            if dd < worst:
                worst, when = dd, session
    return worst, when


def _weekly(series: list[tuple[str, float]]) -> list[dict]:
    """Friday-marked returns (handbook §10: weekly return basis is Friday 22:00 ET)."""
    by_week: dict[tuple[int, int], tuple[str, float]] = {}
    for session, nav in series:
        day = date.fromisoformat(session)
        key = day.isocalendar()[:2]
        by_week[key] = (session, nav)
    out: list[dict] = []
    previous = None
    for key in sorted(by_week):
        session, nav = by_week[key]
        ret = (nav / previous - 1.0) if previous else 0.0
        out.append({"week_end": session, "nav": nav, "return": ret})
        previous = nav
    return out


def _gate_block(path: Path) -> list[str]:
    if not path.exists():
        return ["No backtest summary on disk; run `python -m backtest.run --offline`."]
    summary = json.loads(path.read_text(encoding="utf-8"))
    base = (summary.get("B") or {}).get("metrics") or {}
    if not base:
        return ["Backtest summary has no variant B metrics."]
    return [
        f"- Backtest window: {base['start']} to {base['end']} ({base['sessions']} sessions)",
        f"- Sharpe **{base['sharpe']:.2f}** (gate needs 0.70), max drawdown "
        f"**{base['max_drawdown']:.2%}** (gate allows 12%)",
        "- Full comparison, including the cost and stop decomposition: "
        "`reports/BACKTEST.md` and `reports/DIAGNOSIS.md`.",
    ]


def _archived(log_dir) -> list[Path]:
    """Rows moved out of the live logs stay on disk, but never into a headline number."""
    root = Path(log_dir) / "archive"
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir())


def _archive_block(log_dir, heading: str = "Archived, deliberately not counted") -> list[str]:
    folders = _archived(log_dir)
    if not folders:
        return []
    return [f"## {heading}", "", *[f"- `{p.as_posix()}/` — its `README.md` says why" for p in folders], ""]


def _control_block(cfg) -> list[str]:
    """With no equity rows, the reader still needs to know why none were written."""
    state = Path(cfg.get("paths.state_dir")) / "kill_state.json"
    kill = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    engaged = bool(kill.get("engaged"))
    switch = f"**engaged** — reason `{kill.get('reason') or 'unrecorded'}`" if engaged else "**clear**"
    if engaged:
        switch += "; releasing it is a human act (`docs/RUNBOOK.md` §4)"
    schedules = "**enabled**" if cfg.get("schedules.enabled") else "**disabled** (`schedules.enabled`)"
    return [
        f"- Kill switch: {switch}",
        f"- Schedules: {schedules}",
        "- Competition execution is authorised for account `5829882`; rehearsal and mock rows "
        "remain outside this report.",
        "",
    ]


def performance(cfg, journal: Journal, out: Path) -> str:
    rows = _rows(journal)
    decisions = journal.read_decisions()
    fills = journal.read_fills()
    incidents = journal.read_incidents()
    series = _daily_nav(rows)

    lines = ["# Performance report", "", f"- Generated: {datetime.now().astimezone().isoformat(timespec='seconds')}"]
    lines.append(f"- Source: `{journal.equity_path}`, `{journal.decisions_path}`, `{journal.fills_path}`")
    if "rehearsal" in Path(journal.equity_path).as_posix():
        lines.append("\n- Scope: **rehearsal** — a declared non-competition paper account. Not a competition result.")

    if not series:
        lines += [
            "",
            "## No sessions yet",
            "",
            "The logs hold no equity rows, so there is nothing to report.",
            "",
            *_control_block(cfg),
            *_archive_block(journal.dir),
            "## Backtest baseline",
            "",
            *_gate_block(Path(cfg.get("paths.log_dir")) / "backtest_summary.json"),
            "",
        ]
        text = "\n".join(lines)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        return text

    start_nav = series[0][1]
    end_nav = series[-1][1]
    worst_dd, worst_day = _drawdowns(series)
    graded = [r for r in rows if r.get("day_pnl_pct") not in (None, "")]
    best = max(graded, key=lambda r: _num(r.get("day_pnl_pct")))
    worst = min(graded, key=lambda r: _num(r.get("day_pnl_pct")))
    gross = [_num(r.get("gross_pct")) for r in rows]

    lines += [
        "",
        "## Current controls",
        "",
        *_control_block(cfg),
        "## Competition window",
        "",
        f"- Window start: **{COMPETITION_START}**",
        f"- Sessions: **{len(series)}** ({series[0][0]} to {series[-1][0]})",
        f"- NAV: **{start_nav:,.2f}** to **{end_nav:,.2f}** ({end_nav / start_nav - 1:+.2%})",
        f"- Max drawdown: **{worst_dd:.2%}**" + (f" (trough {worst_day})" if worst_day else ""),
        f"- Best day: {_num(best.get('day_pnl_pct')):+.2%} on {best['session']}; "
        f"worst day: {_num(worst.get('day_pnl_pct')):+.2%} on {worst['session']}",
        f"- Average gross exposure: {sum(gross) / len(gross):.1%}; "
        f"halted equity writes: {sum(1 for r in rows if str(r.get('halted')) == 'True')}; "
        f"historical equity writes with kill engaged: {sum(1 for r in rows if str(r.get('kill')) == 'True')}",
        "",
        "## Weekly returns",
        "",
        "Friday marks, per handbook §10.",
        "",
        "| Week ending | NAV | Return |",
        "| --- | --- | --- |",
    ]
    for week in _weekly(series):
        lines.append(f"| {week['week_end']} | {week['nav']:,.2f} | {week['return']:+.2%} |")

    lines += ["", "## Risk activity", ""]
    if incidents:
        reasons = Counter(i.get("reason", "unspecified") for i in incidents)
        lines.append(f"{len(incidents)} incident(s):")
        lines.append("")
        for reason, count in reasons.most_common():
            lines.append(f"- {count}x {reason}")
    else:
        lines.append("No incidents logged.")
    vetoes = [d for d in decisions if d.get("action") == "gate_veto"]
    lines.append("")
    lines.append(f"Gate vetoes: **{len(vetoes)}**" + (f" ({len({d.get('symbol') for d in vetoes})} symbols)" if vetoes else ""))
    if vetoes:
        by_rule = Counter(rule for d in vetoes for rule in str(d.get("reason", "")).split(", ") if rule)
        for rule, count in by_rule.most_common(10):
            lines.append(f"- {rule}: {count}")

    lines += ["", "## Decisions by rule", ""]
    if decisions:
        lines += ["| Rule | Count | Approved | Vetoed |", "| --- | --- | --- | --- |"]
        grouped: dict[str, Counter] = defaultdict(Counter)
        for d in decisions:
            # Plan checks journal `pass`/`fail`; count them with the gate's vocabulary so one
            # table answers "what did the system allow, and what did it refuse".
            outcome = d.get("outcome", "info")
            outcome = {"pass": "approved", "fail": "vetoed"}.get(outcome, outcome)
            grouped[d.get("rule") or "unlabelled"][outcome] += 1
        for rule, counts in sorted(grouped.items(), key=lambda kv: -sum(kv[1].values())):
            lines.append(
                f"| {rule} | {sum(counts.values())} | {counts.get('approved', 0)} | {counts.get('vetoed', 0)} |"
            )
    else:
        lines.append("No decisions logged.")

    lines += ["", "## Fills", ""]
    if fills:
        bought = sum(1 for f in fills if f.get("side") == "buy")
        sold = len(fills) - bought
        notional = sum(_num(f.get("notional")) for f in fills)
        fees = sum(_num(f.get("fees")) for f in fills)
        lines += [
            f"- {len(fills)} fill(s): {bought} buy, {sold} sell",
            f"- Notional: USD {notional:,.2f}; fees paid: USD {fees:,.2f}",
            "",
            "| Session | Symbol | Side | Qty | Price | Notional | Sleeve |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for f in fills[-25:]:
            lines.append(
                f"| {f.get('session')} | {f.get('symbol')} | {f.get('side')} | {f.get('qty')} | "
                f"{_num(f.get('price')):,.2f} | {_num(f.get('notional')):,.2f} | {f.get('sleeve', '')} |"
            )
    else:
        lines.append("No fills logged. Every session so far has been a dry run.")

    lines += ["", "## Backtest baseline", "", *_gate_block(Path(cfg.get("paths.log_dir")) / "backtest_summary.json"), ""]
    lines += _archive_block(journal.dir, heading="Archived, not counted")
    text = "\n".join(lines)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return text


def session_report(cfg, journal: Journal, which: str, out: Path) -> str:
    decisions = [d for d in journal.read_decisions() if d.get("session") == which]
    fills = [f for f in journal.read_fills() if f.get("session") == which]
    incidents = [i for i in journal.read_incidents() if i.get("session") == which]
    equity = [r for r in journal.read_equity() if r.get("session") == which]

    lines = [f"# Session {which}", "", f"- Decisions logged: {len(decisions)}"]
    if equity:
        row = equity[-1]
        lines += [
            f"- NAV: {_num(row.get('nav')):,.2f}; cash: {_num(row.get('cash')):,.2f}; "
            f"gross: {_num(row.get('gross_pct')):.1%}",
            f"- Drawdown from peak: {_num(row.get('drawdown_pct')):.2%}; "
            f"day P&L: {_num(row.get('day_pnl_pct')):+.2%}",
            f"- Regime: {row.get('regime', 'unknown')}; hedge: {row.get('hedge', 'unknown')}; "
            f"halted: {row.get('halted')}; kill: {row.get('kill')}",
        ]
    lines.append("")

    if incidents:
        lines += ["## Incidents", ""]
        for incident in incidents:
            lines.append(f"- **{incident.get('reason')}** -> {', '.join(incident.get('actions') or [])}")
        lines.append("")

    lines += ["## Decisions", ""]
    if not decisions:
        lines += ["No decisions recorded for this session.", ""]
    else:
        lines += ["| Time | Actor | Action | Symbol | Rule | Outcome | Reason |", "| --- | --- | --- | --- | --- | --- | --- |"]
        for d in decisions:
            lines.append(
                f"| {d.get('ts', '')[11:19]} | {d.get('actor')} | {d.get('action')} | {d.get('symbol') or '-'} | "
                f"{d.get('rule') or '-'} | {d.get('outcome')} | {(d.get('reason') or '')[:80]} |"
            )
        lines.append("")

    lines += ["## Fills", ""]
    if fills:
        lines += ["| Symbol | Side | Qty | Price | Fees | Key |", "| --- | --- | --- | --- | --- | --- |"]
        for f in fills:
            lines.append(
                f"| {f.get('symbol')} | {f.get('side')} | {f.get('qty')} | {_num(f.get('price')):,.2f} | "
                f"{_num(f.get('fees')):,.4f} | {f.get('order_key')} |"
            )
    else:
        lines.append("No fills: the session was a dry run or the gate vetoed every order.")
    lines.append("")

    text = "\n".join(lines)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rebuild reports from logs")
    parser.add_argument("--session", default=None, help="YYYY-MM-DD for a single-session report")
    parser.add_argument("--log-dir", default=None)
    parser.add_argument("--state-dir", default=None, help="state dir the control block reads (default: config)")
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    cfg = settings.get()
    if args.state_dir:
        cfg.raw["paths"]["state_dir"] = args.state_dir
    journal = Journal(args.log_dir or cfg.get("paths.log_dir"))
    report_dir = Path(cfg.get("paths.report_dir"))

    if args.session:
        out = Path(args.out) if args.out else report_dir / f"session-{args.session}.md"
        text = session_report(cfg, journal, args.session, out)
    else:
        out = Path(args.out) if args.out else report_dir / "PERFORMANCE.md"
        text = performance(cfg, journal, out)
    print(text.split("\n## ")[0])
    print(f"\nwrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
