import json
from datetime import datetime

from tools import slack_notify
from tools.slack_notify import build_message

SINCE = datetime.fromisoformat("2026-11-17T12:45:00+00:00")


def _write(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_message_lists_each_action_logged_since_the_run_started(tmp_path):
    _write(tmp_path / "decisions.jsonl", [
        {"ts": "2026-11-17T20:00:00+08:00", "actor": "RiskOfficer", "action": "gate_approve",
         "symbol": "OLD", "outcome": "approved", "reason": "all checks passed", "checks": []},
        {"ts": "2026-11-17T20:46:36+08:00", "actor": "RiskOfficer", "action": "gate_veto", "symbol": "SH",
         "outcome": "vetoed", "reason": "R3", "session": "2026-11-17", "checks": [{"check": "A1", "passed": True}, {"check": "R3", "passed": False}]},
        {"ts": "2026-11-17T20:46:37+08:00", "actor": "RiskOfficer", "action": "daily_bar_freshness", "symbol": None,
         "outcome": "pass", "reason": "fresh", "checks": [{"trigger": "K_missing_bar", "fired": False}]},
        {"ts": "2026-11-17T20:46:38+08:00", "actor": "RiskOfficer", "action": "kill_switch_engage", "symbol": None, "session": "2026-11-17",
         "outcome": "kill", "reason": "K_missing_bar", "checks": [{"trigger": "K_missing_bar", "fired": True}]},
    ])
    _write(tmp_path / "fills.jsonl", [{"ts": "2026-11-17T20:51:49+08:00", "symbol": "SH", "side": "buy",
                                       "qty": 446, "price": 33.543, "notional": 14960.18}])
    _write(tmp_path / "incidents.jsonl", [{"ts": "2026-11-17T20:52:00+08:00", "reason": "K_missing_bar",
                                           "actions": ["flatten"], "detail": {"by": "monitor"}}])
    output = "session 2026-11-17\nregime risk_off  halt=False  kill=False\norders planned 1  approved 0  vetoed 1\n"

    text = build_message("monitor check at 07:45 ET", SINCE, 0, output, tmp_path)

    assert text.splitlines()[0] == "✅ *Safety check, 07:45 New York time (20:45 UTC+8)* — all normal."
    assert "Run by the laptop timetable (no AI)." in text
    assert "OLD" not in text  # logged before the run started
    assert "• SH: the same order had already been sent once." in text
    assert "🛑 Safety switch turned on: price data was missing. Trading stopped." in text
    assert "• Bought 446 *SH* for $14,960.18 — Rises when the S&amp;P 500 falls (protection)" in text


def test_a_quiet_safety_check_is_two_lines(tmp_path):
    (tmp_path / "equity.csv").write_text("session,ts,nav,cash,day_pnl_pct,window_return_pct,regime,halted,kill\n"
                                         "2026-11-18,t,100250,55000,0.0019,0.0025,risk-off,False,False\n")
    text = build_message("monitor check at 11:30 ET", SINCE, 0, "", tmp_path)
    assert text == ("✅ *Safety check, 11:30 New York time (00:30 UTC+8)* — all normal. No trades.\n"
                    "💰 Portfolio value *$100,250.00* · today +0.19% · since the start +0.25%")


def test_failed_run_reports_exit_status_and_last_error_line(tmp_path):
    output = "Traceback (most recent call last):\nMoomooMcpError: the Moomoo token expired <re-authorise>\n"
    text = build_message("monitor check at 08:15 ET", SINCE, 1, output, tmp_path)
    assert text.splitlines()[0] == "❌ *Safety check, 08:15 New York time (21:15 UTC+8)* — the run failed. It was run by the laptop timetable (no AI)."
    assert "token expired &lt;re-authorise&gt;" in text


def test_missing_webhook_posts_nothing_and_exits_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "")
    monkeypatch.setattr(slack_notify, "ROOT", tmp_path)  # no .env here
    assert slack_notify.main(["--label", "x", "--since", SINCE.isoformat()]) == 0
    assert "not posted" in capsys.readouterr().out


def test_holdings_are_listed_from_the_saved_state(tmp_path):
    logs, state = tmp_path / "logs", tmp_path / "state"
    logs.mkdir(), state.mkdir()
    (state / "strategy_state.json").write_text(json.dumps({"holdings": {
        "TLT": {"qty": 169, "entry_price": 79.864}, "OLD": {"qty": 0, "entry_price": 1}}}))
    (state / "target_weights.json").write_text(json.dumps({"desired": {"TLT": 0.135}}))
    full = build_message("close-16:15 session", SINCE, 0, "", logs)
    assert "• *TLT*: 169 shares, bought at $79.86, cost $13,497.02, planned 13.5% of the portfolio" in full
    assert "OLD" not in full
    assert "📦 Shares held: TLT 169" in build_message("monitor check at 11:45 ET", SINCE, 0, "", logs)


