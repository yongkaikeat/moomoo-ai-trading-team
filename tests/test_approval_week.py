"""Four trading days of the AI's advice and a person's Slack replies, run through the real code.

Each run does what tools/run_cloud_session.py does: approval.decide() at every run, and at the
03:45 and 08:45 ET pre-market runs decide() and then approval.request() with the AI's advice. The
fake Slack returns a reply only once its time has passed. The plan is the engine's own
load_risk_overlay() + apply_risk_overlay() on the normal plan.

    python -m tests.test_approval_week     # print the walkthrough
"""
from __future__ import annotations

import io
import json
import tempfile
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from strategy.engine import apply_risk_overlay, load_risk_overlay
from tests.test_approval import ME, cfg
from tools import approval

ET, SGT = ZoneInfo("America/New_York"), ZoneInfo("Asia/Singapore")
NORMAL = {"IEF": 0.135, "SGOV": 0.045, "SH": 0.135, "TLT": 0.135}
CHECKS = [time(h, m) for h in range(4, 11) for m in (0, 30) if (h, m) <= (10, 30)]
RUNS = sorted(CHECKS + [time(3, 45), time(8, 45)])
MON, TUE, WED, THU = (date(2026, 11, d) for d in (16, 17, 18, 19))

# The AI's advice at each pre-market run: (risk_multiplier, no_new_entry, reason).
ADVICE = {
    (MON, "03:45"): (0.6, [], "Fed minutes overnight were hawkish; long-term bonds such as TLT are at risk."),
    (MON, "08:45"): (0.6, [], "Confirm: the 08:30 data did not change the picture."),
    (TUE, "03:45"): (0.6, [], "Continue the 40% cut in force since Monday: the Fed risk is still there."),
    (TUE, "08:45"): (0.8, [], "Change to 20%: inflation came in as expected, so the risk is smaller."),
    (WED, "03:45"): (1.0, [], "End the 20% cut: the reason for it has passed."),
    (WED, "08:45"): (1.0, [], "End the 20% cut: nothing new since this morning."),
    (THU, "03:45"): (0.7, ["TLT"], "A weak bond auction is due; cut 30% and buy no more TLT."),
    (THU, "08:45"): (1.0, [], "End the 30% cut: the auction worries eased overnight."),
}
# The person's replies: (day, thread, time, text). "early" is the 03:45 thread, "update" the 08:45 one.
REPLIES = [
    (MON, "early", "04:10", "approve"),
    (TUE, "update", "09:20", "approve"),
    (WED, "early", "04:50", "reject"),
    (THU, "early", "04:05", "approve 50"),
    (THU, "early", "04:20", "approve 30"),     # changes the mind before a run acts: the last one counts
    (THU, "early", "05:10", "reject"),         # after the 04:30 run acted: closed; the 05:30 run says so
    (THU, "update", "09:40", "approve 0"),     # after the 09:30 run, before 09:55: the 10:00 run acts
]


def at(day: date, hhmm: str) -> datetime:
    return datetime.combine(day, time.fromisoformat(hhmm), tzinfo=ET)


class Slack:
    """Slack as the code sees it: posts get a time stamp; a reply exists only once its time has passed."""

    def __init__(self):
        self.clock, self.posts, self.threads = None, [], {}

    def __call__(self, request, timeout):
        url = request.full_url
        if "conversations.history" in url:
            return io.BytesIO(json.dumps({"ok": True, "messages": []}).encode())
        if "conversations.replies" in url:
            parent = url.split("ts=")[1].split("&")[0]
            day, thread = self.threads[parent]
            replies = [{"user": ME, "text": text, "ts": f"{at(d, hhmm).timestamp():.6f}"}
                       for d, t, hhmm, text in REPLIES if (d, t) == (day, thread) and at(d, hhmm) <= self.clock]
            return io.BytesIO(json.dumps({"ok": True, "messages": [{"ts": parent, "bot_id": "B"}, *replies]}).encode())
        body = json.loads(request.data)
        stamp = f"{self.clock.timestamp() + len(self.posts) / 1000:.6f}"
        self.posts.append((self.clock, body))
        if "thread_ts" not in body:
            self.threads[stamp] = (self.clock.date(), "early" if self.clock.hour < 8 else "update")
        return io.BytesIO(json.dumps({"ok": True, "ts": stamp}).encode())


def cut_now(root: Path, day: date) -> dict:
    overlay = load_risk_overlay(root / "state" / "overlay.json", day)
    plan = apply_risk_overlay(NORMAL, overlay)
    return {"cut": approval.held_cut(root / "state", day), "since": approval.cut_since(root / "state"),
            "no_new_buys": list(overlay.no_new_entry), "plan": {s: round(w * 100, 2) for s, w in plan.items()}}


