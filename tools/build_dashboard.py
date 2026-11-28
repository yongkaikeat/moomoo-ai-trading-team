"""Build dashboard/index.html from logs, state and the limit registry.

No build step and no front-end dependency: the payload is inlined as JSON so the
page works when opened straight from disk (`file://`), which is how a reviewer will
look at it. Cloud history adds one read-only API request, and only when
`QODER_ACCESS_TOKEN` is present; an offline or CI build makes no request. Competition-
window live, no-overlay and SPY series are loaded independently, and missing
files render as unavailable rather than as invented performance.

Usage:
    python -m tools.build_dashboard
    python -m tools.build_dashboard --out dashboard/index.html
    python -m tools.build_dashboard --publish   # also upload it to the public page (DASHBOARD_PUSH_TOKEN)
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import os
import re
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import settings
from risk.journal import Journal
from risk.limits import LIMITS
from strategy import hedge as hedge_mod
from tools.qca_runs import fetch_runs
from tools.qca_state import QcaApi

TEMPLATE = Path("dashboard/template.html")
SPEC = Path("agent_config/qca_spec.json")
COMPETITION_START = "2026-11-17"
MAX_POINTS = 700
NEW_YORK = ZoneInfo("America/New_York")
MAX_ROWS = 40
# The competition result is the value at the final day's regular close: "Final results will be calculated using
# regular-market closing prices on the final competition day." The runs after it are a demo (operator, 26 Nov).
CUTOFF = datetime.fromisoformat("2026-11-27T13:00:00-05:00")
CUTOFF_LABEL = "27 Nov, 13:00 New York time (02:00 on 28 Nov in Singapore)"


# Plain words for a reader who does not trade. Technical ids stay in the payload.
NAMES = {
    "SPY": "S&P 500: 500 large US companies", "QQQ": "Nasdaq 100: large tech-heavy companies",
    "IWM": "Small US companies", "DIA": "Dow Jones: 30 large US companies",
    "XLK": "US technology companies", "XLF": "US banks and finance", "XLE": "US energy companies",
    "XLV": "US health care", "XLI": "US industrial companies", "XLY": "US shops and consumer brands",
    "XLP": "US everyday goods", "XLU": "US power and water companies", "XLB": "US materials and mining",
    "XLRE": "US property companies", "XLC": "US media and telecoms",
    "TLT": "US government bonds, long term", "IEF": "US government bonds, medium term", "GLD": "Gold",
    "SGOV": "US Treasury bills (almost cash)", "SH": "Rises when the S&P 500 falls (protection)",
}
CHECK_WORDS = {
    "A1": "the account was not the paper account", "A2": "the account was not the competition account",
    "A3": "the safety switch was on, so new buys were not allowed", "A4": "trading was stopped after losses",
    "A5": "the broker's positions did not match our records", "C1": "the share price was too low",
    "C2": "the fund was too small", "E1": "one fund would be too large a part of the portfolio",
    "E2": "one fund would be too large a part of the portfolio", "E3": "the protection fund would be too large",
    "E4": "too many funds at the same time", "E5": "too many funds at the same time",
    "E6": "the portfolio would invest more than its whole value",
    "E7": "the portfolio would take too much risk after a drop", "K1": "cash would go below zero",
    "O1": "the fund is not on the allowed list", "O2": "this kind of order is not allowed",
    "O3": "only orders with a set price are allowed", "O4": "it was outside the allowed trading hours",
    "O5": "the price was out of date", "O6": "the order price was too far from the market price",
    "O7": "only whole shares can be traded", "O8": "the order was too small",
    "P3": "the plan would invest more than the portfolio's whole value",
    "P4": "the plan needed more cash than the account had", "R1": "new buys were paused by a safety rule",
    "R2": "too many order errors in a short time", "R3": "the same order had already been sent once",
}
KILL_WORDS = {
    "K_missing_bar": "price data was missing", "K_stale_quote": "prices were out of date",
    "K_ledger_mismatch": "our records did not match the broker", "K_negative_cash": "cash went below zero",
    "K_not_paper": "the account was not a paper account",
    "K_not_competition": "the account was not the competition account",
    "K_order_errors": "too many order errors", "K_kill_file": "a person turned it on",
    "K_config_flag": "the settings turned it on",
}
JOBS = {
    "pre-market": "Morning check before the market opens", "rebalance": "Daily trading run",
    "risk-monitor": "Safety check (every 30 minutes)", "close-report": "Checks at 16:00 and 16:30 (end of day)",
    "research-run": "Research after the close", "final-flatten": "Final sell-off on the last day",
}


def _trade_why(reason: str) -> str:
    share = re.search(r"(\d+(?:\.\d+)?)%", reason or "")
    size = f" ({share.group(1)}% of the portfolio)" if share else ""
    for start, words in (
        ("momentum target", "Its price trend is rising, so it is part of the plan"),
        ("hedge sleeve target", "Protection in case the stock market falls"),
        ("padding target", "Low-risk holding, so the portfolio always holds at least 3 funds"),
        ("trim to target weight", "Sold a little to bring it back to its planned size"),
    ):
        if reason.startswith(start):
            return words + size
    for start, words in (
        ("exit: no longer selected", "Sold: it no longer meets the buying rules"),
        ("flatten", "Sold everything: a safety rule, or the end of the trading window"),
        ("trailing stop hit", "Sold: the price fell too far below its recent high"),
        ("hedge exit", "Protection removed before buying funds"),
    ):
        if reason.startswith(start):
            return words
    return reason


def _blocked_orders(decisions: list[dict]) -> list[dict]:
    out = []
    for row in decisions:
        if row.get("action") != "gate_veto" or str(row.get("session") or "") < COMPETITION_START:
            continue
        failed = [c.get("check") for c in row.get("checks") or [] if c.get("passed") is False]
        failed = failed or [part.strip() for part in str(row.get("rule") or "").split(",")]
        words = sorted({CHECK_WORDS.get(c, c) for c in failed if c})
        out.append({"ts": row.get("ts"), "symbol": row.get("symbol"), "why": "; ".join(words) or "a safety rule"})
    return out[::-1][:10]


def _safety_events(decisions: list[dict]) -> list[dict]:
    out = []
    for row in decisions:
        action, reason = row.get("action"), str(row.get("reason") or "")
        if str(row.get("session") or "") < COMPETITION_START:
            continue
        if action == "kill_switch_engage":
            text = f"Safety switch turned on: {KILL_WORDS.get(reason, reason)}. Trading stopped."
        elif action == "kill_switch_reset":
            text = "A person checked the problem and turned the safety switch off."
        elif action == "order_cancel":
            text = f"{row.get('symbol') or 'An'} order cancelled: it was not filled in time."
        else:
            continue
        out.append({"ts": row.get("ts"), "text": text, "bad": action == "kill_switch_engage"})
    return out[::-1][:10]


def _advice(history: list[dict], approvals: dict | None = None) -> list[dict]:
    """The AI analyst's last advice of each day, newest day first, with that day's human decision."""
    by_day = {h["session"]: dict(h) for h in history}
    for day, decision in (approvals or {}).items():
        by_day.setdefault(day, {"session": day, "default_fallback": True})["approval"] = decision
    return [by_day[day] for day in sorted(by_day, reverse=True)][:5]


def _cloud_runs(this_run: str = "") -> dict:
    """Recent Cloud Agent runs of every deployment in the spec. Read-only; no token, no request.

    `this_run` is "<deployment id>=<status>" of the cloud run that builds this page. Its session is
    still running while it builds the page, so its row shows the run's own result instead, and its
    AI cost so far: the cost is final only after the session ends, which the next build shows.
    """
    token = os.environ.get("QODER_ACCESS_TOKEN") or os.environ.get("QCA_STATE_API_TOKEN") or ""
    if not token:
        return {"configured": False, "runs": [], "errors": []}
    mine, _, result = this_run.partition("=")
    runs, errors = [], []
    for name, dep in (_load_json(SPEC).get("deployments") or {}).items():
        panel = fetch_runs(dep["id"], token=token, limit=5)
        if panel.error:
            errors.append(f"{name}: {panel.error}")
        rows = [{**run, "job": JOBS.get(name, name)} for run in panel.runs]
        if dep["id"] == mine and result:
            own = max((r for r in rows if r.get("status") == "running"), key=lambda r: r.get("created_at") or "", default=None)
            if own:
                own.update(status=result, this_run=True)
        runs += rows
    runs.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return {"configured": True, "runs": runs[:15], "errors": errors, "credits": _credit_days(token),
            "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds")}


# The kind of job each deployment runs, for the credits panel; any other session is "Other".
KINDS = {"pre-market": "Research", "research-run": "Research", "risk-monitor": "Checks",
         "close-report": "Checks", "rebalance": "Trading", "final-flatten": "Trading"}


def _credit_days(token: str) -> dict:
    """AI credits used on each New York day since the start, by kind of job. Read-only.

    The cost of one job is the newest day's average: the first days include build and test runs
    (19 Nov: a 23.71-credit diagnosis), which are not what a job costs now. A session that is
    still running counts with its cost so far. Never fails the build.
    """
    try:
        kind_of = {d["id"]: KINDS.get(n, "Other") for n, d in (_load_json(SPEC).get("deployments") or {}).items()}
        days, jobs = {}, {}
        for s in QcaApi(token).pages("/sessions"):
            made = s.get("created_at") or ""
            day = datetime.fromisoformat(made.replace("Z", "+00:00")).astimezone(NEW_YORK).date().isoformat()
            if day < COMPETITION_START:
                continue
            used, kind = _num((s.get("usage") or {}).get("total_credits"), 0.0), kind_of.get(s.get("deployment_id"), "Other")
            row = days.setdefault(day, {"day": day, "runs": 0, "credits": 0.0, "kinds": {}})
            row["runs"] += 1
            row["credits"] += used
            row["kinds"][kind] = row["kinds"].get(kind, 0.0) + used
            jobs[day, kind] = jobs.get((day, kind), 0) + 1
        rows = [{**r, "credits": round(r["credits"], 2), "kinds": {k: round(v, 2) for k, v in r["kinds"].items()}}
                for _, r in sorted(days.items(), reverse=True)]
        newest = days[rows[0]["day"]] if rows else {"day": "", "kinds": {}}
        kinds = sorted(newest["kinds"], key=newest["kinds"].get, reverse=True)
        return {"days": rows[:10], "per_run_day": newest["day"],
                "per_run": {k: round(newest["kinds"][k] / jobs[newest["day"], k], 2) for k in kinds}}
    except Exception as exc:  # ponytail: display data only; a page without this panel is still a page
        return {"days": [], "per_run_day": "", "per_run": {}, "error": f"credits not read ({type(exc).__name__})"}


def _num(value, default: float | None = None) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _series_from_journal(rows: list[dict]) -> list[dict]:
    last: dict[str, float] = {}
    for row in rows:
        session = str(row.get("session") or "")
        nav = _num(row.get("nav"))
        if session >= COMPETITION_START and nav is not None:
            last[session] = nav
    return [{"d": day, "nav": nav, "bench": None} for day, nav in sorted(last.items())]


def _cutoff(rows: list[dict], initial_nav: float) -> dict:
    """The value at the cut-off: that day's first mark before 16:00 ET after the close, when the runner prices
    with Moomoo's last price, which is then the closing price; else the last mark before. Pending until then."""
    out = {"t": CUTOFF.isoformat(), "label": CUTOFF_LABEL, "nav": None, "mark": None, "return": None, "pnl": None}
    timed = sorted((datetime.fromisoformat(str(r["ts"])), _num(r.get("nav"))) for r in rows
                   if r.get("ts") and _num(r.get("nav")) is not None)
    if not any(t >= CUTOFF for t, _ in timed):
        return out
    closed = [x for x in timed if CUTOFF <= x[0] < CUTOFF.replace(hour=16)]
    before = [x for x in timed if x[0] < CUTOFF]
    if closed or before:
        t, nav = closed[0] if closed else before[-1]
        out.update(nav=round(nav, 2), mark=t.isoformat(), pnl=round(nav - initial_nav, 2))
        out["return"] = nav / initial_nav - 1
    return out


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    except OSError:
        return []
    return rows


