"""A person approves the AI's risk advice in Slack before the rules may use it. Python only.

No agent reads Slack. The research analyst writes its advice twice each morning: at 03:45 ET, before
pre-market trading opens, and at 08:45 ET, an update before the open that may confirm, amend or
withdraw it. request() keeps the newest advice as the recommendation in state/overlay_pending.json,
and the Slack bot posts it. The approver replies in that thread, or in the channel, before the
deadline (config `approval.deadline_et`):

    approve        use the AI's advice
    approve 30     use 30% less risk instead (0 to 100, in steps of 5)
    reject         keep the normal plan

decide() runs at every run, so the first run after a reply acts on it: an approval applies at
once, before the open if the reply comes early. Only a reply from an id in
`approval.approver_user_ids`, posted before the deadline, counts; the last such reply before the
run wins, and once a run has acted on one, the thread is closed.

A decision stays in force until a new one replaces it. `approve 0` returns to the normal plan;
`reject` and no reply keep the cut in force, so a cut can last for days (`cut_since` says since
when) and the AI is told to recommend ending it once its reason has passed. The first run after
the deadline closes a recommendation nobody answered: it records the missing reply, so the next
morning's analyst knows, and changes nothing else. A reply can never ask for more risk than the
normal plan. Every cut is measured from the normal plan (`normal` in state/target_weights.json), so
`approve 40` on two days in a row is one 40% cut.
"""
from __future__ import annotations

import csv
import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from risk.journal import Journal
from strategy.engine import load_risk_overlay

ET = ZoneInfo("America/New_York")
SGT = ZoneInfo("Asia/Singapore")  # the operator's time zone, UTC+8
REPLY = re.compile(r"(approve|reject)(?:\s+(\d{1,3})\s*%?)?")
# Slack stores each emoji as a longer :name:, so the request stays well under its 4,000-character split.
SLACK_TEXT_LIMIT, WHY = 3500, "\x00why\x00"


class ApprovalError(RuntimeError):
    pass


def _slack(method: str, token: str, *, body: dict | None = None, query: dict | None = None,
           opener=urllib.request.urlopen) -> dict:
    url = f"https://slack.com/api/{method}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
    request = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {token}",
                                              "Content-Type": "application/json; charset=utf-8"},
                                     method="POST" if body is not None else "GET")
    with opener(request, timeout=20) as response:
        reply = json.loads(response.read().decode())
    if not reply.get("ok"):
        raise ApprovalError(f"slack {method}: {reply.get('error') or 'not ok'}")
    return reply


def parse(text: str) -> float | None:
    """The risk multiplier a reply asks for, None to reject, or ValueError if it is not a valid reply."""
    # Formatting copied from the request (`approve 30`, *approve*), a final full stop, and Slack mentions
    # (<@U…> for the bot, <#C…> for the channel, <!here>) are not part of the reply.
    text = re.sub(r"<[@#!][^>]*>", " ", text or "")
    match = REPLY.fullmatch(re.sub(r"[`*_~]", "", text).strip(" \t\n.!\"'").lower())
    if not match or (match.group(1) == "reject" and match.group(2)):
        raise ValueError(text)
    if match.group(1) == "reject":
        return None
    if match.group(2) is None:
        return -1.0  # the AI's own multiplier
    cut = int(match.group(2))
    if cut > 100 or cut % 5:
        raise ValueError(text)
    return round(1 - cut / 100, 2)


def _deadline(cfg, day) -> datetime:
    hour, minute = (int(p) for p in str(cfg.get("approval.deadline_et", "09:55")).split(":"))
    return datetime.combine(day, time(hour, minute), tzinfo=ET)


def _normal_plan(state_dir: Path) -> dict:
    """The last plan before any approved cut; `desired` in a file written before `normal` existed."""
    saved = json.loads((state_dir / "target_weights.json").read_text(encoding="utf-8"))
    return saved.get("normal") or saved.get("desired") or {}


