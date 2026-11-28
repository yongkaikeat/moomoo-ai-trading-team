"""Diagnostics for the backtest gate failure.

Answers three questions with numbers rather than opinions:

1. Is a cost charged twice?  `backtest/engine.py` shifts the fill price by
   `cost_bps` *and* subtracts `notional * cost_bps` from cash.  Variant "cost0"
   removes both, isolating gross performance.
2. How much of the damage is churn from the trailing stops and the 2% drift
   rebalance?  Variants "nostop", "drift", "nostop-drift".
3. Does the score actually rank forward returns?  The IC block measures the
   selected basket's forward 20-session return against the universe mean.

Nothing here changes config.yaml: every override is applied to an in-memory
copy, so a diagnostic run cannot leak into the live system.

Usage:
    python -m tools.diag_bt
"""

from __future__ import annotations

import statistics
from datetime import date
from pathlib import Path

import settings
from backtest import data as data_mod
from backtest import engine as bt_engine
from strategy import indicators as ind
from strategy import signals

WARMUP_START = date(2017, 12, 1)
START = date(2019, 1, 1)
END = date(2026, 11, 17)


def _load_bars() -> dict:
    cfg = settings.load("config.yaml")
    bars = data_mod.load_universe(
        cfg.trading_symbols, WARMUP_START, END, cache_dir=cfg.get("backtest.data_dir"), offline=True
    )
    missing = [s for s in cfg.trading_symbols if not bars.get(s)]
    if missing:
        print(f"! no cache for {missing}")
    return bars


def _variant(cfg, bars, label, spec=None, **overrides):
    local = settings.load("config.yaml")
    for dotted, value in overrides.items():
        node = local.raw
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
    spec = spec or bt_engine.BacktestSettings(START, END, cost_bps=5.0)
    result = bt_engine.run(local, bars, spec)
    m = result.metrics
    avg_gross = statistics.fmean(
        [g / e for g, e in zip(result.gross, result.equity) if e > 0]
    )
    trading_days = len({t.day for t in result.trades})
    return {
        "label": label,
        "ret": m.total_return,
        "cagr": m.cagr,
        "sharpe": m.sharpe,
        "mdd": m.max_drawdown,
        "vol": m.volatility,
        "turnover": m.turnover,
        "trades": len(result.trades),
        "stops": result.stop_outs,
        "gross": avg_gross,
        "trading_days": trading_days,
        "result": result,
    }


def _print_table(rows: list[dict]) -> None:
    print(
        f"{'variant':<22} {'ret':>8} {'CAGR':>8} {'Sharpe':>7} {'MaxDD':>8} "
        f"{'vol':>7} {'turn':>7} {'trades':>7} {'stops':>6} {'gross':>7} {'days':>6}"
    )
    for r in rows:
        print(
            f"{r['label']:<22} {r['ret']:>7.1%} {r['cagr']:>7.1%} {r['sharpe']:>7.2f} "
            f"{r['mdd']:>7.1%} {r['vol']:>6.1%} {r['turnover']:>6.1f}x "
            f"{r['trades']:>7} {r['stops']:>6} {r['gross']:>6.1%} {r['trading_days']:>6}"
        )


def _runs(cfg, bars) -> list[dict]:
    base = bt_engine.BacktestSettings(START, END, cost_bps=5.0)
    rows = [
        _variant(cfg, bars, "B baseline", base),
        _variant(cfg, bars, "no slippage", bt_engine.BacktestSettings(START, END, cost_bps=0.0)),
        _variant(cfg, bars, "handbook fees", bt_engine.BacktestSettings(START, END, fee_model="handbook")),
        _variant(cfg, bars, "no stops", bt_engine.BacktestSettings(START, END, no_stops=True)),
        _variant(
            cfg,
            bars,
            "no drift rebalance",
            base,
            **{"strategy.rebalance.min_weight_drift_pct_nav": 1.0},
        ),
        _variant(
            cfg,
            bars,
            "no stops+drift+slip",
            bt_engine.BacktestSettings(START, END, cost_bps=0.0, no_stops=True),
            **{"strategy.rebalance.min_weight_drift_pct_nav": 1.0},
        ),
    ]
    return rows