def _shadow_no_overlay_series(path: Path) -> list[dict]:
    marks: list[dict] = []
    for row in _read_jsonl(path):
        inputs = row.get("inputs") if isinstance(row.get("inputs"), dict) else {}
        equity = inputs.get("equity") if isinstance(inputs.get("equity"), dict) else {}
        nav = _num(row.get("nav"))
        if nav is None:
            nav = _num(inputs.get("nav"))
        if nav is None:
            nav = _num(equity.get("nav"))
        if nav is not None:
            marks.append({"session": row.get("session"), "nav": nav})
    return _series_from_journal(marks)


def _spy_series(path: Path, initial_nav: float) -> tuple[list[dict], str]:
    if not path.exists():
        return [], "SPY cache is unavailable."
    closes: list[tuple[str, float]] = []
    try:
        with path.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                close = _num(row.get("close"))
                if row.get("date") and close is not None:
                    closes.append((str(row["date"]), close))
    except (OSError, csv.Error):
        return [], "SPY cache could not be read."
    if not closes:
        return [], "SPY cache has no usable closes."
    prior = [item for item in closes if item[0] < COMPETITION_START]
    in_window = [item for item in closes if item[0] >= COMPETITION_START]
    base = (prior[-1] if prior else (in_window[0] if in_window else closes[0]))[1]
    if not in_window:
        return [{"d": COMPETITION_START, "nav": initial_nav}], "SPY baseline only; first window close is pending."
    points = [{"d": day, "nav": initial_nav * close / base} for day, close in in_window]
    if points[0]["d"] > COMPETITION_START:
        points.insert(0, {"d": COMPETITION_START, "nav": initial_nav})
    return points, "SPY close normalized to the live starting NAV."


