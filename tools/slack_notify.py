"""Post one Slack message per scheduled run, in plain words for a reader who does not trade.

The message says what the run was, who ran it (the AI team on Qoder Cloud, or the laptop
timetable), the portfolio value, each trade and why, any order the safety checks stopped,
the AI's risk advice and the safety limits. A quiet safety check is two lines.

    python -m tools.slack_notify --label "monitor check at 08:45 ET" --since 2026-11-17T13:45:00+00:00
    python -m tools.slack_notify ... --dry-run     # print the message, post nothing
    python -m tools.slack_notify --note reports/overnight_note.md --kind news   # an agent's note: news, risk or day

Reads only `logs/` and the session output file; writes nothing. The incoming-webhook URL
comes from SLACK_WEBHOOK_URL (environment first, then the gitignored `.env`) and is never
printed (handbook §12.4). A Slack failure must never stop trading, so this always exits 0.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JOBS = (("pre-market", "Morning check"), ("rebalance", "Daily trading run"), ("close", "End-of-day check"),
        ("monitor", "Safety check"), ("final-flatten", "Final sell-off"))


def _esc(value) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _rows_since(path: Path, since: datetime) -> list[tuple[datetime, dict]]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
            ts = datetime.fromisoformat(row["ts"])
        except (ValueError, KeyError, TypeError):
            continue
        if ts >= since:
            rows.append((ts, row))
    return rows


def _money(v) -> str:
    return "—" if v is None else f"${v:,.2f}"


def _signed(v) -> str:
    return "—" if v is None else ("+" if v > 0 else "−" if v < 0 else "") + f"{abs(v) * 100:.2f}%"


def _last_equity(log_dir: Path) -> dict:
    try:
        with (log_dir / "equity.csv").open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
    except OSError:
        return {}
    return rows[-1] if rows else {}


def _advice(entry: dict) -> str:
    if entry.get("default_fallback"):
        return "none. The normal plan was used."
    multiplier = entry.get("multiplier") if entry.get("multiplier") is not None else 1.0
    text = f"take {round((1 - multiplier) * 100)}% less risk." if multiplier < 1 else "keep the normal amount of risk."
    if entry.get("blocked_symbols"):
        text += f" Do not buy: {', '.join(entry['blocked_symbols'])}."
    text = _esc(text + (f" Reason: {entry['rationale']}" if entry.get("rationale") else ""))
    # Links from untrusted headlines: only plain web links, so none can change the message's markup.
    links = " · ".join(f"<{s.replace('&', '&amp;')}|news {k}>" for k, s in enumerate(entry.get("sources") or [], 1)
                       if isinstance(s, str) and re.match(r"https?://[^\s|<>]+$", s))
    return text + (f" (News the AI read: {links})" if links else "")


def _gain(pnl: float, cost: float) -> str:
    return f"{'+' if pnl >= 0 else '−'}${abs(pnl):,.2f} ({_signed(pnl / cost) if cost else '—'})"


def _holdings(state_dir: Path, plan: dict, short: bool) -> tuple[str, list[str]]:
    """One line per fund: value and gain from this run's snapshot, else shares and cost from the state."""
    def read(name: str, key: str):
        try:
            return json.loads((state_dir / name).read_text(encoding="utf-8")).get(key) or {}
        except (OSError, ValueError):
            return {}
    snap = [r for r in read("positions.json", "positions") or [] if r.get("qty") and r.get("value") is not None]
    if snap:
        snap.sort(key=lambda r: -r["value"])
        if short:
            return "Holdings", [" · ".join(f"{_esc(r['symbol'])} {_money(r['value'])} ({_signed(r['pnl'] / (r['qty'] * r['avg_price'])) if r['avg_price'] else '—'})" for r in snap)]
        return "Holdings now", [f"• *{_esc(r['symbol'])}*: {r['qty']} shares, value {_money(r['value'])}, "
                                f"{_gain(r['pnl'], r['qty'] * r['avg_price'])} since bought"
                                + (f", planned {plan[r['symbol']] * 100:.1f}% of the portfolio" if r["symbol"] in plan else "")
                                for r in snap]
    held = sorted(((s, h) for s, h in read("strategy_state.json", "holdings").items() if h.get("qty")),
                  key=lambda kv: -kv[1]["qty"] * kv[1].get("entry_price", 0))
    if not held:
        return "", []
    if short:
        return "Shares held", [" · ".join(f"{_esc(s)} {h['qty']}" for s, h in held)]
    return "Holdings now", [f"• *{_esc(s)}*: {h['qty']} shares, bought at {_money(h.get('entry_price'))}, "
                            f"cost {_money(h['qty'] * h.get('entry_price', 0))}"
                            + (f", planned {plan[s] * 100:.1f}% of the portfolio" if s in plan else "") for s, h in held]


