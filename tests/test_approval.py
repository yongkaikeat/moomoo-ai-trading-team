import io
import json
from copy import deepcopy
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import settings
from tests import helpers
from tools import approval

ET = ZoneInfo("America/New_York")
PRE, TRADE = datetime(2026, 11, 19, 8, 50, tzinfo=ET), datetime(2026, 11, 19, 10, 0, tzinfo=ET)
ME, OTHER = "U_ME", "U_OTHER"
ADVICE = {"risk_multiplier": 0.75, "no_new_entry": ["TLT"], "rationale": "Fed minutes <hawkish>",
          "sources": ["https://example.test/a"], "confidence": 0.6, "expires": "2026-11-19"}


def cfg():
    raw = deepcopy(helpers.cfg().raw)
    raw["approval"] = {"deadline_et": "09:55", "slack_channel_id": "C1", "approver_user_ids": [ME]}
    return settings.Config(raw=raw, path=None)


def ts(hour, minute):
    return f"{datetime(2026, 11, 19, hour, minute, tzinfo=ET).timestamp():.6f}"


class Slack:
    def __init__(self, replies=(), fail=False, channel=()):
        self.posts, self.replies, self.channel, self.fail = [], list(replies), list(channel), fail

    def __call__(self, request, timeout):
        if self.fail:
            raise OSError("slack down")
        if "conversations.history" in request.full_url:
            return io.BytesIO(json.dumps({"ok": True, "messages": self.channel}).encode())
        if "conversations.replies" in request.full_url:
            parent = {"ts": ts(8, 51), "bot_id": "B1", "text": "recommendation"}
            return io.BytesIO(json.dumps({"ok": True, "messages": [parent, *self.replies]}).encode())
        self.posts.append(json.loads(request.data))
        return io.BytesIO(json.dumps({"ok": True, "ts": ts(8, 51)}).encode())


def asked(tmp_path, advice=ADVICE):
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "state" / "overlay.json").write_text('{"approved": "yesterday"}')  # stays until the 10:00 decision
    (tmp_path / "advice.json").write_text(json.dumps(advice))
    slack = Slack()
    status = approval.request(tmp_path / "advice.json", tmp_path, cfg(), PRE, token="xoxb-test", opener=slack)
    return status, slack


def decided(tmp_path, replies=(), fail=False, channel=()):
    slack = Slack(replies, fail, channel)
    status = approval.decide(tmp_path, cfg(), TRADE, token="xoxb-test", opener=slack)
    applied = tmp_path / "state" / "overlay.json"
    rows = [json.loads(line) for line in (tmp_path / "logs" / "decisions.jsonl").read_text().splitlines()]
    cut = json.loads(applied.read_text()) if applied.exists() else {}
    return status, (cut if "risk_multiplier" in cut else None), rows[-1], slack


def reply(text, user=ME, at=(9, 30)):
    return {"user": user, "text": text, "ts": ts(*at)}


def test_pre_market_keeps_the_advice_as_a_recommendation_and_asks_in_slack(tmp_path):
    status, slack = asked(tmp_path)
    assert status == "awaiting approval"
    # The new advice is only a recommendation; yesterday's approved cut stays until the 10:00 decision.
    assert json.loads((tmp_path / "state" / "overlay.json").read_text()) == {"approved": "yesterday"}
    pending = json.loads((tmp_path / "state" / "overlay_pending.json").read_text())
    assert pending["ts"] == ts(8, 51) and pending["recommended"]["risk_multiplier"] == 0.75
    text = slack.posts[0]["text"]
    assert "25% less risk" in text and "no new buys of TLT" in text and "&lt;hawkish&gt;" in text
    assert text.startswith("🔎 *Research agent (AI) · Thu 19 Nov · update before the market opens*")
    assert "research analyst on Qoder Cloud, run at 08:50 New York time (21:50 UTC+8)" in text
    assert "The first run after your reply uses it" in text
    assert "`approve 30`" in text and "before 09:55" in text and "<https://example.test/a|news 1>" in text