def _spy_timed(backfill: Path, log: Path, initial_nav: float) -> list[dict]:
    """SPY at each run, as initial_nav put into SPY at the close before the start.

    All prices are Moomoo's: `backfill` holds the 15-minute bars of the days before the runner
    logged SPY, plus the base close; `log` is the runner's own mark at each run. The backfill is
    read last, so a backfilled bar replaces a run's stale mark at the same time (before the open
    on 19 and 20 Nov the runner logged the last close).
    """
    rows: list[dict] = []
    for path in (log, backfill):
        try:
            with path.open("r", encoding="utf-8", newline="") as fh:
                rows += list(csv.DictReader(fh))
        except OSError:
            pass
    base = next((_num(r.get("base")) for r in rows if _num(r.get("base"))), None)
    if not base:
        return []
    marks = {r["ts"]: initial_nav * _num(r["price"]) / base
             for r in rows if r.get("ts", "") >= COMPETITION_START and _num(r.get("price"))}
    return [{"t": ts, "nav": nav} for ts, nav in sorted(marks.items())]


def _comparison(log_dir: Path, spy_path: Path, live: list[dict], initial_nav: float) -> dict:
    no_overlay = _shadow_no_overlay_series(log_dir / "shadow_no_overlay.jsonl")
    backfill = spy_path.parent.parent / "spy_marks.csv"  # data/spy_marks.csv, beside the backtest cache
    spy = _spy_timed(backfill, log_dir / "benchmark.csv", initial_nav)
    spy_note = "SPY at each run (Moomoo prices), as the starting amount put into SPY at the 16 Nov close."
    if not spy:
        spy, spy_note = _spy_series(spy_path, initial_nav)

    def item(key: str, label: str, points: list[dict], color: str, note: str) -> dict:
        return {
            "key": key,
            "label": label,
            "color": color,
            "points": _downsample(points),
            "status": note if points else f"{label} data not available yet.",
        }

    pnl_difference = None
    if live and no_overlay:
        live_pnl = live[-1]["nav"] - live[0]["nav"]
        shadow_pnl = no_overlay[-1]["nav"] - no_overlay[0]["nav"]
        pnl_difference = live_pnl - shadow_pnl
    return {
        "start": COMPETITION_START,
        "pnl_difference": pnl_difference,
        "series": [
            item("live", "Live book", live, "#35e0c0", "Competition-account equity marks."),
            item("no_overlay", "No-overlay book", no_overlay, "#f5c15c", "Counterfactual no-overlay equity marks."),
            item("spy", "SPY benchmark", spy, "#6aa8ff", spy_note),
        ],
    }