def build_message(label: str, since: datetime, status: int, output: str, log_dir: Path,
                  dashboard_url: str = "") -> str:
    """The run in plain words; dashboard_url is set only when this run refreshed the public page."""
    text = _message(label, since, status, output, log_dir)
    return f"{text}\n📈 <{dashboard_url}|Open the live dashboard>" if dashboard_url else text


def _message(label: str, since: datetime, status: int, output: str, log_dir: Path) -> str:
    from tools import build_dashboard as words  # the dashboard's plain words, so both say the same

    job = next((name for key, name in JOBS if key in label), label)
    hhmm = re.search(r"(\d{2}):(\d{2})", label)
    when = ""
    if hhmm:  # the label's time is New York time on the run's day; the operator reads UTC+8 too
        from tools.approval import at
        from zoneinfo import ZoneInfo
        from datetime import time as clock
        day = since.astimezone(ZoneInfo("America/New_York")).date()
        when = ", " + at(datetime.combine(day, clock(int(hhmm.group(1)), int(hhmm.group(2))),
                                          tzinfo=ZoneInfo("America/New_York")))
    title = f"*{_esc(job)}{when}*"
    who = "the AI team on Qoder Cloud" if label.startswith("cloud") else "the laptop timetable (no AI)"
    out = [line.strip() for line in output.splitlines() if line.strip()]
    if status:
        lines = [f"❌ {title} — the run failed. It was run by {who}."]
        return "\n".join(lines + ([f"What went wrong: `{_esc(out[-1][:300])}`"] if out else []))
    if "skipped" in label:
        reason = label.split("skipped", 1)[1].strip(" ():")
        return f"⏭️ {title} — skipped{': ' + _esc(reason) if reason else ''}."

    decisions = [row for _, row in _rows_since(log_dir / "decisions.jsonl", since)]
    fills = [row for _, row in _rows_since(log_dir / "fills.jsonl", since)]
    blocked, events = words._blocked_orders(decisions), words._safety_events(decisions)
    risk = words._load_json(log_dir.parent / "state" / "risk_state.json")
    kill = words._load_json(log_dir.parent / "state" / "kill_state.json")
    eq = _last_equity(log_dir)
    nav, cash = words._num(eq.get("nav")), words._num(eq.get("cash"))
    day, total = words._num(eq.get("day_pnl_pct")), words._num(eq.get("window_return_pct"))

    if kill.get("engaged") or risk.get("kill") or str(eq.get("kill")) == "True":
        state = "🛑", "trading is stopped by the safety switch"
    elif risk.get("halt") or str(eq.get("halted")) == "True":
        state = "🛑", "trading is stopped: the loss limit was reached"
    elif risk.get("entries_blocked"):
        state = "⚠️", "new buys are paused for today"
    else:
        state = "✅", "all normal"
    money_line = f"💰 Portfolio value *{_money(nav)}* · today {_signed(day)} · since the start {_signed(total)}"
    state_dir = log_dir.parent / "state"
    plan = words._load_json(state_dir / "target_weights.json").get("desired") or {}
    if job == "Safety check" and state[0] == "✅" and not (fills or blocked or events):
        name, short = _holdings(state_dir, plan, short=True)
        tail = f"\n📦 {name}: {short[0]} · cash {_money(cash)}" if short else ""
        return f"{state[0]} {title} — {state[1]}. No trades.\n{money_line}{tail}"

    lines = [f"{state[0]} {title} — {state[1]}.", f"Run by {who}.", money_line]
    mood = {"risk-off": "cautious (stocks are in a down-trend)", "risk-on": "normal (stocks are in an up-trend)"}
    if nav and cash is not None:
        lines.append(f"📊 Invested {(1 - cash / nav) * 100:.0f}% · cash {_money(cash)} · market mood: "
                     f"{mood.get(eq.get('regime'), eq.get('regime') or '—')}")
    name, held = _holdings(state_dir, plan, short=False)
    if held:
        lines += [f"📦 {name}:"] + held
    if fills:
        lines.append("🔁 Trades in this run:")
        lines += [f"• {'Bought' if f.get('side') == 'buy' else 'Sold'} {_esc(f.get('qty'))} *{_esc(f.get('symbol'))}* "
                  f"for {_money(words._num(f.get('notional')))} — {_esc(words.NAMES.get(f.get('symbol'), ''))}"
                  + (f"\n      _Why:_ {_esc(words._trade_why(str(f['reason'])))}." if f.get("reason") else "") for f in fills]
    else:
        lines.append("🔁 No trades in this run.")
    if blocked:
        lines.append(f"🚫 The safety checks stopped {len(blocked)} order(s):")
        lines += [f"• {_esc(b['symbol'] or '—')}: {_esc(b['why'])}." for b in blocked]
    lines += [f"{'🛑' if e['bad'] else 'ℹ️'} {_esc(e['text'])}" for e in events[::-1]]
    block = words._overlay_block(decisions, None)
    advice = block["history"]
    status = re.search(r"overlay=(.*?)  dry_run=", output)
    status = status.group(1) if status else ""
    if status.startswith("awaiting approval"):
        advice = []  # the rules got no advice: the recommendation waits in its own Slack thread
        lines.append("🔎 The pre-market research agent's recommendation is in its own Slack message. "
                     "Nothing changes unless you approve it there.")
    elif status.startswith(("Slack bot not set up", "not sent to Slack")):
        advice = []
        lines.append(f"🔎 The pre-market research agent made a recommendation, but it cannot be approved "
                     f"({_esc(status)}). The normal plan runs.")
    for decision in block["approvals"].values():
        multiplier = decision.get("approved")
        lines.append("👤 Your decision on the AI's advice: " + (
            f"approved {round((1 - multiplier) * 100)}% less risk." if decision.get("outcome") == "approved"
            else "rejected. The normal plan runs." if decision.get("outcome") == "rejected"
            else "no approval in time. The normal plan runs."))
    if advice:
        lines.append(f"🤖 AI risk advice: {_advice(advice[-1])}")  # _advice escapes its own text
    try:
        import settings
        block = float(settings.get().get("risk.daily_loss.block_new_entries_pct_nav"))
        lines.append(f"🛡️ New buys stop if today's loss reaches {block * 100:.1f}%. Today: {_signed(day)}.")
    except Exception:
        pass
    return "\n".join(lines)


