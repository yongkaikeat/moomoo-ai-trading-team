"""Backtest runner and report writer.

Runs four variants, all on identical data:

  A  core strategy, no hedge sleeve           (5 bps per side)
  B  core strategy + hedge sleeve             (5 bps per side)  <- gate candidate
  C  core strategy + hedge sleeve             (handbook fee schedule)
  D  core + sleeve + live risk overlay        (5 bps per side)

The gate is evaluated on B. C shows what the handbook's actual fee schedule does to
turnover, and D shows how much the live-only risk ladder would truncate the curve.

Usage:
    python -m backtest.run --start 2019-01-01
"""

from __future__ import annotations

import argparse
import copy
import json
import statistics
from datetime import date
from pathlib import Path

import settings
from backtest import data as data_mod
from backtest import engine as bt_engine
from backtest import metrics as metrics_mod
from strategy import indicators as ind


def _parse_day(value: str) -> date:
    return date.fromisoformat(value)


def run_variants(
    cfg,
    bars: dict,
    start: date,
    end: date,
    strategy_name: str | None = None,
) -> dict[str, bt_engine.BacktestResult]:
    if strategy_name is not None:
        cfg = copy.deepcopy(cfg)
        cfg.raw["strategy"]["name"] = strategy_name
    variants: dict[str, bt_engine.BacktestResult] = {}
    plan = {
        "A": bt_engine.BacktestSettings(start, end, 5.0, with_sleeve=False),
        "B": bt_engine.BacktestSettings(start, end, 5.0, with_sleeve=True),
        "C": bt_engine.BacktestSettings(start, end, 5.0, with_sleeve=True, fee_model="handbook"),
        "D": bt_engine.BacktestSettings(start, end, 5.0, with_sleeve=True, risk_overlay=True),
    }
    for key, spec in plan.items():
        print(f"  running variant {key} ({'sleeve' if spec.with_sleeve else 'no sleeve'}, "
              f"{spec.fee_model}, overlay={spec.risk_overlay}) ...", flush=True)
        variants[key] = bt_engine.run(cfg, bars, spec)
    return variants


def run_research_variants(
    cfg,
    bars: dict,
    start: date,
    end: date,
) -> dict[str, bt_engine.BacktestResult]:
    """Run the pre-registered v1/v2 comparison with impact and handbook fees."""
    results: dict[str, bt_engine.BacktestResult] = {}
    settings = bt_engine.BacktestSettings(start, end, 5.0, with_sleeve=True, fee_model="handbook")
    for strategy_name in ("momentum", "reversal"):
        local = copy.deepcopy(cfg)
        local.raw["strategy"]["name"] = strategy_name
        results[strategy_name] = bt_engine.run(local, bars, settings)
    return results


def signal_information_coefficient(
    cfg,
    bars: dict,
    start: date,
    end: date,
    strategy_name: str,
    horizon: int = 20,
    step: int = 20,
) -> float:
    """Pooled score/forward-return correlation on periodic cross sections.

    A member is excluded for a calendar year if it has no bar on that year's first
    benchmark session. The 260-session history floor keeps this comparable to the
    pre-registered IC table in ``reports/DIAGNOSIS.md``.
    """
    if strategy_name not in {"momentum", "reversal"}:
        raise ValueError(f"unknown strategy name: {strategy_name}")
    benchmark = cfg.universe["benchmark"]
    calendar = [bar.day for bar in bars[benchmark] if start <= bar.day <= end]
    first_session_by_year: dict[int, date] = {}
    for day in calendar:
        first_session_by_year.setdefault(day.year, day)
    indexes = {
        symbol: {bar.day: index + 1 for index, bar in enumerate(symbol_bars)}
        for symbol, symbol_bars in bars.items()
    }
    ranking = [symbol for symbol in cfg.universe["ranking"] if bars.get(symbol)]
    scores: list[float] = []
    forward_returns: list[float] = []

    for day in calendar[::step]:
        first_session = first_session_by_year[day.year]
        active = [symbol for symbol in ranking if first_session in indexes[symbol]]
        table: dict[str, float] = {}
        forward: dict[str, float] = {}
        for symbol in active:
            index = indexes[symbol].get(day)
            if not index or index < 260 or index + horizon > len(bars[symbol]):
                table = {}
                break
            closes = [bar.close for bar in bars[symbol][:index]]
            ret5 = ind.total_return(closes, 5)
            ret20 = ind.total_return(closes, 20)
            ret60 = ind.total_return(closes, 60)
            vol20 = ind.realised_volatility(closes, 20)
            if None in (ret5, ret20, ret60, vol20) or not vol20 or vol20 <= 0:
                table = {}
                break
            table[symbol] = (
                -ret5
                if strategy_name == "reversal"
                else (ret20 / vol20 + ret60 / vol20) / 2
            )
            forward[symbol] = (
                bars[symbol][index + horizon - 1].close / bars[symbol][index - 1].close - 1.0
            )
        if not table or len(forward) != len(active):
            continue
        for symbol in active:
            scores.append(table[symbol])
            forward_returns.append(forward[symbol])

    if len(scores) < 3:
        return 0.0
    mean_score = statistics.fmean(scores)
    mean_forward = statistics.fmean(forward_returns)
    covariance = sum(
        (score - mean_score) * (forward - mean_forward)
        for score, forward in zip(scores, forward_returns)
    )
    score_scale = sum((score - mean_score) ** 2 for score in scores) ** 0.5
    forward_scale = sum((forward - mean_forward) ** 2 for forward in forward_returns) ** 0.5
    return covariance / (score_scale * forward_scale) if score_scale and forward_scale else 0.0