def _overlay_block(decisions: list[dict], pnl_difference: float | None) -> dict:
    history: list[dict] = []
    blocked: list[dict] = []
    approvals: dict[str, dict] = {}
    for row in decisions:
        if row.get("action") == "overlay_approval" and str(row.get("session") or "") >= COMPETITION_START:
            inputs = row.get("inputs") if isinstance(row.get("inputs"), dict) else {}
            approvals[row["session"]] = {"outcome": row.get("outcome"),
                                         "recommended": _num(inputs.get("recommended_multiplier")),
                                         "approved": _num(inputs.get("approved_multiplier")),
                                         "held": _num(inputs.get("held_cut_pct"), 0.0)}  # the cut in force before it
            continue
        if row.get("action") not in {"overlay", "overlay_default"}:
            continue
        if str(row.get("session") or "") < COMPETITION_START:
            continue
        inputs = row.get("inputs") if isinstance(row.get("inputs"), dict) else {}
        multiplier = _num(inputs.get("multiplier"))
        if multiplier is None:
            multiplier = _num(inputs.get("risk_multiplier"), 1.0)
        symbols = inputs.get("blocked_symbols", inputs.get("no_new_entry", []))
        symbols = symbols if isinstance(symbols, list) else []
        rationale = str(inputs.get("rationale") or row.get("reason") or "")
        entry = {
            "ts": row.get("ts"),
            "session": row.get("session"),
            "multiplier": multiplier,
            "blocked_symbols": symbols,
            "rationale": rationale,
            # The links the AI cited. They come from untrusted headlines, so only web links pass.
            "sources": [s for s in inputs.get("sources") or [] if isinstance(s, str) and re.match(r"https?://", s)][:8],
            "default_fallback": bool(inputs.get("default_fallback") or row.get("action") == "overlay_default"),
        }
        history.append(entry)
        for symbol in symbols:
            blocked.append({"session": row.get("session"), "symbol": symbol, "rationale": rationale})
    return {"history": history, "blocked": blocked, "approvals": approvals, "pnl_difference": pnl_difference}