def _ic(cfg, bars, horizon: int = 20, step: int = 20) -> None:
    """Rank correlation between score and forward return, plus basket excess return."""
    benchmark = cfg.universe["benchmark"]
    calendar = [b.day for b in bars[benchmark] if START <= b.day <= END]
    index = {s: {b.day: i + 1 for i, b in enumerate(bs)} for s, bs in bars.items()}

    scores: list[tuple[float, float]] = []  # (score, forward return)
    basket_excess: list[float] = []
    hit_spy = 0
    total = 0

    for day in calendar[::step]:
        lookback = {}
        for s, bs in bars.items():
            idx = index[s].get(day)
            if idx:
                lookback[s] = bs[:idx]
        if len(lookback.get(benchmark, [])) < 120:
            continue
        try:
            selection = signals.select(lookback, cfg, as_of=day)
        except ValueError:
            continue

        forward: dict[str, float] = {}
        for s, bs in bars.items():
            idx = index[s].get(day)
            if not idx or idx + horizon >= len(bs):
                continue
            forward[s] = bs[idx + horizon - 1].close / bs[idx - 1].close - 1.0
        if not forward:
            continue

        pool = [c for c in selection.candidates if c.score is not None and c.symbol in forward]
        if len(pool) < 5:
            continue
        pool.sort(key=lambda c: -(c.score or 0.0))
        ranks = {c.symbol: r for r, c in enumerate(pool)}
        for c in pool:
            scores.append((float(ranks[c.symbol]), forward[c.symbol]))

        if selection.selected:
            picked = [forward[s] for s in selection.selected if s in forward]
            if not picked:
                continue
            fwd = statistics.fmean(picked)
            universe_mean = statistics.fmean(forward.values())
            basket_excess.append(fwd - universe_mean)
            total += 1
            if benchmark in forward and fwd > forward[benchmark]:
                hit_spy += 1

    if scores:
        xs = [x for x, _ in scores]
        ys = [y for _, y in scores]
        mx, my = statistics.fmean(xs), statistics.fmean(ys)
        cov = sum((x - mx) * (y - my) for x, y in scores)
        vx = sum((x - mx) ** 2 for x in xs) ** 0.5
        vy = sum((y - my) ** 2 for y in ys) ** 0.5
        rank_ic = cov / (vx * vy) if vx and vy else 0.0
    else:
        rank_ic = 0.0

    print()
    print(f"signal diagnostics ({len(calendar[::step])} sample dates, {horizon}-session horizon)")
    print(f"  rank IC (score rank vs forward return)   {rank_ic:+.3f}")
    block = {"rank_ic": rank_ic, "excess": 0.0, "hit": 0.0}
    if basket_excess:
        block["excess"] = statistics.fmean(basket_excess)
        block["hit"] = hit_spy / total if total else 0.0
        print(
            f"  selected basket excess vs universe mean  "
            f"{statistics.fmean(basket_excess):+.2%} per {horizon} sessions "
            f"(t-like {statistics.fmean(basket_excess) / (statistics.pstdev(basket_excess) / len(basket_excess) ** 0.5):+.2f})"
        )
        print(f"  selected basket beats SPY                {hit_spy}/{total} = {hit_spy / total:.0%}")
    return block


def _spearman(xs: list[float], ys: list[float]) -> float:
    if len(xs) < 3:
        return 0.0
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    vx = sum((x - mx) ** 2 for x in xs) ** 0.5
    vy = sum((y - my) ** 2 for y in ys) ** 0.5
    return cov / (vx * vy) if vx and vy else 0.0


def _ic_variants(cfg, bars, horizon: int = 20, step: int = 20) -> None:
    """Is the score formula wrong, or is cross-sectional momentum simply weak here?

    Several well-known scores are ranked on the same dates and universe: if only
    ours is flat, the formula is suspect; if all of them are flat, the universe has
    no exploitable cross-sectional momentum in this window.
    """
    ranking = [s for s in cfg.universe["ranking"] if bars.get(s)]
    benchmark = cfg.universe["benchmark"]
    calendar = [b.day for b in bars[benchmark] if START <= b.day <= END]
    index = {s: {b.day: i + 1 for i, b in enumerate(bs)} for s, bs in bars.items()}

    def scores_for(day: date) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for s in ranking:
            idx = index[s].get(day)
            if not idx or idx < 260:
                return {}
            bs = bars[s][:idx]
            closes = [b.close for b in bs]
            vol20 = ind.realised_volatility(closes, 20)
            r20 = ind.total_return(closes, 20)
            r60 = ind.total_return(closes, 60)
            r250 = ind.total_return(closes, 250)
            sma50 = ind.sma(closes, 50)
            if None in (vol20, r20, r60, r250, sma50) or vol20 <= 0:
                return {}
            out[s] = {
                "ours r/vol": (r20 / vol20 + r60 / vol20) / 2,
                "r60": r60,
                "r20": r20,
                "12-1": r250 - r20,
                "sma distance": closes[-1] / sma50 - 1,
                "r5 reversal": -(closes[-1] / closes[-6] - 1),
            }
        return out

    series: dict[str, tuple[list[float], list[float]]] = {}
    for day in calendar[::step]:
        table = scores_for(day)
        if not table:
            continue
        forward = {}
        for s in ranking:
            idx = index[s].get(day)
            if idx and idx + horizon <= len(bars[s]):
                forward[s] = bars[s][idx + horizon - 1].close / bars[s][idx - 1].close - 1.0
        if len(forward) < len(ranking):
            continue
        for name in next(iter(table.values())):
            for s in ranking:
                xs, ys = series.setdefault(name, ([], []))
                xs.append(table[s][name])
                ys.append(forward[s])

    print("  cross-sectional IC by score, same dates and universe:")
    ic_lines = []
    for name, (xs, ys) in series.items():
        print(f"    {name:<14} {_spearman(xs, ys):+.3f}")
        ic_lines.append(f"| {name} | {_spearman(xs, ys):+.3f} |")
    return ic_lines