def test_holdings_show_value_and_gain_when_the_run_saved_them(tmp_path):
    logs, state = tmp_path / "logs", tmp_path / "state"
    logs.mkdir(), state.mkdir()
    (state / "positions.json").write_text(json.dumps({"positions": [
        {"symbol": "TLT", "qty": 169, "avg_price": 79.864, "price": 80.03, "value": 13525.07, "pnl": 28.05}]}))
    full = build_message("close-16:15 session", SINCE, 0, "", logs)
    assert "• *TLT*: 169 shares, value $13,525.07, +$28.05 (+0.21%) since bought" in full
    assert "📦 Holdings: TLT $13,525.07 (+0.21%)" in build_message("monitor check at 11:45 ET", SINCE, 0, "", logs)


def test_the_advice_names_the_news_links_and_drops_any_link_that_could_change_the_markup():
    text = slack_notify._advice({"multiplier": 0.75, "blocked_symbols": [], "rationale": "Fed <hawkish>",
                                 "sources": ["https://example.test/a?x=1&y=2", "javascript:x", "https://bad|link"]})
    assert text.startswith("take 25% less risk. Reason: Fed &lt;hawkish&gt;")
    assert text.endswith("(News the AI read: <https://example.test/a?x=1&amp;y=2|news 1>)")


def test_the_run_message_says_the_recommendation_waits_and_then_shows_the_decision(tmp_path):
    from datetime import datetime, timezone
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    since = datetime(2026, 11, 19, 13, 0, tzinfo=timezone.utc)
    waiting = build_message("cloud pre-market at 08:50 ET: complete", since, 0,
                            "orders planned 0  overlay=awaiting approval  dry_run=False", log_dir)
    assert "Nothing changes unless you approve it there" in waiting and "AI risk advice" not in waiting
    (log_dir / "decisions.jsonl").write_text(json.dumps({
        "ts": "2026-11-19T15:00:01+00:00", "session": "2026-11-19", "action": "overlay_approval", "outcome": "approved",
        "inputs": {"recommended_multiplier": 0.75, "approved_multiplier": 0.7}}) + "\n")
    decided = build_message("cloud rebalance at 10:01 ET: complete", since, 0,
                            "orders planned 4  overlay=approved: 30% less risk  dry_run=False", log_dir)
    assert "👤 Your decision on the AI's advice: approved 30% less risk." in decided


def test_a_run_that_stops_before_trading_still_reaches_slack(monkeypatch):
    from datetime import datetime, timezone
    text = slack_notify.failure_message("risk-monitor", "python3 -m pytest -q: ModuleNotFoundError: `exchange_calendars`",
                                        datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc))
    assert text.startswith("❌ *Safety check, 05:00 New York time (18:00 UTC+8)* — the cloud run stopped before trading.")
    assert "What failed: `python3 -m pytest -q: ModuleNotFoundError: 'exchange_calendars'`" in text
    posted = []
    monkeypatch.setattr(slack_notify, "post", lambda t: posted.append(t) or "slack: posted")
    assert slack_notify.main(["--failed", "pre-market", "--reason", "restore failed"]) == 0
    assert posted and "*Morning check," in posted[0]


def test_the_failure_notice_needs_no_trading_code():
    """It must work when pytest failed because the trading code cannot be imported."""
    import subprocess
    import sys
    out = subprocess.run([sys.executable, "-c", "import sys, tools.slack_notify as s; "
                          "s.failure_message('risk-monitor', 'x'); print(sorted(m for m in sys.modules "
                          "if m.split('.')[0] in ('strategy', 'broker', 'risk', 'settings')))"],
                         capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_the_overnight_note_is_escaped_and_says_it_changes_no_trade(tmp_path):
    from zoneinfo import ZoneInfo
    note = tmp_path / "overnight_note.md"
    note.write_text("Stocks fell <!channel> & yields rose: https://example.test/a?x=1&y=2\n")
    at = datetime(2026, 11, 20, 10, 31, tzinfo=ZoneInfo("UTC"))
    text = slack_notify.note_message(note, at)
    assert text.startswith("📰 *Overnight news, 05:31 New York time (18:31 UTC+8)*: information only, no trade changes.")
    assert "Stocks fell &lt;!channel&gt; &amp; yields rose: https://example.test/a?x=1&amp;y=2" in text
    assert text.endswith("2") and "<!" not in text
    assert slack_notify.note_message(tmp_path / "missing.md", at).endswith("The AI wrote no note this morning.")


def test_the_risk_officer_and_reporter_notes_have_their_own_heading(tmp_path):
    from zoneinfo import ZoneInfo
    note = tmp_path / "note.md"
    note.write_text("O6 stopped the IEF buy: limit 91.20 is 0.6% above the 90.65 mid <x>\n")
    at = datetime(2026, 11, 20, 15, 1, tzinfo=ZoneInfo("UTC"))
    risk = slack_notify.note_message(note, at, kind="risk")
    assert risk.startswith("🛡️ *Risk officer, 10:01 New York time (23:01 UTC+8)*: why the safety rules acted.")
    assert risk.endswith("mid &lt;x&gt;")
    assert slack_notify.note_message(tmp_path / "none.md", at, kind="day").endswith("The AI reporter wrote no summary today.")