def _series_from_backtest(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out: list[dict] = []
    with path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            nav = _num(row.get("variant_b_nav"))
            if nav is None:
                continue
            out.append({"d": row["date"], "nav": nav, "bench": _num(row.get("benchmark_nav"))})
    return out


def _downsample(series: list[dict], limit: int = MAX_POINTS) -> list[dict]:
    if len(series) <= limit:
        return series
    step = len(series) / limit
    picked = [series[int(i * step)] for i in range(limit)]
    if picked[-1] is not series[-1]:
        picked.append(series[-1])
    return picked


def _drawdown(series: list[dict]) -> tuple[float, float]:
    peak, worst = 0.0, 0.0
    for point in series:
        peak = max(peak, point["nav"])
        if peak > 0:
            worst = min(worst, point["nav"] / peak - 1.0)
    return worst, peak


def _weekly(series: list[dict], start_nav: float) -> list[dict]:
    """The last daily mark of each week; the first week is measured from the starting NAV."""
    by_week: dict[tuple[int, int], dict] = {}
    for point in series:
        day = date.fromisoformat(point["d"])
        by_week[day.isocalendar()[:2]] = point
    out: list[dict] = []
    previous = start_nav
    for key in sorted(by_week):
        point = by_week[key]
        ret = (point["nav"] / previous - 1.0) if previous else 0.0
        complete = date.fromisoformat(point["d"]).weekday() == 4
        out.append({"week_end": point["d"], "nav": round(point["nav"], 2), "return": ret, "complete": complete})
        previous = point["nav"]
    return out[-60:]


def _display(value, path: str) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, str):
        return value if len(value) <= 34 else value[:31] + "..."
    number = _num(value)
    if number is None:
        return str(value)
    lower = path.lower()
    if "usd" in lower:
        return f"${number:,.0f}"
    if "pct" in lower or "weight" in lower or "drawdown" in lower or "drift" in lower or "exposure" in lower:
        return f"{number:.2%}"
    if number == int(number) and number >= 10:
        return f"{number:,.0f}"
    return f"{number:g}"


def _limit_rows(cfg) -> list[dict]:
    rows = []
    for spec in LIMITS:
        try:
            value = cfg.get(spec.config_path)
        except Exception:
            rows.append({"id": spec.id, "name": spec.name, "source": spec.source, "display": "not set"})
            continue
        rows.append(
            {
                "id": spec.id,
                "name": spec.name,
                "source": spec.source,
                "display": _display(value, spec.config_path),
            }
        )
    return rows