def gate_verdict(cfg, result: bt_engine.BacktestResult) -> tuple[bool, list[str]]:
    min_sharpe = float(cfg.get("backtest.gate.min_sharpe"))
    max_dd = float(cfg.get("backtest.gate.max_drawdown"))
    reasons: list[str] = []
    m = result.metrics
    if m is None:
        return False, ["no metrics produced"]
    if m.sharpe < min_sharpe:
        reasons.append(f"Sharpe {m.sharpe:.2f} < {min_sharpe:.2f}")
    if abs(m.max_drawdown) > max_dd:
        reasons.append(f"max drawdown {m.max_drawdown:.2%} exceeds {max_dd:.0%}")
    return (not reasons), reasons


def _equity_csv(path: Path, variants: dict[str, bt_engine.BacktestResult]) -> None:
    base = variants["B"]
    rows = ["date,variant_a_nav,variant_b_nav,variant_d_nav,benchmark_nav"]
    bench = {d.isoformat(): v for d, v in zip(base.days, base.benchmark_equity or [])}
    for i, day in enumerate(base.days):
        a = variants["A"].equity[i] if i < len(variants["A"].equity) else ""
        b = base.equity[i] if i < len(base.equity) else ""
        d = variants["D"].equity[i] if i < len(variants["D"].equity) else ""
        rows.append(f"{day.isoformat()},{a},{b},{d},{bench.get(day.isoformat(), '')}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def write_report(
    path: Path,
    cfg,
    variants: dict[str, bt_engine.BacktestResult],
    verdict: tuple[bool, list[str]],
    data_note: str,
) -> str:
    labels = {
        "A": "Core, no hedge sleeve",
        "B": "Core + hedge sleeve (gate candidate)",
        "C": "Core + sleeve, handbook fees",
        "D": "Core + sleeve + live risk overlay",
    }
    b = variants["B"]
    passed, reasons = verdict
    m_b = b.metrics
    bench = b.benchmark

    sleeve_effect = ""
    if variants["A"].metrics and m_b:
        d_sharpe = m_b.sharpe - variants["A"].metrics.sharpe
        d_dd = abs(m_b.max_drawdown) - abs(variants["A"].metrics.max_drawdown)
        sleeve_effect = (
            f"Adding the sleeve changed Sharpe by {d_sharpe:+.2f} and max drawdown by {d_dd:+.2%}. "
            + (
                "It makes the strategy worse on at least one of those measures, which per the brief "
                "must be raised before the sleeve is kept."
                if d_sharpe < 0 or d_dd > 0
                else "It does not make either measure worse."
            )
        )

    lines = [
        "# Backtest report",
        "",
        f"- Window: **{b.settings.start} to {b.settings.end}** ({len(b.days)} sessions)",
        f"- Data: {data_note}",
        "- Execution model: signal at the close, fill at the next open, whole shares. "
        "Variant B charges 5 bps per side as price impact, applied once to the fill price. "
        "Variant C adds the handbook platform fee ($0.99 per order plus $0.000166 per share sold, "
        "capped at $8.30) on top of the same impact.",
        "- Stops: 2.5 x ATR(14) trailing, checked against the session low and the open (gap-downs fill at the open).",
        "",
        "## Gate",
        "",
        f"Gate thresholds: Sharpe >= {float(cfg.get('backtest.gate.min_sharpe')):.2f}, "
        f"max drawdown <= {float(cfg.get('backtest.gate.max_drawdown')):.0%}, evaluated on variant B.",
        "",
        f"**Verdict: {'PASS' if passed else 'FAIL'}**" + ("" if passed else " — " + "; ".join(reasons)),
        "",
        "## Results",
        "",
        "| Variant | Total | CAGR | Vol | Sharpe | Sortino | MaxDD | Calmar | Turnover |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for key in ("A", "B", "C", "D"):
        result = variants[key]
        if result.metrics:
            lines.append(f"| {key}. {labels[key]} {result.metrics.row()}")
    if bench:
        lines.append(f"| SPY buy & hold {bench.row()}")
    lines.append("")
    if m_b:
        lines.append(
            f"Variant B total return {m_b.total_return:.1%}, {m_b.sessions} sessions, "
            f"hit rate {m_b.hit_rate:.1%}, worst day {m_b.worst_day:.2%}, best day {m_b.best_day:.2%}."
        )
    lines.append("")
    lines.append("## Hedge sleeve")
    lines.append("")
    lines.append(sleeve_effect or "Sleeve comparison unavailable.")
    lines.append("")
    lines.append(
        f"Sleeve realised P&L: USD {b.sleeve_realized:,.0f}. Stop-outs: {b.stop_outs}. "
        f"Entry blocks: {sum(1 for e in b.events if e['event'] == 'entries_blocked')}. "
        f"Correlation caps: {sum(1 for e in b.events if e['event'] == 'correlation_cap')}."
    )
    lines.append("")
    lines.append("## Caveats")
    lines.append("")
    for note in b.notes:
        lines.append(f"- {note}")
    lines.append(
        "- Backtest fills assume the entire order fills at the open; the handbook's 20x volume "
        "matching rule and partial fills are not modelled. Live partials are handled in execution."
    )
    lines.append(
        "- The window is 2019-2026, which includes two regime breaks. Results after 2026-11-16 "
        "are out of sample with respect to the competition window."
    )
    lines.append(
        "- Where the gate fails, `reports/DIAGNOSIS.md` decomposes the result into cost, "
        "stop churn and signal information coefficient, one setting at a time."
    )
    lines.append("")
    lines.append("## Trades")
    lines.append("")
    lines.append(f"{len(b.trades)} trades in variant B, USD {b.traded_notional:,.0f} notional.")
    lines.append("")
    text = "\n".join(lines)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the ETF strategy backtest")
    parser.add_argument("--start", default=None, help="YYYY-MM-DD (default: config backtest.start_date)")
    parser.add_argument("--end", default=None, help="YYYY-MM-DD (default: today)")
    parser.add_argument("--cache-dir", default=None)
    parser.add_argument("--refresh", action="store_true", help="re-download and overwrite the cache")
    parser.add_argument("--offline", action="store_true", help="use the CSV cache only")
    parser.add_argument(
        "--strategy",
        choices=("momentum", "reversal"),
        default=None,
        help="signal family (default: strategy.name from config)",
    )
    parser.add_argument("--report", default="reports/BACKTEST.md")
    parser.add_argument("--equity-csv", default="logs/backtest_equity.csv")
    parser.add_argument("--json", default="logs/backtest_summary.json")
    args = parser.parse_args(argv)

    cfg = settings.get()
    start = _parse_day(args.start) if args.start else _parse_day(str(cfg.get("backtest.start_date")))
    end = _parse_day(args.end) if args.end else date.today()
    cache_dir = args.cache_dir or cfg.get("backtest.data_dir")

    # Enough history before `start` for the 100-day SMA and 60-day covariance.
    warmup_start = date(start.year - 1, start.month, 1)
    print(f"loading {len(cfg.trading_symbols)} symbols {warmup_start} -> {end} ...")
    bars = data_mod.load_universe(
        cfg.trading_symbols, warmup_start, end, cache_dir=cache_dir, refresh=args.refresh, offline=args.offline
    )
    missing = [s for s in cfg.trading_symbols if not bars.get(s)]
    if missing:
        print(f"! missing data for {missing}: those symbols are excluded from the backtest")
    if not bars.get(cfg.universe["benchmark"]):
        print("! no benchmark data, cannot run")
        return 2

    variants = run_variants(cfg, bars, start, end, strategy_name=args.strategy)
    verdict = gate_verdict(cfg, variants["B"])

    data_note = (
        f"{data_mod.YAHOO_SOURCE.name} ({data_mod.YAHOO_SOURCE.note}) — backtesting only; "
        "live marks come from the Moomoo MCP, whose records prevail (handbook §11)."
    )
    text = write_report(Path(args.report), cfg, variants, verdict, data_note)
    _equity_csv(Path(args.equity_csv), variants)
    Path(args.json).parent.mkdir(parents=True, exist_ok=True)
    Path(args.json).write_text(
        json.dumps({k: v.as_dict() for k, v in variants.items()}, indent=2, default=str) + "\n",
        encoding="utf-8",
    )

    print()
    print(text.split("## Results")[0].strip())
    print()
    for key in ("A", "B", "C", "D"):
        m = variants[key].metrics
        if m:
            print(f"{key}: {m.row()}")
    if variants["B"].benchmark:
        print(f"SPY: {variants['B'].benchmark.row()}")
    print()
    print(f"report written to {args.report}")
    return 0 if verdict[0] else 1


if __name__ == "__main__":
    raise SystemExit(main())