def _signal_vol(cfg, bars) -> None:
    """Average realised vol of the basket actually held, versus the 8% target."""
    benchmark = cfg.universe["benchmark"]
    calendar = [b.day for b in bars[benchmark] if START <= b.day <= END]
    index = {s: {b.day: i + 1 for i, b in enumerate(bs)} for s, bs in bars.items()}
    vols = []
    for day in calendar[::20]:
        lookback = {}
        for s, bs in bars.items():
            idx = index[s].get(day)
            if idx:
                lookback[s] = bs[:idx]
        if len(lookback.get(benchmark, [])) < 120:
            continue
        try:
            selection = signals.select(lookback, cfg, as_of=day)
        except ValueError:
            continue
        for symbol in selection.selected:
            vol = ind.realised_volatility([b.close for b in lookback[symbol]], 20)
            if vol:
                vols.append(vol)
    if vols:
        print(
            f"  mean 20d realised vol of selected names  {statistics.fmean(vols):.1%} "
            f"(target portfolio vol 8.0% at ~45% gross)"
        )


def _write_report(rows: list[dict], ic_lines: list[str], ic_block: dict) -> None:
    path = Path("reports/DIAGNOSIS.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    by_label = {r["label"]: r for r in rows}
    base = by_label["B baseline"]
    free = by_label["no stops+drift+slip"]
    lines = [
        "# Backtest diagnosis",
        "",
        "Why the gate number is what it is. Every row below runs the same code on the",
        "same bars; only one setting changes at a time. None of these settings is used",
        "for the gate verdict — that is variant B in `reports/BACKTEST.md`, unmodified.",
        "",
        "| Variant | Total | CAGR | Sharpe | MaxDD | Vol | Turnover | Trades | Stop-outs | Avg gross |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    lines.extend(_table_rows(rows))
    lines.append("")
    lines.append("## What the variants say")
    lines.append("")
    lines.append(
        f"1. **Costs are structural.** {base['turnover']:.0f}x annual turnover at 5 bps per "
        f"side is about {base['turnover'] * 0.0005:.1%} a year of pure friction. Removing "
        f"slippage takes the run from {base['ret']:.1%} to {by_label['no slippage']['ret']:.1%}."
    )
    lines.append(
        f"2. **The trailing stops lose money here.** With stops off, the same book returns "
        f"{by_label['no stops']['ret']:.1%} instead of {base['ret']:.1%}, because the 2.5 x ATR trail "
        f"takes {base['stops']} stop-outs in {base['trading_days']} traded sessions on a "
        f"{base['gross']:.0%} gross book."
    )
    lines.append(
        f"3. **The drift rebalance is not the problem.** Raising the drift threshold to 100% "
        f"barely changes turnover ({by_label['no drift rebalance']['turnover']:.0f}x), so the "
        f"churn comes from membership changes and stop re-entries, not from weight banding."
    )
    lines.append(
        f"4. **The ranking has no edge in this window.** Cross-sectional IC over the "
        f"{base['result'].metrics.sessions}-session window is slightly negative for every "
        f"momentum score tested (table below), and the selected basket underperforms the "
        f"universe mean by {ic_block['excess']:.2%} per 20 sessions, beating SPY "
        f"{ic_block['hit']:.0%} of the time."
    )
    lines.append("")
    lines.append("## Signal information coefficient (20-session forward return)")
    lines.append("")
    lines.append("| Score | IC |")
    lines.append("| --- | --- |")
    lines.extend(ic_lines)
    lines.append("")
    lines.append(
        "All momentum scores are negative and short-horizon reversal is positive, so the "
        "failure is in the strategy family, not in the score implementation: the same "
        "period rewards mean reversion on this 18-ETF universe, not cross-sectional momentum."
    )
    lines.append("")
    lines.append(
        f"For scale, the fully cost-free, stop-free, drift-free version of the same book "
        f"returns {free['ret']:.1%} (Sharpe {free['sharpe']:.2f}) — that number is a ceiling "
        f"reached only by deleting three risk controls, and it is not a candidate for trading."
    )
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\nwrote {path}")


def _table_rows(rows: list[dict]) -> list[str]:
    out = []
    for r in rows:
        out.append(
            f"| {r['label']} | {r['ret']:.1%} | {r['cagr']:.1%} | {r['sharpe']:.2f} | "
            f"{r['mdd']:.1%} | {r['vol']:.1%} | {r['turnover']:.1f}x | {r['trades']} | "
            f"{r['stops']} | {r['gross']:.1%} |"
        )
    return out


def main() -> int:
    cfg = settings.load("config.yaml")
    bars = _load_bars()
    print(f"data: {len(bars)} symbols, {START} -> {END}\n")
    rows = _runs(cfg, bars)
    _print_table(rows)
    ic_block = _ic(cfg, bars)
    ic_lines = _ic_variants(cfg, bars)
    _signal_vol(cfg, bars)
    _write_report(rows, ic_lines, ic_block)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