def webhook_url() -> str:
    url = os.environ.get("SLACK_WEBHOOK_URL", "")
    env = ROOT / ".env"
    if not url and env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() == "SLACK_WEBHOOK_URL":
                url = value.strip().strip("'\"")
    return url


def failure_message(job: str, reason: str, now: datetime | None = None) -> str:
    """A cloud run that stopped before its session command, which would have posted the result.

    Standard library only, like the rest of this module's imports, so it still works when the code
    the run checks (pytest) cannot even be imported.
    """
    from zoneinfo import ZoneInfo
    now = now or datetime.now(ZoneInfo("UTC"))
    name = next((n for key, n in JOBS if key in job), job)
    ny, sg = now.astimezone(ZoneInfo("America/New_York")), now.astimezone(ZoneInfo("Asia/Singapore"))
    reason = re.sub(r"\s+", " ", (reason or "no error line given").replace("`", "'")).strip()[:300]
    return (f"❌ *{_esc(name)}, {ny:%H:%M} New York time ({sg:%H:%M} UTC+8)* — the cloud run stopped before "
            f"trading. Nothing was traded.\nWhat failed: `{_esc(reason)}`\n"
            "Run by the AI team on Qoder Cloud; the session log in Qoder has the details.")


NOTES = {  # an agent's note: (heading, what the heading adds, text when the agent wrote nothing)
    "news": ("📰 *Overnight news", "information only, no trade changes. Any advice from the AI comes at 08:45.",
             "The AI wrote no note this morning."),
    "risk": ("🛡️ *Risk officer", "why the safety rules acted. The rules have already acted; the AI risk officer explains it.",
             "The AI risk officer wrote no explanation."),
    "day": ("📊 *End of day", "the AI reporter's summary of the day, from the logs. Information only.",
            "The AI reporter wrote no summary today."),
}


