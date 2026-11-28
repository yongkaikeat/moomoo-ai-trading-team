"""The MCP transport: payload translation, paging, paper guard, rate-limit retry.

No network: `_rpc` is replaced with a recorded-response fake, so these tests pin the
contract with the verified Moomoo tool schemas in agent_config/mcp_tools.json.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from broker.moomoo_mcp_client import MoomooMcpClient, MoomooMcpError, to_bare, to_code
from settings import ConfigError
from tests import helpers

TOOL_MAP = json.loads(Path("agent_config/mcp_tools.json").read_text(encoding="utf-8"))


class FakeRpc:
    """Queue of replies keyed by tool name; records every call it was given."""

    def __init__(self, **replies):
        self.replies = {k: list(v) for k, v in replies.items()}
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, method: str, params: dict) -> dict:
        name = params["name"]
        self.calls.append((name, params["arguments"]))
        if name not in self.replies or not self.replies[name]:
            raise AssertionError(f"unexpected tool call {name} {params['arguments']}")
        payload = self.replies[name].pop(0)
        return {"content": [{"type": "text", "text": json.dumps(payload)}]}


def _client(tmp_path, rpc, cancel_after: float = 0.0, **overrides) -> MoomooMcpClient:
    config = helpers.cfg()
    # Waiting for a rest is the default in production and never in the suite: tests say
    # how long to wait explicitly, so the suite stays instant.
    config.raw["execution"]["cancel_after_seconds"] = cancel_after
    options = {"min_interval_seconds": 0.0, "sleep": lambda _s: None}
    options.update(overrides)
    client = MoomooMcpClient(
        cfg=config,
        tool_map=dict(TOOL_MAP),
        token_path=tmp_path / "token.json",
        acc_id="4866255",
        market_id=100,
        **options,
    )
    client._rpc = rpc  # type: ignore[method-assign]
    return client


def _kline(day: date, close: float = 100.0) -> dict:
    return {
        "date": int(day.strftime("%Y%m%d")),
        "open": close,
        "high": close + 1,
        "low": close - 1,
        "close": close,
        "volume": 1000,
    }


# ------------------------------------------------------------------ symbols
def test_symbol_prefix_roundtrip():
    assert to_code("spy") == "US.SPY"
    assert to_code("US.SPY") == "US.SPY"
    assert to_code("SPY", "HK") == "HK.SPY"
    assert to_bare("US.SPY") == "SPY"
    assert to_bare("SPY") == "SPY"


def test_unknown_tool_is_refused_not_guessed(tmp_path):
    client = _client(tmp_path, FakeRpc())
    with pytest.raises(MoomooMcpError, match="refusing to guess"):
        client("market_order_buy", {"symbol": "SPY"})


def test_required_capabilities_must_be_mapped(tmp_path):
    path = tmp_path / "mcp_tools.json"
    path.write_text(json.dumps({"quotes": "quote_market_snapshot"}), encoding="utf-8")
    with pytest.raises(MoomooMcpError, match="missing required capabilities"):
        MoomooMcpClient.from_config(helpers.cfg(), path)


def test_the_token_path_can_be_injected_by_the_environment(tmp_path, monkeypatch):
    """A cloud agent gets the token at a mount point, not by editing config.yaml."""
    mounted = tmp_path / "tok.json"
    mounted.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("MOOMOO_TOKEN_FILE", str(mounted))
    config = helpers.cfg()
    config.raw["moomoo"]["token_file"] = "~/definitely-not-here.json"
    client = MoomooMcpClient.from_config(config, Path("agent_config/mcp_tools.json"))
    assert client.token_path == mounted


# ------------------------------------------------------------------- quotes
def test_the_token_can_arrive_inline_when_there_is_no_file(tmp_path, monkeypatch):
    """A cloud sandbox has no token file: the grant comes in through the environment."""
    monkeypatch.setenv("MOOMOO_TOKEN_JSON", json.dumps({"token": {"access_token": "a.b.c"}}))
    config = helpers.cfg()
    config.raw["moomoo"]["token_file"] = "~/definitely-not-here.json"
    client = MoomooMcpClient.from_config(config, Path("agent_config/mcp_tools.json"))
    assert client._load_token()["token"]["access_token"] == "a.b.c"


def test_quotes_send_prefixed_codes_and_return_bare_symbols(tmp_path):
    rpc = FakeRpc(
        quote_market_snapshot=[
            {
                "ret_code": 0,
                "data": {
                    "snapshot_list": [
                        {"code": "US.SPY", "bid_price": 739.9, "ask_price": 740.1, "last_price": 740.0},
                        {"code": "US.SH", "bid_price": 33.5, "ask_price": 33.6, "last_price": 33.55},
                    ]
                },
            }
        ]
    )
    client = _client(tmp_path, rpc)
    payload = client("quote_market_snapshot", {"symbols": ["SPY", "SH"]})

    assert rpc.calls == [("quote_market_snapshot", {"code_list": ["US.SPY", "US.SH"]})]
    assert [row["symbol"] for row in payload["data"]] == ["SPY", "SH"]
    assert payload["data"][0]["bid_price"] == 739.9


# --------------------------------------------------------------------- bars
def test_daily_bars_pages_backwards_to_reach_the_requested_lookback(tmp_path):
    day = date(2026, 11, 16)
    newest = [_kline(day - timedelta(days=i), 100 + i) for i in range(369, -1, -1)]  # 370 rows
    older = [_kline(day - timedelta(days=i), 90 + i) for i in range(399, 369, -1)]  # 30 rows
    rpc = FakeRpc(
        quote_history_kline=[
            {"ret_code": 0, "data": {"kline_list": newest}},
            {"ret_code": 0, "data": {"kline_list": older}},
        ]
    )
    client = _client(tmp_path, rpc)
    payload = client("quote_history_kline", {"symbol": "SPY", "limit": 400})

    bars = payload["data"]
    assert len(bars) == 400
    days = [b["date"] for b in bars]
    assert days == sorted(days)
    assert len(set(days)) == 400
    first_end, second_end = rpc.calls[0][1]["end"], rpc.calls[1][1]["end"]
    assert first_end > second_end, "the second page must walk further back in time"
    assert rpc.calls[0][1]["ktype"] == 2, "daily bars, not intraday"


def test_daily_bars_are_cached_per_symbol(tmp_path):
    day = date(2026, 11, 16)
    rpc = FakeRpc(
        quote_history_kline=[{"ret_code": 0, "data": {"kline_list": [_kline(day)]}}]
    )
    client = _client(tmp_path, rpc)
    client("quote_history_kline", {"symbol": "SPY", "limit": 1})
    client("quote_history_kline", {"symbol": "SPY", "limit": 1})
    assert len(rpc.calls) == 1


def test_latest_bars_read_todays_15_minute_bars_with_pre_and_after_hours(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from broker.moomoo_mcp import MoomooMcpBroker

    rows = [{"time_key": "2026-11-19 05:00:00", "close": 737.85}, {"time_key": "2026-11-19 05:15:00", "close": 738.1},
            {"time_key": 1795078800000, "close": 736.0},  # 19 Nov 04:00 New York, in milliseconds
            {"time_key": "2026-11-19 05:30:00", "close": None}, {"close": 1.0}]  # no price yet; no time: skipped
    rpc = FakeRpc(quote_history_kline=[{"ret_code": 0, "data": {"kline_list": rows}}])
    broker = MoomooMcpBroker(helpers.cfg(), _client(tmp_path, rpc), dict(TOOL_MAP))

    ended, close = broker.latest_bars(["SPY"])["SPY"]
    new_york = ZoneInfo("America/New_York")
    assert (ended, close) == (datetime(2026, 11, 19, 5, 15, tzinfo=new_york), 738.1)
    args = rpc.calls[0][1]
    tomorrow = (datetime.now(new_york).date() + timedelta(days=1)).isoformat()
    assert args == {"symbol": "US.SPY", "ktype": 7, "num": 100, "end": tomorrow, "extended_time": 1}
    rpc.replies["quote_history_kline"] = [{"ret_code": 0, "data": {"kline_list": rows[3:]}}]  # only unpriced bars
    assert broker.latest_bars(["SPY"])["SPY"] == (datetime(2026, 11, 19, 5, 30, tzinfo=new_york), 0.0)


# ------------------------------------------------------------------ account
def test_account_merges_funds_and_positions_into_one_snapshot(tmp_path):
    rpc = FakeRpc(
        sim_trade_cash_info=[
            {"ret_code": 0, "data": {"balance": "250000", "total_asset": "1000000", "max_power_long": "2000000"}}
        ],
        sim_trade_position_list=[
            {"ret_code": 0, "data": {"positions": [{"symbol": "US.XLK", "qty": "10", "costPrice": "200.5"}]}}
        ],
        sim_trade_account_list=[
            {
                "ret_code": 0,
                "data": {"accounts": [{"account_id": "4866255", "account_title": "US Margin Account [Paper Trading]"}]},
            }
        ],
    )
    client = _client(tmp_path, rpc)
    payload = client("sim_trade_cash_info", {})
    data = payload["data"]

    assert data["total_assets"] == "1000000"
    assert data["cash"] == "250000"
    assert data["trd_env"] == "paper"
    assert data["account_label"] == "US Margin Account [Paper Trading]"
    assert data["positions"] == [{"symbol": "XLK", "qty": "10", "cost_price": "200.5"}]
    assert rpc.calls[0] == ("sim_trade_cash_info", {"acc_id": "4866255"})


def test_account_drops_flat_positions(tmp_path):
    rpc = FakeRpc(
        sim_trade_cash_info=[{"ret_code": 0, "data": {"balance": "1000000", "total_asset": "1000000"}}],
        sim_trade_position_list=[
            {"ret_code": 0, "data": {"positions": [{"symbol": "US.SPY", "qty": "0", "costPrice": "0"}]}}
        ],
        sim_trade_account_list=[{"ret_code": 0, "data": {"accounts": []}}],
    )
    client = _client(tmp_path, rpc)
    assert client("sim_trade_cash_info", {})["data"]["positions"] == []


def test_an_unknown_acc_id_gets_no_label_rather_than_a_neighbours(tmp_path):
    # Once the competition account exists it may well be the first row in the list.
    # Falling back to row 0 would then label a different account as the competition one.
    rpc = FakeRpc(
        sim_trade_account_list=[
            {
                "ret_code": 0,
                "data": {
                    "accounts": [
                        {
                            "account_id": "5700001",
                            "account_title": "Moomoo x Qoder AI Paper Trading Agent Challenge",
                        },
                        {"account_id": "4866255", "account_title": "US Margin Account [Paper Trading]"},
                    ]
                },
            }
        ],
    )
    client = _client(tmp_path, rpc)
    client.acc_id = "4866250"

    assert client.account_label() == "", "A2 must see an empty label and veto, not a borrowed match"


def test_the_matching_acc_id_still_wins(tmp_path):
    rpc = FakeRpc(
        sim_trade_account_list=[
            {
                "ret_code": 0,
                "data": {
                    "accounts": [
                        {"account_id": "4866255", "account_title": "US Margin Account [Paper Trading]"},
                        {
                            "account_id": "5700001",
                            "account_title": "Moomoo x Qoder AI Paper Trading Agent Challenge",
                        },
                    ]
                },
            }
        ],
    )
    client = _client(tmp_path, rpc)
    client.acc_id = "5700001"

    # Exact equality, not a prefix: A2 must resolve the title this account id owns,
    # verbatim, or the gate could pass on a name that merely looks similar.
    assert client.account_label() == "Moomoo x Qoder AI Paper Trading Agent Challenge"


# ------------------------------------------------------------------- orders
def test_place_order_maps_the_limit_order_and_reads_the_fill_back(tmp_path):
    rpc = FakeRpc(
        sim_trade_input_order=[{"ret_code": 0, "data": {"order_id": "900000001"}}],
        sim_trade_history_order_list=[
            {
                "ret_code": 0,
                "data": {
                    "orders": [
                        {"order_id": "900000000", "cumQty": "0"},
                        {"order_id": "900000001", "cumQty": "10", "avgFillPrice": "740.1"},
                    ]
                },
            }
        ],
    )
    client = _client(tmp_path, rpc)
    payload = client(
        "sim_trade_input_order",
        {"symbol": "SPY", "side": "BUY", "qty": 10, "price": 740.05, "remark": "qoder:2026-11-17:SPY:buy"},
    )

    sent = rpc.calls[0][1]
    assert sent["symbol"] == "US.SPY"
    assert sent["order_type"] == 1, "the gate only permits limit orders"
    assert sent["order_side"] == 1
    assert sent["qty"] == "10"
    assert sent["price"] == "740.05"
    assert sent["text"] == "qoder:2026-11-17:SPY:buy"
    assert payload["dealt_qty"] == 10
    assert payload["dealt_avg_price"] == 740.1


def test_unfilled_order_reports_zero_rather_than_an_invented_fill(tmp_path):
    rpc = FakeRpc(
        sim_trade_input_order=[{"ret_code": 0, "data": {"order_id": "1"}}],
        sim_trade_history_order_list=[{"ret_code": 0, "data": {"orders": [{"order_id": "1", "cumQty": "0"}]}}],
    )
    client = _client(tmp_path, rpc)
    payload = client("sim_trade_input_order", {"symbol": "SPY", "side": "BUY", "qty": 5, "price": 740.0})
    assert payload["dealt_qty"] == 0


def test_an_unfilled_order_is_waited_for_before_it_is_called_unfilled(tmp_path):
    """A limit resting at the mid fills later, not instantly: poll, then read it back."""
    rpc = FakeRpc(
        sim_trade_input_order=[{"ret_code": 0, "data": {"order_id": "1"}}],
        sim_trade_history_order_list=[
            {"ret_code": 0, "data": {"orders": [{"order_id": "1", "cumQty": "0"}]}},
            {"ret_code": 0, "data": {"orders": [{"order_id": "1", "cumQty": "8", "avgFillPrice": "740.2"}]}},
        ],
    )
    waits: list[float] = []
    client = _client(tmp_path, rpc, cancel_after=30.0, sleep=waits.append)

    payload = client("sim_trade_input_order", {"symbol": "SPY", "side": "BUY", "qty": 8, "price": 740.0})

    assert payload["dealt_qty"] == 8
    assert payload["dealt_avg_price"] == 740.2
    assert waits == [5.0], "one poll, then the fill was there: no second wait"


def test_the_order_declares_the_session_its_window_allows(tmp_path):
    """1 = intraday only, 2 = pre-market and after-hours too. Read off the gate's window,
    so the order can neither claim a wider session than the gate allows nor ask for a
    narrower one and quietly lose the extended-hours fills the window permits."""

    def declared(window) -> int:
        rpc = FakeRpc(
            sim_trade_input_order=[{"ret_code": 0, "data": {"order_id": "1"}}],
            sim_trade_history_order_list=[{"ret_code": 0, "data": {"orders": [{"order_id": "1", "cumQty": "8"}]}}],
        )
        client = _client(tmp_path, rpc)
        client.cfg.raw["internal"]["session_window_et"] = window
        client("sim_trade_input_order", {"symbol": "SPY", "side": "BUY", "qty": 8, "price": 740.0})
        return rpc.calls[0][1]["order_trade_time_type"]

    assert declared(["04:00", "20:00"]) == 2, "the permitted session includes pre-market and after-hours"
    assert declared(["09:45", "15:50"]) == 1, "regular hours only must not ask for extended fills"


def test_sell_side_maps_to_two(tmp_path):
    rpc = FakeRpc(
        sim_trade_input_order=[{"ret_code": 0, "data": {"order_id": "7"}}],
        sim_trade_history_order_list=[{"ret_code": 0, "data": {"orders": []}}],
    )
    client = _client(tmp_path, rpc)
    client("sim_trade_input_order", {"symbol": "SPY", "side": "SELL", "qty": 3, "price": 740.0})
    assert rpc.calls[0][1]["order_side"] == 2


def test_cancel_resolves_the_order_id_from_the_recorded_remark(tmp_path):
    rpc = FakeRpc(
        sim_trade_input_order=[{"ret_code": 0, "data": {"order_id": "555"}}],
        sim_trade_history_order_list=[{"ret_code": 0, "data": {"orders": []}}],
        sim_trade_cancel_order=[{"ret_code": 0, "data": {}}],
    )
    client = _client(tmp_path, rpc)
    client("sim_trade_input_order", {"symbol": "SPY", "side": "BUY", "qty": 1, "price": 740.0, "remark": "k"})
    assert client("sim_trade_cancel_order", {"remark": "k"})["order_id"] == "555"
    assert rpc.calls[-1] == (
        "sim_trade_cancel_order",
        {"acc_id": "4866255", "market": 100, "order_id": "555"},
    )


def test_cancel_without_a_known_order_is_a_no_op_not_a_guess(tmp_path):
    client = _client(tmp_path, FakeRpc())
    payload = client("sim_trade_cancel_order", {"remark": "never-placed"})
    assert payload["code"] == 0
    assert "skipped" in payload


def test_live_venue_is_refused_before_any_order_leaves(tmp_path):
    client = _client(tmp_path, FakeRpc(), venue="live")
    with pytest.raises(MoomooMcpError, match="simulated"):
        client("sim_trade_input_order", {"symbol": "SPY", "side": "BUY", "qty": 1, "price": 740.0})
    with pytest.raises(MoomooMcpError, match="simulated"):
        client("sim_trade_cancel_order", {"remark": "k"})


def test_order_validation_rejects_zero_qty_and_missing_price(tmp_path):
    client = _client(tmp_path, FakeRpc())
    with pytest.raises(MoomooMcpError, match="qty must be positive"):
        client("sim_trade_input_order", {"symbol": "SPY", "side": "BUY", "qty": 0, "price": 740.0})
    with pytest.raises(MoomooMcpError, match="positive limit price"):
        client("sim_trade_input_order", {"symbol": "SPY", "side": "BUY", "qty": 1, "price": 0})


# -------------------------------------------------------------- rate limits
def test_rate_limit_is_retried_after_the_advertised_wait(tmp_path):
    waits: list[float] = []
    rpc = FakeRpc(
        sim_trade_cash_info=[
            {
                "ret_code": -11,
                "ret_msg": "rate limit exceeded",
                "error": {"code": "rate_limited", "message": "too many requests, retry after 7s"},
            },
            {"ret_code": 0, "data": {"balance": "1", "total_asset": "1"}},
        ],
        sim_trade_position_list=[{"ret_code": 0, "data": {"positions": []}}],
        sim_trade_account_list=[{"ret_code": 0, "data": {"accounts": []}}],
    )
    client = _client(tmp_path, rpc, sleep=waits.append)
    client._bar_cache.clear()
    assert client("sim_trade_cash_info", {})["data"]["cash"] == "1"
    assert waits == [7.0], "the server's retry-after must be honoured, not a fixed backoff"


def test_a_spent_retry_budget_raises_instead_of_hammering(tmp_path):
    limited = {
        "ret_code": -11,
        "ret_msg": "rate limit exceeded",
        "error": {"code": "rate_limited", "message": "too many requests, retry after 40s"},
    }
    rpc = FakeRpc(sim_trade_cash_info=[dict(limited) for _ in range(6)])
    client = _client(tmp_path, rpc, sleep=lambda _s: None)
    with pytest.raises(MoomooMcpError, match="rate limited"):
        client("sim_trade_cash_info", {})


def test_accounts_lists_what_the_grant_can_see(tmp_path):
    """`accounts()` is the list `moomoo.acc_id` has to be found in; it never substitutes."""
    rpc = FakeRpc(
        sim_trade_account_list=[
            {
                "ret_code": 0,
                "data": {
                    "accounts": [
                        {"account_id": "4866255", "account_title": "US Margin Account [Paper Trading]"},
                        {"account_id": "5829882", "account_title": "Challenge Account"},
                    ]
                },
            }
        ]
        * 3  # accounts(), then account_label()'s own listing call
    )
    client = _client(tmp_path, rpc)

    assert [row["account_id"] for row in client.accounts()] == ["4866255", "5829882"]
    assert client.account_label() == "US Margin Account [Paper Trading]"


def test_a_tool_map_without_quotes_is_refused(tmp_path):
    path = tmp_path / "tools.json"
    path.write_text(json.dumps({"quotes": "", "account": "sim_trade_cash_info"}), encoding="utf-8")
    from broker.moomoo_mcp import MoomooMcpBroker
    from broker.adapter import BrokerError

    class Cfg:
        fees = {}

    with pytest.raises(BrokerError, match="usable tool map"):
        MoomooMcpBroker.from_config(Cfg(), lambda _t, _a: {}, tool_map_path=path)


def test_server_side_rejection_surfaces_the_message(tmp_path):
    rpc = FakeRpc(sim_trade_cash_info=[{"ret_code": 3, "ret_msg": "account not found"}])
    client = _client(tmp_path, rpc)
    with pytest.raises(MoomooMcpError, match="account not found"):
        client("sim_trade_cash_info", {})


def test_the_endpoints_come_from_config_not_from_code(tmp_path, monkeypatch):
    """config.yaml is the single source of truth, including the OAuth metadata."""
    cfg = helpers.cfg()
    oauth = cfg.get("moomoo.oauth")
    # Hermetic on purpose: this test is about config plumbing, so it must not need the
    # operator's token file. Without this line the suite only passes on one machine.
    monkeypatch.setenv("MOOMOO_TOKEN_JSON", json.dumps({"token": {"access_token": "t"}}))
    client = MoomooMcpClient.from_config(cfg, Path("agent_config/mcp_tools.json"))

    assert client.mcp_url == cfg.get("moomoo.mcp_url")
    assert client.token_url == oauth["token_url"]
    assert oauth["code_challenge_method"] == "S256"
    assert set(oauth["request_scope"].split()) <= set(oauth["scopes_supported"])


def test_the_refresh_grant_posts_to_the_configured_token_endpoint(tmp_path, monkeypatch):
    """A re-pointed grant is a config change: `_refresh` must follow it, not the constant."""
    import broker.moomoo_mcp_client as module

    config = helpers.cfg()
    config.raw["moomoo"]["oauth"]["token_url"] = "https://auth.example/token"
    token_path = tmp_path / "token.json"
    token_path.write_text(
        json.dumps({"client_id": "cid", "token": {"refresh_token": "r", "access_token": "a"}}),
        encoding="utf-8",
    )
    # Point the whole config at the temp file so `from_config` is what is under test, and
    # so the real token outside the repository is never the one a test refresh rewrites.
    config.raw["moomoo"]["token_file"] = str(token_path)
    client = MoomooMcpClient.from_config(config, Path("agent_config/mcp_tools.json"))
    seen: dict = {}

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self):
            return json.dumps({"access_token": "new", "refresh_token": "r2"}).encode()

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        seen["body"] = json.loads(request.data.decode())
        return Reply()

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)
    stored = client._refresh()

    assert seen["url"] == "https://auth.example/token"
    assert seen["body"]["grant_type"] == "refresh_token"
    assert stored["token"]["access_token"] == "new"
    assert json.loads(token_path.read_text())["token"]["refresh_token"] == "r2"


def test_a_refresh_reply_without_a_refresh_token_keeps_the_old_one(tmp_path, monkeypatch):
    """RFC 6749 §6: the server may omit refresh_token when it does not rotate it.

    Dropping it made every grant good for exactly one refresh: the next expiry stopped the
    live scheduler with "carries no refresh token" (08:15 ET on 2026-11-17).
    """
    import broker.moomoo_mcp_client as module

    config = helpers.cfg()
    token_path = tmp_path / "token.json"
    token_path.write_text(
        json.dumps({"client_id": "cid", "token": {"refresh_token": "r", "access_token": "a"}}),
        encoding="utf-8",
    )
    config.raw["moomoo"]["token_file"] = str(token_path)
    client = MoomooMcpClient.from_config(config, Path("agent_config/mcp_tools.json"))

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self):
            return json.dumps({"access_token": "new", "expires_in": 7200}).encode()

    monkeypatch.setattr(module.urllib.request, "urlopen", lambda request, timeout=None: Reply())
    stored = client._refresh()

    assert stored["token"]["access_token"] == "new"
    assert stored["token"]["refresh_token"] == "r"
    assert json.loads(token_path.read_text())["token"]["refresh_token"] == "r"


def _client_with_sleeps(tmp_path):
    config = helpers.cfg()
    token_path = tmp_path / "token.json"
    token_path.write_text(json.dumps({"client_id": "cid", "token": {"refresh_token": "r", "access_token": "a"}}))
    config.raw["moomoo"]["token_file"] = str(token_path)
    client = MoomooMcpClient.from_config(config, Path("agent_config/mcp_tools.json"))
    slept: list[float] = []
    client.sleep = slept.append
    return client, slept


class _Reply:
    headers = {"Content-Type": "application/json"}

    def __init__(self, body="{}"):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self):
        return self.body.encode()


HANDSHAKE = "_ssl.c:1063: The handshake operation timed out"


def _scripted(monkeypatch, *outcomes):
    """urlopen that raises or replies in the given order; returns the list of requests it saw."""
    import broker.moomoo_mcp_client as module
    seen, queue = [], list(outcomes)

    def fake(request, timeout=None):
        seen.append(request)
        outcome = queue.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(module.urllib.request, "urlopen", fake)
    return seen


def test_a_failed_tls_handshake_is_resent_because_nothing_reached_moomoo(tmp_path, monkeypatch):
    """2026-11-17: half the handshakes timed out and each failure stopped the live scheduler."""
    import urllib.error
    client, slept = _client_with_sleeps(tmp_path)
    fail = urllib.error.URLError(TimeoutError(HANDSHAKE))
    seen = _scripted(monkeypatch, fail, fail, _Reply("ok"))
    assert client._fetch(urllib.request.Request("https://mcp.example/mcp"))[1] == "ok"
    assert len(seen) == 3 and slept == [2.0, 4.0]


def test_a_handshake_that_keeps_failing_gives_up_after_three_resends(tmp_path, monkeypatch):
    import urllib.error
    client, slept = _client_with_sleeps(tmp_path)
    fail = urllib.error.URLError(TimeoutError(HANDSHAKE))
    _scripted(monkeypatch, fail, fail, fail, fail)
    with pytest.raises(urllib.error.URLError):
        client._fetch(urllib.request.Request("https://mcp.example/mcp"))
    assert slept == [2.0, 4.0, 8.0]


def test_a_reply_timeout_is_resent_only_for_calls_that_change_nothing(tmp_path, monkeypatch):
    import urllib.request
    client, slept = _client_with_sleeps(tmp_path)
    _scripted(monkeypatch, TimeoutError("The read operation timed out"), _Reply("ok"))
    assert client._fetch(urllib.request.Request("https://mcp.example/mcp"), resend_on_timeout=True)[1] == "ok"
    assert slept == [2.0]
    seen = _scripted(monkeypatch, TimeoutError("The read operation timed out"))
    with pytest.raises(TimeoutError):
        client._fetch(urllib.request.Request("https://mcp.example/mcp"))  # default: never resend
    assert len(seen) == 1


def _tool_call(name):
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}


def test_an_order_or_cancel_is_never_resent_after_a_reply_timeout(tmp_path, monkeypatch):
    """The order may already be at Moomoo; resending it could place it twice."""
    client, _ = _client_with_sleeps(tmp_path)
    client._session_id = "s"  # skip the MCP initialize handshake
    for tool in (client.tool_map["place_order"], client.tool_map["cancel_order"]):
        seen = _scripted(monkeypatch, TimeoutError("The read operation timed out"), _Reply())
        with pytest.raises(TimeoutError):
            client._post(_tool_call(tool))
        assert len(seen) == 1, tool


def test_a_quote_read_is_resent_after_a_reply_timeout(tmp_path, monkeypatch):
    client, slept = _client_with_sleeps(tmp_path)
    client._session_id = "s"
    reply = _Reply(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}))
    seen = _scripted(monkeypatch, TimeoutError("The read operation timed out"), reply)
    assert client._post(_tool_call(client.tool_map["quotes"]))["result"] == {"ok": True}
    assert len(seen) == 2 and slept == [2.0]


def test_a_json_rpc_error_on_a_read_is_asked_again_once_on_a_new_session(tmp_path, capsys):
    # 23 Nov 09:30 and 11:30 ET: one JSON-RPC error reply stopped each run; the next run read normally.
    client, slept = _client_with_sleeps(tmp_path)
    error = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "acc 5829882 internal"}}
    replies, sessions = [error, {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}], []

    def post(body):
        sessions.append(client._session_id)
        return replies.pop(0)

    client._session_id, client._post = "s", post
    assert client._rpc("tools/call", {"name": client.tool_map["quotes"], "arguments": {}}) == {"ok": True}
    assert sessions == ["s", None] and slept == [2.0]
    out = capsys.readouterr().out
    assert "error -32603; asking again" in out and "5829882" not in out

    replies[:] = [error, error]  # a second error on the same read stops the run
    with pytest.raises(MoomooMcpError):
        client._rpc("tools/call", {"name": client.tool_map["quotes"], "arguments": {}})
    for tool in (client.tool_map["place_order"], client.tool_map["cancel_order"]):
        replies[:] = [error, {"jsonrpc": "2.0", "id": 1, "result": {}}]  # an order may be at Moomoo: never again
        with pytest.raises(MoomooMcpError):
            client._rpc("tools/call", {"name": tool, "arguments": {}})
        assert len(replies) == 1, tool


def test_a_fill_waits_no_longer_than_the_runs_time_left(tmp_path):
    client = _client(tmp_path, FakeRpc(), cancel_after=300.0)
    assert client._fill_polls() == 60 and client._fill_polls(12) == 2 and client._fill_polls(900) == 60


def test_a_daily_bar_with_its_close_outside_its_range_is_widened_not_fatal(capsys):
    # 24 Nov 16:00 ET: such a bar raised ValueError in Bar and the cloud run kept the store lock.
    from broker.moomoo_mcp import MoomooMcpBroker
    rows = [{"time_key": "2026-11-23 00:00:00", "open": 34.5, "high": 34.7, "low": 34.4, "close": 34.6},
            {"time_key": "2026-11-24 00:00:00", "open": 34.5, "high": 34.7, "low": 34.4, "close": 34.75}]
    broker = MoomooMcpBroker(helpers.cfg(), lambda tool, args: {"data": rows}, {"daily_bars": "kline"})
    normal, widened = broker.daily_bars(["SH"], 5)["SH"]
    assert (normal.high, normal.low) == (34.7, 34.4)
    assert (widened.high, widened.low, widened.close) == (34.75, 34.4, 34.75)
    assert capsys.readouterr().out.count("range widened") == 1