def _plan_block(cfg, state_dir: Path) -> dict | None:
    saved = _load_json(state_dir / "target_weights.json")
    if not saved:
        return None
    selection = saved.get("selection") or {}
    hedge = saved.get("hedge") or {}
    chosen = set(selection.get("selected") or [])
    defensive = set(cfg.universe["defensive_eligible"])
    top_n = int(cfg.get("strategy.top_n", 4))
    candidates = []
    for candidate in selection.get("candidates") or []:
        price = _num(candidate.get("price"))
        sma50 = _num(candidate.get("sma50"))
        trend = None
        if price is not None and sma50:
            trend = ("above +%.1f%%" % ((price / sma50 - 1) * 100)) if price > sma50 else ("below %.1f%%" % ((price / sma50 - 1) * 100))
        reject = str(candidate.get("reject_reason") or "")
        if candidate.get("symbol") in chosen:
            why = "Chosen"
        elif candidate.get("eligible"):
            why = f"Good, but not in the top {top_n}"
        elif "not defensive-eligible" in reject:
            why = "Not bought while stocks are falling"
        elif "SMA" in reject:
            why = "Price is below its 50-day average"
        elif "history" in reject:
            why = "Not enough price history"
        else:
            why = "Does not meet the basic fund rules"
        candidates.append(
            {
                "symbol": candidate.get("symbol"),
                "name": NAMES.get(candidate.get("symbol"), ""),
                "why": why,
                "chosen": candidate.get("symbol") in chosen,
                "defensive": candidate.get("symbol") in defensive,
                "above_pct": (price / sma50 - 1) if price is not None and sma50 else None,
                "score": _num(candidate.get("score")),
                "vol20": _num(candidate.get("vol20")),
                "trend": trend,
                "eligible": bool(candidate.get("eligible")),
                "reject_reason": candidate.get("reject_reason") or "",
            }
        )
    candidates.sort(key=lambda c: (not c["chosen"], not c["defensive"], -(c["score"] if c["score"] is not None else -9e9)))
    regime = selection.get("regime") or {}
    return {
        "risk_on": bool(regime.get("risk_on")),
        "spy_close": _num(regime.get("close")),
        "spy_sma": _num(regime.get("sma")),
        "risk_off_cap": hedge_mod.gross_cap_risk_off(cfg),
        "risk_off_bonds_cap": float(cfg.get("strategy.regime.risk_off_defensive_gross_cap")),
        "hedge_cap": float(cfg.get("hedge_sleeve.max_weight_pct_nav")),
        "top_n": top_n,
        "regime": regime.get("label"),
        "regime_detail": regime.get("detail"),
        "hedge": (
            f"{hedge.get('symbol')} {hedge.get('weight', 0):.1%}"
            if hedge.get("active")
            else ("disabled" if hedge.get("disabled") else "off")
        ),
        "rebalanced": bool(saved.get("rebalanced")),
        "target_vol": f"{float(cfg.get('strategy.target_annual_volatility')):.0%}",
        "weights": {s: float(w) for s, w in (saved.get("desired") or {}).items()},
        "candidates": candidates[:8],
    }