def note_message(path: Path, now: datetime | None = None, kind: str = "news") -> str:
    """An agent's note for Slack: the agent writes the file; Python posts it.

    Agents read headlines and logs, and headlines are untrusted text, so the note is escaped like any
    other text: it cannot mention @channel or hide a link behind other words.
    """
    from zoneinfo import ZoneInfo
    now = now or datetime.now(ZoneInfo("UTC"))
    ny, sg = now.astimezone(ZoneInfo("America/New_York")), now.astimezone(ZoneInfo("Asia/Singapore"))
    heading, purpose, empty = NOTES[kind]
    body = path.read_text(encoding="utf-8", errors="replace").strip() if path.exists() else ""
    return f"{heading}, {ny:%H:%M} New York time ({sg:%H:%M} UTC+8)*: {purpose}\n" + _esc(body[:2800] or empty)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label")
    parser.add_argument("--since", help="ISO-8601 time with offset; entries at or after it are posted")
    parser.add_argument("--status", type=int, default=0, help="exit status of the run")
    parser.add_argument("--output", default="", help="session output file, for the plan summary and error line")
    parser.add_argument("--dry-run", action="store_true", help="print the message instead of posting it")
    parser.add_argument("--failed", metavar="DEPLOYMENT",
                        help="a cloud run stopped before its session command (pytest or the restore failed)")
    parser.add_argument("--reason", default="", help="with --failed: the failing command and its last error line")
    parser.add_argument("--note", type=Path, metavar="FILE", help="post an agent's note from FILE")
    parser.add_argument("--kind", choices=sorted(NOTES), default="news", help="with --note: whose note it is")
    args = parser.parse_args(argv)
    if args.failed or args.note:
        text = failure_message(args.failed, args.reason) if args.failed else note_message(args.note, kind=args.kind)
        print(text if args.dry_run else post(text))
        return 0
    if not (args.label and args.since):
        parser.error("--label and --since are required unless --failed is given")

    output = Path(args.output).read_text(encoding="utf-8", errors="replace") if args.output else ""
    try:
        text = build_message(args.label, datetime.fromisoformat(args.since), args.status, output, ROOT / "logs")
    except Exception as exc:  # a message bug must never cost the post, or the run
        text = f"{args.label} — {'ok' if args.status == 0 else 'FAILED'} (message not built: {type(exc).__name__})"
    if args.dry_run:
        print(text)
        return 0
    print(post(text))
    return 0


def post(text: str) -> str:
    """Post one message; return what happened. Never raises and never prints the URL."""
    url = webhook_url()
    if not url:
        return "slack: SLACK_WEBHOOK_URL not set; message not posted"
    request = urllib.request.Request(
        url, data=json.dumps({"text": text}).encode(), headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=10):
            pass
        return "slack: posted"
    except Exception as exc:  # a Slack failure must never stop trading
        return f"slack: post failed: {type(exc).__name__} {getattr(exc, 'code', '')}".rstrip()


if __name__ == "__main__":
    raise SystemExit(main())