def test_without_a_bot_token_nothing_can_be_approved(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "advice.json").write_text(json.dumps(ADVICE))
    assert approval.request(tmp_path / "advice.json", tmp_path, cfg(), PRE, token="") == \
        "Slack bot not set up: it cannot be approved"
    status, applied, row, _ = decided(tmp_path)
    assert applied is None and row["outcome"] == "no_response"


def test_invalid_advice_is_never_offered(tmp_path):
    status, slack = asked(tmp_path, {**ADVICE, "risk_multiplier": 0.33})
    assert status.startswith("no advice to approve") and slack.posts == []
    assert not (tmp_path / "state" / "overlay_pending.json").exists()


@pytest.mark.parametrize("text, multiplier", [("approve", 0.75), ("Approve 30%", 0.7), ("approve 100", 0.0),
                                              ("approve 0", 1.0)])
def test_an_approval_applies_the_ai_or_the_persons_cut(tmp_path, text, multiplier):
    asked(tmp_path)
    status, applied, row, slack = decided(tmp_path, [reply(text)])
    assert applied["risk_multiplier"] == multiplier and applied["approved_by"] == ME
    assert applied["expires"] == "2026-12-10"  # stays until another decision (the loader needs a date)
    assert row["action"] == "overlay_approval" and row["outcome"] == "approved"
    assert row["inputs"]["recommended_multiplier"] == 0.75 and row["inputs"]["approved_multiplier"] == multiplier
    assert slack.posts[-1]["thread_ts"] == ts(8, 51) and "Approved by <@U_ME>" in slack.posts[-1]["text"]


@pytest.mark.parametrize("replies, outcome", [
    ([], "no_response"),
    ([reply("reject")], "rejected"),
    ([reply("approve", user=OTHER)], "no_response"),           # not an approver
    ([reply("approve", at=(9, 56))], "no_response"),           # after the deadline
    ([reply("approve 33"), reply("sure, go"), reply("reject 30")], "no_response"),  # not valid replies
    ([reply("approve", at=(9, 0)), reply("reject", at=(9, 10))], "rejected"),      # the last one counts
])
def test_anything_but_a_timely_approval_keeps_the_normal_plan(tmp_path, replies, outcome):
    asked(tmp_path)
    status, applied, row, _ = decided(tmp_path, replies)
    assert applied is None and row["outcome"] == outcome


def test_slack_down_or_an_old_recommendation_changes_nothing(tmp_path):
    asked(tmp_path)
    status, applied, row, _ = decided(tmp_path, fail=True)
    assert applied is None and "Slack could not be read" in status and row["outcome"] == "no_response"
    pending = tmp_path / "state" / "overlay_pending.json"
    assert not pending.exists()  # the first run after the deadline closes it, whatever Slack did
    pending.write_text(json.dumps({"session": "2026-11-18", "ts": ts(8, 51), "channel": "C1", "recommended": ADVICE}))
    assert approval.decide(tmp_path, cfg(), TRADE, token="xoxb-test", opener=Slack([reply("approve")])) == ""
    assert not pending.exists()  # an earlier day's recommendation is dropped; a reply to it does not count


def test_a_reply_in_the_channel_and_copied_formatting_still_count(tmp_path):
    assert approval.parse("`approve 30`") == 0.7 and approval.parse("*Approve*.") == -1.0
    assert approval.parse("<#C0CJ2F83SEB> approve") == -1.0 and approval.parse("<@U0CK1UT9B0W> approve 50") == 0.5
    asked(tmp_path)
    # Seen on 2026-11-19: the operator answered in the channel, not in the thread.
    status, applied, row, _ = decided(tmp_path, channel=[reply("`approve 30`"), reply("approve 30", user=OTHER, at=(9, 40))])
    assert applied["risk_multiplier"] == 0.7 and row["inputs"]["approver"] == ME