def build(cfg, out: Path, this_run: str = "") -> dict:
    log_dir = Path(cfg.get("paths.log_dir"))
    state_dir = Path(cfg.get("paths.state_dir"))
    journal = Journal(log_dir)

    all_live_rows = [r for r in journal.read_equity() if r.get("session")]
    all_live_rows.sort(key=lambda r: (r["session"], r.get("ts", "")))
    live_rows = [r for r in all_live_rows if str(r["session"]) >= COMPETITION_START]
    live_series = _series_from_journal(live_rows)

    if live_series:
        source, series = "live", live_series
        source_label = "live competition logs"
        source_note = (
            f"Competition-window view from {COMPETITION_START}; built from {len(live_rows)} equity "
            f"row(s) in {log_dir / 'equity.csv'}."
        )
        if len(live_series) < 2:
            source_note += " One session is a point, not a performance curve."
    else:
        source, series = "none", []
        source_label = "competition data pending"
        source_note = f"No live equity marks on or after {COMPETITION_START}; comparison series remain pending."
    series_label, benchmark_label = "Live book", "SPY benchmark"

    drawdown, peak = _drawdown(series) if series else (0.0, 0.0)
    last = series[-1] if series else {"nav": 0.0, "d": None, "bench": None}
    first_nav = series[0]["nav"] if series else 0.0
    prev_nav = series[-2]["nav"] if len(series) > 1 else last["nav"]
    window_return = (last["nav"] / first_nav - 1.0) if first_nav else 0.0
    if live_rows and _num(live_rows[-1].get("window_return_pct")) is not None:
        window_return = _num(live_rows[-1].get("window_return_pct"))  # measured from the starting NAV
    day_pnl = (last["nav"] / prev_nav - 1.0) if prev_nav else 0.0

    risk = _load_json(state_dir / "risk_state.json")
    strategy = _load_json(state_dir / "strategy_state.json")
    kill_state = _load_json(state_dir / "kill_state.json")
    summary = _load_json(log_dir / "backtest_summary.json")
    gate_metrics = (summary.get("B") or {}).get("metrics") or {}

    latest = live_rows[-1] if live_rows else {}
    holdings = strategy.get("holdings") or {}
    live_context = source == "live"
    initial_nav = float(cfg.get("account.starting_nav_usd"))
    comparison = _comparison(
        log_dir,
        Path(cfg.get("backtest.data_dir")) / "SPY.csv",
        live_series,
        initial_nav,
    )
    decisions = journal.read_decisions()
    overlay = _overlay_block(decisions, comparison["pnl_difference"])
    target = (_load_json(state_dir / "target_weights.json").get("desired") or {}) if live_context else {}
    snapshot = {r.get("symbol"): r for r in _load_json(state_dir / "positions.json").get("positions") or []}
    marks = [{"t": r.get("ts"), "s": r.get("session"), "nav": _num(r.get("nav"))}
             for r in live_rows if _num(r.get("nav")) is not None]
    headline = {
        "session": latest.get("session") or last.get("d"),
        "sessions": len(series),
        "nav": round(last["nav"], 2),
        "window_return": window_return,
        "drawdown": _num(latest.get("drawdown_pct"), drawdown) if latest else drawdown,
        "peak_nav": round(peak, 2),
        "day_pnl": _num(latest.get("day_pnl_pct"), day_pnl) if latest else day_pnl,
        "gross_pct": _num(latest.get("gross_pct")),
        "cash": _num(latest.get("cash")),
        "regime": latest.get("regime") or strategy.get("last_regime") or "unknown",
        "hedge": latest.get("hedge")
        or ("on" if holdings.get(cfg.universe["hedge_instrument"]) else "off"),
        "halted": bool(risk.get("halt", latest.get("halted") is True)),
        "kill": bool(kill_state.get("engaged") or risk.get("kill", latest.get("kill") is True)),
        "positions": latest.get("positions") if latest else len(holdings),
        "engine": "deterministic",
    }
    if not live_context:
        # No live competition mark: do not borrow current state to fill these in.
        headline.update(
            {
                "regime": "n/a",
                "hedge": "n/a",
                "halted": False,
                "positions": None,
                "gross_pct": None,
                "cash": None,
            }
        )

    archive_root = log_dir / "archive"
    archived = sorted(p.name for p in archive_root.iterdir() if p.is_dir()) if archive_root.is_dir() else []
    if archived:
        source_note += (
            f" Rows moved to logs/archive/ ({', '.join(archived)}) are excluded on purpose;"
            " each folder's README says why."
        )

    if "rehearsal" in log_dir.as_posix():
        # The page must never read as a competition result just because it charts real rows.
        source_note = (
            "Rehearsal scope: a declared non-competition paper account. Not a competition "
            f"result. {source_note}"
        )

    payload = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": source,
        "source_label": source_label,
        "source_note": source_note,
        "series_label": series_label,
        "benchmark_label": benchmark_label,
        "headline": headline,
        "series": _downsample(live_series),
        "comparison": comparison,
        "overlay": overlay,
        "weekly": _weekly(series, initial_nav),
        "marks": _downsample(marks),
        "holdings": {
            "rows": [
                {"symbol": s, "name": NAMES.get(s, ""), "qty": h.get("qty"), "entry_price": _num(h.get("entry_price")),
                 "cost": (_num(h.get("qty"), 0) or 0) * (_num(h.get("entry_price"), 0) or 0), "target": target.get(s),
                 "value": _num((snapshot.get(s) or {}).get("value")), "pnl": _num((snapshot.get(s) or {}).get("pnl"))}
                for s, h in sorted(holdings.items()) if h.get("qty")
            ] if live_context else [],
        },
        "trades": [{**f, "name": NAMES.get(f.get("symbol"), ""), "why": _trade_why(str(f.get("reason") or ""))}
                   for f in journal.read_fills()[::-1][:20]],
        "blocked_orders": _blocked_orders(decisions),
        "safety_events": _safety_events(decisions),
        "advice": _advice(overlay["history"], overlay["approvals"]),
        "starting_nav": initial_nav,
        "cutoff": _cutoff(live_rows, initial_nav),
        "risk": {
            "kill": headline["kill"],
            "kill_reason": str(kill_state.get("reason") or ""),
            "halt": headline["halted"],
            "entries_blocked": bool(headline["kill"] or risk.get("entries_blocked")),
            "gross_cap": risk.get("gross_cap"),
            "drawdown_pct": _num(risk.get("drawdown_pct"), 0.0) or 0.0,
            "day_pnl_pct": _num(risk.get("day_pnl_pct"), 0.0) or 0.0,
            "consecutive_stop_outs": risk.get("consecutive_stop_outs") or 0,
            "triggers": [t for t in risk.get("triggers") or [] if t.get("fired")],
            "kill_words": KILL_WORDS.get(str(kill_state.get("reason") or ""), str(kill_state.get("reason") or "")),
        },
        "limits": {
            "daily_block": float(cfg.get("risk.daily_loss.block_new_entries_pct_nav")),
            "daily_flatten": float(cfg.get("risk.daily_loss.flatten_all_pct_nav")),
            "dd_halve": float(cfg.get("risk.drawdown_ladder.halve_gross_pct")),
            "dd_flatten": float(cfg.get("risk.drawdown_ladder.flatten_and_halt_pct")),
        },
        "limit_rows": _limit_rows(cfg),
        # Cloud run history is evidence, not decoration. Only queried when a token is
        # present in the environment, so an offline or CI build never touches the
        # network; the payload carries run rows and never the credential.
        "cloud": _cloud_runs(this_run),
        "plan": _plan_block(cfg, state_dir) if live_context else None,
        # Technical log: the 15-minute passes and default overlays would bury the events.
        "decisions": [d for d in decisions if d.get("outcome") != "pass" and d.get("action") != "overlay_default"][::-1][:MAX_ROWS],
        "fills": journal.read_fills()[-20:],
        "incidents": journal.read_incidents()[-10:],
        "backtest": (
            {
                "verdict": "PASS" if gate_metrics.get("sharpe", 0) >= float(cfg.get("backtest.gate.min_sharpe"))
                and abs(gate_metrics.get("max_drawdown", 0)) <= float(cfg.get("backtest.gate.max_drawdown"))
                else "FAIL",
                "sharpe": gate_metrics.get("sharpe", 0.0),
                "max_drawdown": gate_metrics.get("max_drawdown", 0.0),
            }
            if gate_metrics
            else None
        ),
    }

    template = (TEMPLATE if TEMPLATE.exists() else out.parent / "template.html").read_text(encoding="utf-8")
    html = template.replace("__PAYLOAD__", json.dumps(payload, separators=(",", ":"), default=str))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the static dashboard")
    parser.add_argument("--out", default=None)
    parser.add_argument("--config", default=None)
    parser.add_argument("--log-dir", default=None, help="read another log dir, e.g. logs/rehearsal")
    parser.add_argument("--state-dir", default=None, help="read another state dir, e.g. state/rehearsal")
    parser.add_argument("--publish", action="store_true", help="also upload it to the public page")
    parser.add_argument("--this-run", default="", help="DEPLOYMENT_ID=STATUS of the cloud run building the page")
    args = parser.parse_args(argv)

    cfg = settings.load(args.config) if args.config else settings.get()
    if args.log_dir:
        cfg.raw["paths"]["log_dir"] = args.log_dir
    if args.state_dir:
        cfg.raw["paths"]["state_dir"] = args.state_dir
    out = Path(args.out) if args.out else Path(cfg.get("paths.dashboard_dir")) / "index.html"
    payload = build(cfg, out, args.this_run)
    print(
        f"dashboard: {out} ({len(payload['series'])} points, {len(payload['decisions'])} decisions, "
        f"source={payload['source']})"
    )
    if args.publish:
        publish(out.read_text(encoding="utf-8"), cfg.get("dashboard.publish_repo"), os.environ["DASHBOARD_PUSH_TOKEN"])
        print(f"dashboard: published to {cfg.get('dashboard.public_url')}")
    return 0


def publish(html: str, repo: str, token: str, *, opener=urllib.request.urlopen) -> None:
    """Replace index.html in the public GitHub Pages repository, through the GitHub contents API.

    The page is public, so it is refused before any request if it holds a credential.
    """
    from tools.qca_state import reject_secrets

    reject_secrets(html)
    url = f"https://api.github.com/repos/{repo}/contents/index.html"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "User-Agent": "dashboard-publisher"}
    try:
        with opener(urllib.request.Request(url, headers=headers), timeout=30) as response:
            sha = json.load(response).get("sha")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        sha = None  # the first upload
    body = {"message": "Refresh the dashboard", "content": base64.b64encode(html.encode()).decode()}
    if sha:
        body["sha"] = sha
    with opener(urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="PUT"), timeout=30):
        pass


if __name__ == "__main__":
    raise SystemExit(main())
