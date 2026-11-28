"""Competition-window dashboard comparisons and empty-state behavior."""

from __future__ import annotations

import json

from tests import helpers
from tools import build_dashboard


EQUITY_HEADER = (
    "session,ts,nav,cash,gross,gross_pct,drawdown_pct,day_pnl_pct,"
    "window_return_pct,positions,regime,hedge,halted,kill\n"
)


def _equity_row(day: str, nav: float) -> str:
    return f"{day},{day}T16:00:00-05:00,{nav},{nav},0,0,0,0,0,0,risk-on,off,False,False\n"


def test_dashboard_builds_all_comparison_series_and_overlay_panel(tmp_path):
    cfg = helpers.cfg()
    log_dir = tmp_path / "logs"
    state_dir = tmp_path / "state"
    data_dir = tmp_path / "data"
    log_dir.mkdir()
    state_dir.mkdir()
    data_dir.mkdir()
    cfg.raw["paths"]["log_dir"] = str(log_dir)
    cfg.raw["paths"]["state_dir"] = str(state_dir)
    cfg.raw["backtest"]["data_dir"] = str(data_dir)

    (log_dir / "equity.csv").write_text(
        EQUITY_HEADER
        + _equity_row("2026-11-16", 99_000)
        + _equity_row("2026-11-17", 100_000)
        + _equity_row("2026-11-18", 100_010),
        encoding="utf-8",
    )
    (log_dir / "shadow_no_overlay.jsonl").write_text(
        "\n".join(
            json.dumps({"session": day, "inputs": {"equity": {"nav": nav}}})
            for day, nav in [("2026-11-17", 100_000), ("2026-11-18", 100_012)]
        )
        + "\n",
        encoding="utf-8",
    )
    shadow_dir = log_dir / "shadow_v2"  # the retired v2 shadow's files stay as evidence only
    shadow_dir.mkdir()
    (shadow_dir / "equity.csv").write_text(
        EQUITY_HEADER + _equity_row("2026-11-17", 100_000) + _equity_row("2026-11-18", 99_500),
        encoding="utf-8",
    )
    (data_dir / "SPY.csv").write_text(
        "date,open,high,low,close,volume\n"
        "2026-11-16,200,200,200,200,1\n"
        "2026-11-17,202,202,202,202,1\n"
        "2026-11-18,204,204,204,204,1\n",
        encoding="utf-8",
    )
    (log_dir / "decisions.jsonl").write_text(
        json.dumps(
            {
                "session": "2026-11-17",
                "ts": "2026-11-17T08:45:00-05:00",
                "action": "overlay",
                "reason": "event risk",
                "inputs": {
                    "risk_multiplier": 0.75,
                    "no_new_entry": ["XLE"],
                    "rationale": "elevated event risk",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    out = tmp_path / "dashboard.html"
    payload = build_dashboard.build(cfg, out)
    series = {item["key"]: item["points"] for item in payload["comparison"]["series"]}

    assert [point["d"] for point in series["live"]] == ["2026-11-17", "2026-11-18"]
    assert series["no_overlay"][-1]["nav"] == 100_012
    assert "shadow_v2" not in series  # retired on 2026-11-19: never on the dashboard
    assert "Shadow v2" not in out.read_text(encoding="utf-8")
    assert series["spy"][-1]["nav"] == 102_000
    assert payload["overlay"]["pnl_difference"] == -2
    assert payload["overlay"]["history"][0]["multiplier"] == 0.75
    assert payload["overlay"]["blocked"] == [
        {"session": "2026-11-17", "symbol": "XLE", "rationale": "elevated event risk"}
    ]
    assert "Portfolio value" in out.read_text(encoding="utf-8")
    assert payload["advice"][0]["multiplier"] == 0.75
    assert payload["weekly"][-1]["return"] == 100_010 / 100_000 - 1  # first week from the starting NAV


def test_dashboard_comparison_handles_missing_files(tmp_path):
    cfg = helpers.cfg()
    cfg.raw["paths"]["log_dir"] = str(tmp_path / "logs")
    cfg.raw["paths"]["state_dir"] = str(tmp_path / "state")
    cfg.raw["backtest"]["data_dir"] = str(tmp_path / "data")

    out = tmp_path / "dashboard.html"
    payload = build_dashboard.build(cfg, out)

    assert payload["source"] == "none"
    assert all(not item["points"] for item in payload["comparison"]["series"])
    assert payload["overlay"] == {"history": [], "blocked": [], "approvals": {}, "pnl_difference": None}
    html = out.read_text(encoding="utf-8")
    assert "data not available yet" in html
    assert "No advice is logged yet." in html


def test_plain_words_for_trades_and_stopped_orders():
    assert build_dashboard._trade_why("momentum target 13.50% NAV") == (
        "Its price trend is rising, so it is part of the plan (13.50% of the portfolio)")
    assert build_dashboard._trade_why("trailing stop hit (atr)").startswith("Sold: the price fell")
    veto = {"action": "gate_veto", "session": "2026-11-18", "symbol": "SGOV", "ts": "t",
            "checks": [{"check": "R3", "passed": False}, {"check": "A1", "passed": True}]}
    assert build_dashboard._blocked_orders([veto]) == [
        {"ts": "t", "symbol": "SGOV", "why": "the same order had already been sent once"}]


def test_the_spy_line_joins_the_backfill_and_each_runs_mark_on_one_base(tmp_path):
    from tools.build_dashboard import _spy_timed
    backfill, log = tmp_path / "spy_marks.csv", tmp_path / "benchmark.csv"
    backfill.write_text("ts,price,base\n2026-11-16T16:00:00-05:00,740,740\n"
                        "2026-11-17T09:45:00-05:00,744,740\n2026-11-17T10:00:00-05:00,733,740\n")
    log.write_text("ts,symbol,price\n2026-11-19T05:00:30-05:00,SPY,722\n")
    points = _spy_timed(backfill, log, 100000.0)
    assert [p["t"][:16] for p in points] == ["2026-11-17T09:45", "2026-11-17T10:00", "2026-11-19T05:00"]
    assert round(points[0]["nav"], 2) == round(100000 * 744 / 740, 2)
    assert round(points[-1]["nav"], 2) == round(100000 * 722 / 740, 2)
    assert _spy_timed(tmp_path / "missing.csv", log, 100000.0) == []  # no base, no invented line
    with backfill.open("a") as fh:  # a backfilled bar at a run's own time replaces its stale mark
        fh.write("2026-11-19T05:00:30-05:00,711,740\n")
    assert round(_spy_timed(backfill, log, 100000.0)[-1]["nav"], 2) == round(100000 * 711 / 740, 2)


def test_a_rejected_or_unanswered_advice_names_the_cut_that_stayed_in_force():
    row = {"action": "overlay_approval", "session": "2026-11-18", "outcome": "rejected",
           "inputs": {"recommended_multiplier": 1.0, "approved_multiplier": None, "held_cut_pct": 20}}
    old = {**row, "session": "2026-11-17", "outcome": "no_response", "inputs": {"recommended_multiplier": 0.7}}
    approvals = build_dashboard._overlay_block([old, row], None)["approvals"]
    assert approvals["2026-11-18"] == {"outcome": "rejected", "recommended": 1.0, "approved": None, "held": 20.0}
    assert approvals["2026-11-17"]["held"] == 0.0, "a row from before held_cut_pct was logged: no cut in force"


def test_the_competition_result_is_the_value_at_the_cut_off_and_later_runs_do_not_change_it():
    from tools.build_dashboard import _cutoff
    row = lambda ts, nav: {"ts": ts, "nav": nav}
    before = [row("2026-11-27T12:31:10-05:00", 100500.0)]
    assert _cutoff(before, 100000.0)["nav"] is None  # pending until the cut-off has passed
    rows = before + [row("2026-11-27T13:01:20-05:00", 100600.0), row("2026-11-27T16:31:00-05:00", 100700.0),
                     row("2026-11-30T10:03:00-05:00", 99000.0)]
    result = _cutoff(rows, 100000.0)
    assert (result["nav"], result["pnl"], result["mark"]) == (100600.0, 600.0, "2026-11-27T13:01:20-05:00")
    assert abs(result["return"] - 0.006) < 1e-12
    # No run between the close and 16:00 ET (after it, prices are after-hours): the last mark before the close.
    assert _cutoff([rows[0], rows[2], rows[3]], 100000.0)["nav"] == 100500.0