def held_cut(state_dir: Path, day) -> int:
    """The cut, in percent, approved at the last trading run that still holds on `day` (0 if none)."""
    overlay = load_risk_overlay(state_dir / "overlay.json", day)
    return 0 if overlay.default_fallback else round((1 - overlay.risk_multiplier) * 100)


def _in_force(state_dir: Path) -> dict:
    try:
        raw = json.loads((state_dir / "overlay.json").read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def cut_since(state_dir: Path) -> str | None:
    """The day the cut in force was first approved (a `reject` or the same amount keeps the date)."""
    raw = _in_force(state_dir)
    return raw.get("cut_since") or raw.get("approved_on")


def approved_today(state_dir: Path, day) -> bool:
    """Whether the cut in state/overlay.json was approved on `day` (it then stays at that day's 10:00 run)."""
    try:
        return json.loads((state_dir / "overlay.json").read_text(encoding="utf-8")).get("approved_on") == day.isoformat()
    except (OSError, ValueError, AttributeError):
        return False


def _pct(multiplier: float) -> str:
    return f"{round((1 - multiplier) * 100)}% less risk" if multiplier < 1 else "the normal plan"


def request(overlay_path: Path, root: Path, cfg, now: datetime, *, token: str | None = None,
            opener=urllib.request.urlopen) -> str:
    """Keep the AI's advice as a recommendation and ask the approver in Slack. Returns a status."""
    state = root / "state"
    # The cut in force (state/overlay.json) changes only by an approval; `root` is the store's state,
    # never the AI's own file. Valid new advice replaces an earlier recommendation still waiting;
    # invalid advice leaves that one open.
    try:
        old = json.loads((state / "overlay_pending.json").read_text(encoding="utf-8"))
        earlier = old.get("session") == now.date().isoformat()
    except (OSError, ValueError, AttributeError):
        old, earlier = {}, False
    held, kept = held_cut(state, now.date()), approved_today(state, now.date())
    overlay = load_risk_overlay(overlay_path, now.date())
    stays = f"; the {held}% cut in force stays" if held else ""
    if overlay.default_fallback:
        waits = "; the earlier recommendation still waits for a reply" if earlier else ""
        return f"no advice to approve ({overlay.fallback_reason}){waits}{stays}"
    deadline = _deadline(cfg, now.date())
    pending = {"session": now.date().isoformat(), "requested_at": now.isoformat(timespec="seconds"),
               "channel": cfg.get("approval.slack_channel_id", ""), "ts": None,
               "recommended": json.loads(Path(overlay_path).read_text(encoding="utf-8"))}
    text = request_text(overlay, now, deadline, root, None, trading_run(cfg, next_trading_day(now.date())),
                        held, kept, trading_run(cfg, now.date()), cut_since(state) if held else None)
    token = token if token is not None else os.environ.get("SLACK_BOT_TOKEN", "")
    status = "awaiting approval"
    if token and pending["channel"]:
        try:
            pending["ts"] = _slack("chat.postMessage", token, opener=opener, body={
                "channel": pending["channel"], "text": text, "unfurl_links": False, "unfurl_media": False})["ts"]
        except Exception as exc:  # no post means it cannot be approved: the normal plan runs
            status = f"not sent to Slack ({type(exc).__name__}): it cannot be approved"
        if pending["ts"] and earlier and old.get("ts") and old.get("channel"):
            _close(state, old, now, "replaced")
            try:  # a reply in the early thread no longer counts: say so there
                _slack("chat.postMessage", token, opener=opener, body={
                    "channel": old["channel"], "thread_ts": old["ts"],
                    "text": f"🔁 Replaced by the update at {at(now)}: reply to the new message. Replies here no longer count."})
            except Exception:
                pass
    else:
        status = "Slack bot not set up: it cannot be approved"
    (state / "overlay_pending.json").write_text(json.dumps(pending, indent=2), encoding="utf-8")
    return status


def at(moment: datetime) -> str:
    """A time for a reader in UTC+8 who trades in New York, e.g. '10:00 New York time (23:00 UTC+8)'."""
    return f"{moment.astimezone(ET):%H:%M} New York time ({moment.astimezone(SGT):%H:%M} UTC+8)"


def next_trading_day(day):
    """The next exchange session after `day`: Friday gives Monday, 25 Nov 2026 gives 27 Nov."""
    from strategy.market import _us_equity_calendar
    return _us_equity_calendar(day.year).next_session(day.isoformat()).date()


def trading_run(cfg, day) -> datetime:
    hour, minute = (int(p) for p in str(cfg.get("schedules.rebalance_et", "10:00")).split(":"))
    return datetime.combine(day, time(hour, minute), tzinfo=ET)


def money_effect(root: Path, multiplier: float, run: datetime | None = None,
                 until: datetime | None = None, held: int = 0, kept: bool = False,
                 decision: datetime | None = None) -> str:
    """What the advice does to the money, in plain words, from the plan and the last portfolio value.

    Calculated here, not written by the AI, so the numbers come from the logs. `held` is the cut in
    force: the trade is the difference. `kept` says it was approved today, so no reply keeps it;
    otherwise no reply ends it at the trading run (`decision`).
    """
    from tools import build_dashboard as words
    try:
        desired = _normal_plan(root / "state")
        with (root / "logs" / "equity.csv").open(encoding="utf-8", newline="") as fh:
            nav = float(list(csv.DictReader(fh))[-1]["nav"])
    except (OSError, ValueError, KeyError, IndexError):
        return ""
    invested = sum(w for w in desired.values() if w > 0) * nav
    if not invested:
        return ""
    funds = " · ".join(f"{s}: {words.NAMES.get(s, 'fund')}" for s in sorted(desired) if desired[s] > 0)
    share = round((1 - multiplier) * 100)
    change = share - held
    when = f"the trading run at {at(run)}" if run else "the first run after your reply"
    holds = "It stays in force until you approve another amount."
    if change == 0:
        effect = f"nothing new: the {held}% cut continues. {holds}" if held else "nothing: the normal plan runs."
    elif change > 0:
        effect = (f"at {when}, sell about ${invested * change / 100:,.0f} {'more ' if held else ''}of the "
                  f"${invested:,.0f} in funds, and keep it as cash. {holds}")
    else:
        effect = (f"at {when}, buy back about ${invested * -change / 100:,.0f}, so {share}% of the funds stays as "
                  f"cash. {holds}")
    verb = "keeps {}% as cash" if held else "sells {}%"
    examples = [f"`approve {c}` {verb.format(c)} (about ${invested * c / 100:,.0f})" for c in (30, 50)]
    examples.append(f"`approve 100` sells everything (${invested:,.0f})")
    lines = [f"💵 *What it would do:* {effect}"]
    if held:
        source = "the cut you approved this morning" if kept else "the cut in force"
        lines.append(f"Today {held}% of the funds is already cash: {source}. Every "
                     f"amount here is measured from the normal plan (${invested:,.0f} in funds).")
    lines += [f"The funds: {funds}.", f"Want a different amount than the AI's {share}%? {' · '.join(examples)}."]
    if held:
        lines.append(f"`reject` or no reply keeps the {held}% cut. `approve 0` ends it: the normal plan buys back about "
                     f"${invested * held / 100:,.0f}.")
    return "\n".join(lines)


def request_text(overlay, now: datetime, deadline: datetime, root: Path | None = None,
                 run: datetime | None = None, until: datetime | None = None, held: int = 0, kept: bool = False,
                 decision: datetime | None = None, since: str | None = None) -> str:
    """The Slack request. Only the pre-market runs (the research analyst's --overlay) create one."""
    from tools import build_dashboard as words
    links = " · ".join(f"<{s.replace('&', '&amp;')}|news {k}>" for k, s in enumerate(overlay.sources, 1)
                       if re.match(r"https?://[^\s|<>]+$", s))
    blocked = ", ".join(f"{s} ({words.NAMES.get(s, 'fund')})" for s in overlay.no_new_entry)
    share = round((1 - overlay.risk_multiplier) * 100)
    effect = money_effect(root, overlay.risk_multiplier, run, until, held, kept, decision) if root is not None else ""
    label = "early recommendation, before pre-market trading" if now.astimezone(ET).hour < 8 else \
        "update before the market opens"
    # With a cut in force there are three choices, every amount measured from the normal plan:
    # continue it, end it (the normal plan), or change it to another amount.
    from datetime import date
    started = f"in force since {date.fromisoformat(since):%a %d %b}" if since else "from the last trading run"
    which = f"the {held}% cut " + ("you approved this morning" if kept and since == now.date().isoformat() else started)
    if held and share == held:
        advice = f"continuing {which} ({held}% less risk than the normal plan)"
    elif held and not share:
        advice = f"ending {which}: back to the normal plan"
    elif held:
        advice = f"changing {which} to {share}% ({share}% less risk than the normal plan)"
    else:
        advice = f"selling {share}% of the funds ({share}% less risk than the normal plan)" if share else "no change: keep the normal plan"
    text = "\n".join(line for line in [
        f"🔎 *Research agent (AI) · {now:%a %d %b} · {label}*",
        f"From the research analyst on Qoder Cloud, run at {at(now)}.",
        f"➡️ *Recommends {advice}*" + (f", and no new buys of {blocked}" if blocked else "")
        + f". Its confidence: {round(overlay.confidence * 100)}%.",
        f"🧠 *Why, in the AI's words:* {WHY}",
        f"📰 *Sources it cited:* {links or 'none'}",
        effect,
        f"*Your decision. Reply here (in this thread or in the channel) before {at(deadline)}:* "
        + (f"`approve` (the AI's {share}%)"
           + (f", `approve {held}` (continue the {held}% cut)" if share != held else "")
           + (", `approve 0` (back to the normal plan at the next run)" if share else "")
           + ", or any other amount from 0 to 100 in steps of 5, measured from the normal plan; or "
           if held else
           (f"`approve` (sell the AI's {share}%), `approve 30` (sell 30% instead: any number from 0 to 100 in steps of 5) or "
            if share else "`approve 30` if you want less risk anyway (sell 30%: any number from 5 to 100 in steps of 5), or "))
        + (f"`reject` (keep the {held}% cut in force). No reply also keeps it." if held else
           "`reject` (sell nothing). No reply means no change: the normal plan runs.")
        + " The first run after your reply uses it; runs come every 30 minutes.",
    ] if line)
    # Slack splits a text over 4,000 characters into several messages and returns only the last one's
    # ts; on 24 Nov the reply under the first part was never read. Only the AI's words are shortened.
    room = max(SLACK_TEXT_LIMIT - (len(text) - len(WHY)), 1)
    why = _esc(overlay.rationale)
    if len(why) > room:
        why = why[:room - 1].rsplit(" ", 1)[0] + "…"
    return text.replace(WHY, why)


def _esc(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _reply(pending: dict, cfg, day, token: str, opener) -> tuple[tuple | None, str]:
    """The approver's last valid reply before the deadline: ((multiplier or None, user, ts) or None, problem)."""
    approvers = set(cfg.get("approval.approver_user_ids", []) or [])
    deadline = _deadline(cfg, day).timestamp()
    choice = None
    if not (token and pending.get("ts") and pending.get("channel")):
        return None, ""
    try:
        messages = _slack("conversations.replies", token, opener=opener,
                          query={"channel": pending["channel"], "ts": pending["ts"], "limit": 200})["messages"]
        # A reply sent to the channel instead of the thread counts too, if it came after the request.
        messages += _slack("conversations.history", token, opener=opener,
                           query={"channel": pending["channel"], "oldest": pending["ts"], "limit": 200})["messages"]
    except Exception as exc:
        return None, f"Slack could not be read ({type(exc).__name__})"
    unique = {m.get("ts"): m for m in messages}.values()
    for message in sorted(unique, key=lambda m: float(m.get("ts", 0))):
        if (message.get("ts") == pending["ts"] or message.get("bot_id") or message.get("user") not in approvers
                or float(message.get("ts", 0)) > deadline):
            continue
        try:
            choice = (parse(message.get("text", "")), message["user"], message["ts"])
        except ValueError:
            continue  # chat in the thread is not a decision
    return choice, ""


CLOSED = "overlay_closed.json"  # today's threads that no longer count, so a late reply there gets an answer


def _close(state: Path, pending: dict, now: datetime, why: str) -> None:
    """Remember a thread that no longer counts. `why`: acted, replaced or deadline."""
    if not (pending.get("ts") and pending.get("channel")):
        return
    rows = _closed(state, now.date()) + [{"session": now.date().isoformat(), "channel": pending["channel"],
                                          "ts": pending["ts"], "why": why, "after": now.timestamp(), "answered": []}]
    _save_closed(state, now, rows)


def _save_closed(state: Path, now: datetime, rows: list[dict]) -> None:
    # An object, not a bare list: the cloud snapshot accepts only JSON objects in state/*.json
    # (tools/cloud_checkpoint.py validate_files). A list here failed the 20 Nov 10:00 ET run's save.
    (state / CLOSED).write_text(json.dumps({"session": now.date().isoformat(), "threads": rows}, indent=2),
                                encoding="utf-8")


def _closed(state: Path, day) -> list[dict]:
    try:
        saved = json.loads((state / CLOSED).read_text(encoding="utf-8"))
        rows = saved.get("threads", []) if isinstance(saved, dict) else saved
        return [r for r in rows if isinstance(r, dict) and r.get("session") == day.isoformat()]
    except (OSError, ValueError):
        return []


def answer_closed(state: Path, cfg, now: datetime, token: str, opener=urllib.request.urlopen) -> int:
    """Answer each new decision reply in a thread that no longer counts; it changes nothing else.

    Returns how many replies were answered. A Slack failure is skipped: the next run tries again.
    """
    rows = _closed(state, now.date())
    if not rows:
        (state / CLOSED).unlink(missing_ok=True)  # an earlier day's
        return 0
    approvers, answered = set(cfg.get("approval.approver_user_ids", []) or []), 0
    reason = {"acted": "a run already acted on this recommendation. To change the cut, reply to the next "
                       "recommendation (the AI posts at 03:45 and 08:45 New York time).",
              "replaced": "this recommendation was replaced by a newer one. Reply to the newest message.",
              "deadline": f"replies after {at(_deadline(cfg, now.date()))} do not count. The next recommendation "
                          "comes at 03:45 New York time."}
    for row in rows if token else []:
        try:
            messages = _slack("conversations.replies", token, opener=opener,
                              query={"channel": row["channel"], "ts": row["ts"], "limit": 200})["messages"]
            for message in sorted(messages, key=lambda m: float(m.get("ts", 0))):
                ts = message.get("ts")
                if (ts == row["ts"] or message.get("bot_id") or message.get("user") not in approvers
                        or float(ts or 0) <= row["after"] or ts in row["answered"]):
                    continue
                try:
                    parse(message.get("text", ""))
                except ValueError:
                    continue  # chat in the thread is not a decision
                _slack("chat.postMessage", token, opener=opener, body={
                    "channel": row["channel"], "thread_ts": row["ts"],
                    "text": f"🔒 Your reply changed nothing: {reason.get(row['why'], reason['acted'])}"})
                row["answered"].append(ts)
                answered += 1
        except Exception:
            continue
    _save_closed(state, now, rows)
    return answered


def _until(cfg, now: datetime) -> str:
    """An approved cut stays until another decision; the loader needs a date, so: the last competition day."""
    end = (cfg.get("strategy.end_of_window") or {}).get("flatten_date")
    return end if end and end >= now.date().isoformat() else next_trading_day(now.date()).isoformat()


def decide(root: Path, cfg, now: datetime, *, token: str | None = None, opener=urllib.request.urlopen) -> str:
    """Act on the approver's reply at this run. Returns a status, or "" when nothing changed.

    Before the deadline an approval applies at once and a `reject` drops the advice; the cut in force
    stays unless an approval replaces it. The first run after the deadline closes a recommendation that
    got no reply, which changes nothing but the record.
    """
    state = root / "state"
    held = held_cut(state, now.date())
    token = token if token is not None else os.environ.get("SLACK_BOT_TOKEN", "")
    answer_closed(state, cfg, now, token, opener)
    try:
        pending = json.loads((state / "overlay_pending.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if pending.get("session") != now.date().isoformat():
        (state / "overlay_pending.json").unlink(missing_ok=True)  # an earlier day's, never closed
        return ""
    choice, problem = _reply(pending, cfg, now.date(), token, opener)
    deadline = _deadline(cfg, now.date())
    if choice is None and now < deadline:
        return ""  # still waiting: the cut in force stays
    recommended, multiplier = pending["recommended"], None
    stays = f"the {held}% cut in force stays" if held else "the normal plan runs"
    if choice and choice[0] is not None:
        multiplier = recommended["risk_multiplier"] if choice[0] < 0 else choice[0]
        since = cut_since(state)
        same = held and round((1 - multiplier) * 100) == held
        (state / "overlay.json").write_text(json.dumps({**recommended, "risk_multiplier": multiplier,
                                                        "approved_by": choice[1], "approved_on": now.date().isoformat(),
                                                        "cut_since": since if same and since else now.date().isoformat(),
                                                        "expires": _until(cfg, now)}, indent=2), encoding="utf-8")
        outcome, status = "approved", f"approved: {_pct(multiplier)}"
    elif choice:
        outcome, status = "rejected", f"rejected: {stays}"
    else:
        outcome, status = "no_response", f"no reply before {at(deadline)}: {stays}"
        status = f"{problem}; {status}" if problem else status
    (state / "overlay_pending.json").unlink(missing_ok=True)
    _close(state, pending, now, "acted" if choice else "deadline")
    Journal(str(root / "logs")).decision(
        session_date=now.date(), actor="Operator", action="overlay_approval", reason=status, rule="approval.slack",
        inputs={"recommended_multiplier": recommended.get("risk_multiplier"), "approved_multiplier": multiplier,
                "held_cut_pct": held, "requested_at": pending.get("requested_at"),
                # kept so that the next morning's analyst can read yesterday's advice, even a rejected one
                "rationale": str(recommended.get("rationale", ""))[:600],
                "no_new_entry": recommended.get("no_new_entry", []), "approver": choice[1] if choice else None,
                "reply_ts": choice[2] if choice else None},
        outcome=outcome)
    if token and pending.get("ts") and pending.get("channel"):
        who = f"<@{choice[1]}>" if choice else ""
        sold = round((1 - multiplier) * 100) if multiplier is not None else 0
        if held:
            what = f"keep {sold}% of the funds as cash ({sold}% less risk)" if sold else f"end the {held}% cut (the normal plan)"
        else:
            what = f"sell {sold}% of the funds ({sold}% less risk)" if sold else "sell nothing (the normal plan)"
        tail = f"The {held}% cut in force stays." if held else "Nothing is sold: the normal plan runs."
        keeps = (", and it stays until you approve another amount (`approve 0` goes back to the normal plan)"
                 if sold else "")
        note = {"approved": f"✅ Approved by {who}: {what}. This run at {at(now)} uses it{keeps}.",
                "rejected": f"❎ Rejected by {who}. {tail}"}.get(outcome, f"⏱️ No reply before {at(deadline)}. {tail}")
        try:
            _slack("chat.postMessage", token, opener=opener,
                   body={"channel": pending["channel"], "thread_ts": pending["ts"], "text": note})
        except Exception:
            pass  # the decision is already journaled; a lost confirmation changes nothing
    return status