def test_the_request_says_what_the_cut_does_to_the_money_in_plain_words(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()
    (tmp_path / "state" / "target_weights.json").write_text(json.dumps({"desired": {"TLT": 0.25, "SH": 0.15}}))
    (tmp_path / "logs" / "equity.csv").write_text("session,ts,nav\n2026-11-18,x,100000\n")
    effect = approval.money_effect(tmp_path, 0.75)
    assert "sell about $10,000 of the $40,000 in funds" in effect  # 25% of 40% of $100,000
    assert "TLT: US government bonds, long term" in effect and "`approve 30` sells 30% (about $12,000)" in effect
    assert "`approve 100` sells everything ($40,000)" in effect
    assert "sell about $4,000" in approval.money_effect(tmp_path, 0.9)  # any cut trades, even under the 2% drift
    assert approval.money_effect(tmp_path, 1.0).startswith("💵 *What it would do:* nothing")
    assert approval.money_effect(tmp_path / "missing", 0.75) == ""  # no data, no invented numbers


def test_every_time_in_the_request_names_both_time_zones(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()
    (tmp_path / "state" / "target_weights.json").write_text(json.dumps({"desired": {"TLT": 0.25, "SH": 0.15}}))
    (tmp_path / "logs" / "equity.csv").write_text("session,ts,nav\n2026-11-18,x,100000\n")
    (tmp_path / "advice.json").write_text(json.dumps(ADVICE))
    slack = Slack()
    approval.request(tmp_path / "advice.json", tmp_path, cfg(), PRE, token="xoxb-test", opener=slack)
    text = slack.posts[0]["text"]
    assert "at the first run after your reply, sell about" in text
    assert "It stays in force until you approve another amount." in text
    assert "before 09:55 New York time (22:55 UTC+8)" in text and "21:50 UTC+8" in text
    assert not __import__("re").search(r"\d{2}:\d{2}(?! New York time| UTC\+8)", text)  # no bare time


def test_the_request_reads_recommends_then_why_then_what_it_would_do(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()
    (tmp_path / "state" / "target_weights.json").write_text(json.dumps({"desired": {"TLT": 0.25}}))
    (tmp_path / "logs" / "equity.csv").write_text("session,ts,nav\n2026-11-18,x,100000\n")
    (tmp_path / "advice.json").write_text(json.dumps(ADVICE))
    slack = Slack()
    approval.request(tmp_path / "advice.json", tmp_path, cfg(), PRE, token="xoxb-test", opener=slack)
    text = slack.posts[0]["text"]
    order = ["*Recommends", "🧠 *Why, in the AI's words:*", "📰 *Sources it cited:*", "💵 *What it would do:*", "*Your decision."]
    assert [text.index(part) for part in order] == sorted(text.index(part) for part in order)


def test_a_long_reason_is_shortened_so_slack_never_splits_the_request(tmp_path):
    # 24 Nov: a 4,200-character request became two Slack messages; the reply under the first was never read.
    (tmp_path / "state").mkdir()
    (tmp_path / "advice.json").write_text(json.dumps({**ADVICE, "rationale": "Rates & bonds fall. " * 300}))
    slack = Slack()
    approval.request(tmp_path / "advice.json", tmp_path, cfg(), PRE, token="xoxb-test", opener=slack)
    text = slack.posts[0]["text"]
    assert len(text) <= approval.SLACK_TEXT_LIMIT
    assert "words:* Rates &amp; bonds fall." in text and "…\n📰" in text and "\x00" not in text
    assert text.endswith("runs come every 30 minutes.") and "`reject`" in text


def test_an_approved_cut_stays_until_another_approval(tmp_path):
    """No reply keeps the decision in force: Thursday's 40% holds on Friday and after the weekend."""
    from datetime import date
    from strategy.engine import load_risk_overlay
    asked(tmp_path)
    decided(tmp_path, [reply("approve 40")])                       # Thursday 10:00: 40% less risk
    applied = tmp_path / "state" / "overlay.json"
    friday = load_risk_overlay(applied, date(2026, 11, 20))
    assert not friday.default_fallback and friday.risk_multiplier == 0.6  # Friday 05:00-09:30 keep the cut
    (tmp_path / "advice.json").write_text(json.dumps({**ADVICE, "expires": "2026-11-20"}))
    approval.request(tmp_path / "advice.json", tmp_path, cfg(), PRE.replace(day=20), token="xoxb-test", opener=Slack())
    assert applied.exists()                                         # Friday 08:45 does not end it
    approval.decide(tmp_path, cfg(), TRADE.replace(day=20), token="xoxb-test", opener=Slack())
    assert load_risk_overlay(applied, date(2026, 11, 23)).risk_multiplier == 0.6  # no reply: it stays


def test_the_next_trading_day_skips_weekends_and_thanksgiving():
    from datetime import date
    assert approval.next_trading_day(date(2026, 11, 20)) == date(2026, 11, 23)
    assert approval.next_trading_day(date(2026, 11, 25)) == date(2026, 11, 27)


def friday_after_approving_40(tmp_path, advice):
    """Thursday's 40% cut holds; Friday's saved plan is already cut, its `normal` is not."""
    asked(tmp_path)
    decided(tmp_path, [reply("approve 40")])
    (tmp_path / "state" / "target_weights.json").write_text(json.dumps(
        {"desired": {"TLT": 0.15, "SH": 0.09}, "normal": {"TLT": 0.25, "SH": 0.15}}))
    (tmp_path / "logs" / "equity.csv").write_text("session,ts,nav\n2026-11-19,x,100000\n")
    (tmp_path / "advice.json").write_text(json.dumps({**advice, "expires": "2026-11-20"}))
    slack = Slack()
    approval.request(tmp_path / "advice.json", tmp_path, cfg(), PRE.replace(day=20), token="xoxb-test", opener=slack)
    return slack.posts[0]["text"]


def test_the_next_day_message_measures_from_the_normal_plan_and_says_reject_keeps_the_cut(tmp_path):
    text = friday_after_approving_40(tmp_path, {**ADVICE, "risk_multiplier": 0.6})
    assert "nothing new: the 40% cut continues" in text and "Today 40% of the funds is already cash" in text
    assert "measured from the normal plan ($40,000 in funds)" in text  # not the cut $24,000
    assert "`reject` or no reply keeps the 40% cut. `approve 0` ends it" in text and "buys back about $16,000" in text
    assert "`reject` (keep the 40% cut in force). No reply also keeps it." in text
    text = friday_after_approving_40(tmp_path, ADVICE)  # the AI now advises 25%
    assert "buy back about $6,000, so 25% of the funds stays as cash" in text


def test_a_reject_the_next_day_keeps_the_cut_in_force_and_its_start_date(tmp_path):
    friday_after_approving_40(tmp_path, ADVICE)
    slack = Slack([reply("reject", at=(9, 30))])
    status = approval.decide(tmp_path, cfg(), TRADE.replace(day=20), token="xoxb-test", opener=slack)
    row = json.loads((tmp_path / "logs" / "decisions.jsonl").read_text().splitlines()[-1])
    assert status == "rejected: the 40% cut in force stays" and row["inputs"]["held_cut_pct"] == 40
    assert slack.posts[-1]["text"] == "❎ Rejected by <@U_ME>. The 40% cut in force stays."
    kept = json.loads((tmp_path / "state" / "overlay.json").read_text())
    assert (kept["risk_multiplier"], kept["cut_since"], kept["expires"]) == (0.6, "2026-11-19", "2026-12-10")


def test_no_recommendation_the_next_day_changes_nothing(tmp_path):
    friday_after_approving_40(tmp_path, ADVICE)
    (tmp_path / "state" / "overlay_pending.json").unlink()  # Friday's AI gave no valid advice
    assert approval.decide(tmp_path, cfg(), TRADE.replace(day=20), token="") == ""
    assert json.loads((tmp_path / "state" / "overlay.json").read_text())["risk_multiplier"] == 0.6


EARLY = datetime(2026, 11, 19, 3, 50, tzinfo=ET)


def early_check(tmp_path, replies=(), at=(6, 0)):
    """A safety check before the open: it acts on a reply at once, and is never final."""
    slack = Slack(replies)
    status = approval.decide(tmp_path, cfg(), datetime(2026, 11, 19, *at, tzinfo=ET), token="xoxb-test", opener=slack)
    applied = tmp_path / "state" / "overlay.json"
    return status, (json.loads(applied.read_text()) if applied.exists() else None), slack


def test_the_early_recommendation_says_it_comes_before_pre_market_trading(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "advice.json").write_text(json.dumps(ADVICE))
    slack = Slack()
    approval.request(tmp_path / "advice.json", tmp_path, cfg(), EARLY, token="xoxb-test", opener=slack)
    assert slack.posts[0]["text"].startswith("🔎 *Research agent (AI) · Thu 19 Nov · early recommendation, before pre-market trading*")


def test_an_approval_acts_at_the_first_run_after_the_reply(tmp_path):
    asked(tmp_path)
    assert early_check(tmp_path, at=(5, 30))[0] == ""  # no reply yet: nothing changes, it keeps waiting
    assert (tmp_path / "state" / "overlay_pending.json").exists()
    status, applied, slack = early_check(tmp_path, [reply("approve 30", at=(5, 40))], at=(6, 0))
    assert status == "approved: 30% less risk" and applied["approved_on"] == "2026-11-19"
    assert "This run at 06:00 New York time (19:00 UTC+8) uses it" in slack.posts[-1]["text"]
    assert not (tmp_path / "state" / "overlay_pending.json").exists()


def test_a_reject_before_the_open_keeps_the_cut_through_10(tmp_path):
    friday_after_approving_40(tmp_path, ADVICE)  # Thursday's 40% holds; Friday's advice waits
    slack = Slack([reply("reject", at=(6, 10))])
    status = approval.decide(tmp_path, cfg(), datetime(2026, 11, 20, 6, 30, tzinfo=ET), token="xoxb-test", opener=slack)
    assert status == "rejected: the 40% cut in force stays"
    approval.decide(tmp_path, cfg(), TRADE.replace(day=20), token="xoxb-test", opener=Slack())
    assert json.loads((tmp_path / "state" / "overlay.json").read_text())["risk_multiplier"] == 0.6  # kept past 10:00


def test_the_0845_update_replaces_the_early_approval_only_if_approved(tmp_path):
    asked(tmp_path)
    early_check(tmp_path, [reply("approve 30", at=(5, 40))])           # early cut: 30%
    (tmp_path / "state" / "target_weights.json").write_text(json.dumps({"normal": {"TLT": 0.25, "SH": 0.15}}))
    (tmp_path / "logs" / "equity.csv").write_text("session,ts,nav\n2026-11-18,x,100000\n")
    (tmp_path / "advice.json").write_text(json.dumps({**ADVICE, "risk_multiplier": 0.5}))
    slack = Slack()
    approval.request(tmp_path / "advice.json", tmp_path, cfg(), PRE, token="xoxb-test", opener=slack)
    text = slack.posts[0]["text"]
    assert "the cut you approved this morning" in text and "`reject` or no reply keeps the 30% cut" in text
    status, applied, row, _ = decided(tmp_path, [])                     # 10:00, no reply to the update
    assert applied["risk_multiplier"] == 0.7 and "the 30% cut in force stays" in status
    assert approval.decide(tmp_path, cfg(), TRADE.replace(minute=30), token="") == ""


def test_the_0845_update_can_withdraw_the_early_cut(tmp_path):
    asked(tmp_path)
    early_check(tmp_path, [reply("approve 30", at=(5, 40))])
    (tmp_path / "advice.json").write_text(json.dumps({**ADVICE, "risk_multiplier": 1.0, "no_new_entry": []}))
    approval.request(tmp_path / "advice.json", tmp_path, cfg(), PRE, token="xoxb-test", opener=Slack())
    status, applied, *_ = early_check(tmp_path, [reply("approve", at=(9, 0))], at=(9, 30))
    assert applied["risk_multiplier"] == 1.0  # the person approved the withdrawal: the normal plan


def test_no_change_advice_is_still_posted_and_the_person_can_choose_a_cut(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "advice.json").write_text(json.dumps({**ADVICE, "risk_multiplier": 1.0, "no_new_entry": []}))
    slack = Slack()
    status = approval.request(tmp_path / "advice.json", tmp_path, cfg(), EARLY, token="xoxb-test", opener=slack)
    text = slack.posts[0]["text"]
    assert status == "awaiting approval" and "*Recommends no change: keep the normal plan*" in text
    assert "`approve 30` if you want less risk anyway" in text and "No reply means no change" in text
    status, applied, *_ = early_check(tmp_path, [reply("approve 30", at=(3, 55))], at=(4, 0))
    assert status == "approved: 30% less risk" and applied["risk_multiplier"] == 0.7


def test_an_invalid_update_leaves_the_early_recommendation_open(tmp_path):
    asked(tmp_path)  # the early recommendation waits
    (tmp_path / "advice.json").write_text(json.dumps({**ADVICE, "risk_multiplier": 0.33}))
    status = approval.request(tmp_path / "advice.json", tmp_path, cfg(), PRE, token="xoxb-test", opener=Slack())
    assert "the earlier recommendation still waits for a reply" in status
    status, applied, *_ = early_check(tmp_path, [reply("approve", at=(9, 0))], at=(9, 30))
    assert applied["risk_multiplier"] == 0.75


def test_the_update_closes_the_early_thread_and_the_decision_keeps_the_reason(tmp_path):
    status, slack = asked(tmp_path)  # the early recommendation, thread ts 08:51 in this fake
    approval.request(tmp_path / "advice.json", tmp_path, cfg(), PRE.replace(minute=55), token="xoxb-test", opener=slack)
    note = slack.posts[-1]
    assert note["thread_ts"] == ts(8, 51) and note["text"].startswith("🔁 Replaced by the update at 08:55 New York time")
    status, applied, row, _ = decided(tmp_path, [reply("reject")])
    assert row["inputs"]["rationale"] == "Fed minutes <hawkish>" and row["inputs"]["requested_at"].startswith("2026-11-19T08:55")


def test_with_a_cut_in_force_the_request_says_continue_end_or_change_it(tmp_path):
    same = friday_after_approving_40(tmp_path, {**ADVICE, "risk_multiplier": 0.6})
    assert "*Recommends continuing the 40% cut in force since Thu 19 Nov (40% less risk than the normal plan)" in same
    assert "`approve 0` (back to the normal plan at the next run)" in same and "`approve 40` (continue" not in same
    assert "`reject` (keep the 40% cut in force). No reply also keeps it." in same
    change = friday_after_approving_40(tmp_path, ADVICE)
    assert "*Recommends changing the 40% cut in force since Thu 19 Nov to 25%" in change
    assert "`approve 40` (continue the 40% cut)" in change and "measured from the normal plan" in change
    end = friday_after_approving_40(tmp_path, {**ADVICE, "risk_multiplier": 1.0, "no_new_entry": []})
    assert "*Recommends ending the 40% cut in force since Thu 19 Nov: back to the normal plan" in end


def test_continuing_the_same_cut_keeps_its_start_date_and_a_new_amount_starts_a_new_one(tmp_path):
    friday_after_approving_40(tmp_path, ADVICE)
    approval.decide(tmp_path, cfg(), TRADE.replace(day=20), token="xoxb-test", opener=Slack([reply("approve 40")]))
    assert json.loads((tmp_path / "state" / "overlay.json").read_text())["cut_since"] == "2026-11-19"
    friday_after_approving_40(tmp_path, ADVICE)
    approval.decide(tmp_path, cfg(), TRADE.replace(day=20), token="xoxb-test", opener=Slack([reply("approve 25")]))
    assert json.loads((tmp_path / "state" / "overlay.json").read_text())["cut_since"] == "2026-11-20"


def test_a_late_reply_in_a_closed_thread_is_answered_once_and_changes_nothing(tmp_path):
    asked(tmp_path)  # thread ts 08:51 in this fake
    early_check(tmp_path, [reply("approve 30", at=(5, 40))])             # 06:00 acts: the thread closes
    slack = Slack([reply("approve 30", at=(5, 40)), reply("reject", at=(6, 10)), reply("thanks", at=(6, 12))])
    for minute in (30, 59):                                              # two later runs
        approval.decide(tmp_path, cfg(), datetime(2026, 11, 19, 6, minute, tzinfo=ET), token="xoxb-test", opener=slack)
    notes = [p["text"] for p in slack.posts]
    assert notes == ["🔒 Your reply changed nothing: a run already acted on this recommendation. To change the cut, "
                     "reply to the next recommendation (the AI posts at 03:45 and 08:45 New York time)."]
    assert json.loads((tmp_path / "state" / "overlay.json").read_text())["risk_multiplier"] == 0.7
    from tools.cloud_checkpoint import allowed_path
    assert allowed_path("state/overlay_closed.json")  # the cloud snapshot keeps it between runs