def run_week(root: Path) -> list[dict]:
    (root / "state").mkdir(parents=True)
    (root / "logs").mkdir()
    (root / "state" / "target_weights.json").write_text(json.dumps({"desired": NORMAL, "normal": NORMAL}))
    (root / "logs" / "equity.csv").write_text("session,ts,nav\n2026-11-13,x,100000\n")
    slack, config, events = Slack(), cfg(), []
    for day in (MON, TUE, WED, THU):
        for run in RUNS:
            now = datetime.combine(day, run, tzinfo=ET)
            slack.clock, before = now, len(slack.posts)
            status = approval.decide(root, config, now, token="xoxb-test", opener=slack)
            advice = ADVICE.get((day, run.strftime("%H:%M")))
            if advice:
                multiplier, blocked, reason = advice
                (root / "advice.json").write_text(json.dumps({
                    "risk_multiplier": multiplier, "no_new_entry": blocked, "rationale": reason,
                    "sources": ["https://example.test/news"], "confidence": 0.6, "expires": day.isoformat()}))
                asked = approval.request(root / "advice.json", root, config, now, token="xoxb-test", opener=slack)
                status = f"{status}; then {asked}" if status else asked
            for path in (root / "state").glob("*.json"):  # the cloud snapshot's own rule (validate_files)
                assert isinstance(json.loads(path.read_text()), dict), f"{path.name} at {now:%a %H:%M} is not an object"
            posts = [body for _, body in slack.posts[before:]]
            if status or posts:
                events.append({"day": day, "time": now, "status": status, "posts": posts, **cut_now(root, day)})
    return events


def line(post: dict) -> str:
    text = post["text"]
    if "thread_ts" in post:
        return "  thread: " + text
    head, recommends = text.splitlines()[0], next(t for t in text.splitlines() if t.startswith("➡️"))
    return f"  Slack: {head.split('·')[-1].strip(' *')} — {recommends[3:].strip()}"


def show(events: list[dict]) -> str:
    out, last = [], None
    for e in events:
        if e["day"] != last:
            out.append(f"\n{e['day']:%A %d %b}")
            last = e["day"]
        cut = f"{e['cut']}% cut since {e['since']}" if e["cut"] else "normal plan"
        blocked = f", no new buys of {', '.join(e['no_new_buys'])}" if e["no_new_buys"] else ""
        out.append(f"{e['time']:%H:%M} ET ({e['time'].astimezone(SGT):%H:%M} SGT)  {e['status'] or '—'}")
        out += [line(p) for p in e["posts"]]
        out.append(f"  in force after this run: {cut}{blocked}; plan {e['plan']}")
    return "\n".join(out)


def test_four_days_of_advice_and_replies_behave_as_documented(tmp_path):
    events = run_week(tmp_path)
    when = {(e["day"], f"{e['time']:%H:%M}"): e for e in events}
    text = lambda key: "\n".join(p["text"] for p in when[key]["posts"])  # noqa: E731

    # Monday: approved at 04:10, applied by the 04:30 check; no reply to the 08:45 confirmation keeps it.
    assert (MON, "04:00") not in when and when[(MON, "04:30")]["status"] == "approved: 40% less risk"
    assert when[(MON, "04:30")]["plan"]["TLT"] == 8.1 and when[(MON, "10:00")]["cut"] == 40
    assert "no reply before 09:55" in when[(MON, "10:00")]["status"]
    # Tuesday: the early advice names the cut in force since Monday; the update replaces it unanswered.
    assert "selling 40% of the funds (40% less risk than the normal plan)" in text((MON, "03:45"))
    assert "continuing the 40% cut in force since Mon 16 Nov" in text((TUE, "03:45"))
    assert "🔁 Replaced by the update at 08:45" in text((TUE, "08:45"))
    assert (when[(TUE, "09:30")]["cut"], when[(TUE, "09:30")]["since"]) == (20, "2026-11-17")
    # Wednesday: reject and no reply both keep the 20% cut; nothing changes.
    assert when[(WED, "05:00")]["status"] == "rejected: the 20% cut in force stays"
    assert (when[(WED, "10:00")]["cut"], when[(WED, "10:00")]["since"]) == (20, "2026-11-17")
    # Thursday: the last reply before a run counts; a reply after the run acted does not; approve 0 ends it.
    assert (when[(THU, "04:30")]["cut"], when[(THU, "04:30")]["no_new_buys"]) == (30, ["TLT"])
    late = when[(THU, "05:30")]  # the 05:10 reject came after the 04:30 run acted: answered, nothing changes
    assert late["status"] == "" and late["cut"] == 30
    assert late["posts"][0]["text"].startswith("🔒 Your reply changed nothing: a run already acted on this recommendation")
    assert when[(THU, "10:00")]["status"] == "approved: the normal plan"
    assert when[(THU, "10:00")]["cut"] == 0 and when[(THU, "10:00")]["plan"] == {s: w * 100 for s, w in NORMAL.items()}
    rows = [json.loads(r) for r in (tmp_path / "logs" / "decisions.jsonl").read_text().splitlines()]
    assert [r["outcome"] for r in rows] == ["approved", "no_response", "approved", "rejected", "no_response",
                                            "approved", "approved"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        print(show(run_week(Path(folder))))
