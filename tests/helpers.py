"""Shared test builders. No network, no wall-clock dependence."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import settings
from broker.types import Account, Bar, Order, Position, Quote, Side, Intent
from risk import gate as gate_mod

ET = ZoneInfo("America/New_York")
COMPETITION_LABEL = "Moomoo x Qoder AI Paper Trading Agent Challenge"
# Test-only account id; the committed config carries none (see cfg() below).
TEST_ACC_ID = "4866255"
SESSION_DAY = date(2026, 11, 17)
NOW_ET = datetime.combine(SESSION_DAY, time(10, 5), tzinfo=ET)


def cfg():
    settings.reset_cache()
    loaded = settings.load("config.yaml")
    # Test-only account ids. The committed config deliberately carries none: they are operator
    # data (MOOMOO_ACC_ID, config.local.yaml). Code paths that read them still need a value,
    # so supply one here rather than in the repository.
    loaded.raw["moomoo"]["acc_id"] = loaded.raw["moomoo"]["acc_id"] or TEST_ACC_ID
    rehearsal = loaded.raw["account"]
    rehearsal["rehearsal_account_id"] = rehearsal["rehearsal_account_id"] or TEST_ACC_ID
    return loaded


def quote(symbol: str, price: float, now: datetime = NOW_ET) -> Quote:
    return Quote(symbol=symbol, bid=price, ask=price, last=price, ts=now)


def account(
    nav: float = 100_000.0,
    cash: float | None = None,
    positions: dict[str, tuple[int, float]] | None = None,
    environment: str = "paper",
    label: str = COMPETITION_LABEL,
) -> Account:
    pos = {
        s: Position(s, qty, price, price) for s, (qty, price) in (positions or {}).items()
    }
    market_value = sum(p.market_value for p in pos.values())
    return Account(
        nav=nav,
        cash=cash if cash is not None else nav - market_value,
        buying_power=nav * 2,
        environment=environment,
        account_label=label,
        positions=pos,
    )


def book(acct: Account, prices: dict[str, float]) -> gate_mod.Book:
    return gate_mod.Book(
        cash=acct.cash,
        nav=acct.nav,
        qty={s: p.qty for s, p in acct.positions.items() if p.qty},
        prices=dict(prices),
    )


def gate_ctx(
    config,
    acct: Account,
    prices: dict[str, float],
    quotes: dict[str, Quote] | None = None,
    now_et: datetime = NOW_ET,
    **kwargs,
) -> gate_mod.GateContext:
    defaults = dict(
        session_date=now_et.date(),
        now_et=now_et,
        account=acct,
        quotes=quotes or {s: quote(s, p, now_et) for s, p in prices.items()},
        book=book(acct, prices),
        ledger_qty={s: p.qty for s, p in acct.positions.items() if p.qty},
    )
    defaults.update(kwargs)
    return gate_mod.GateContext(**defaults)


def order(
    symbol: str,
    side: Side,
    qty: int,
    price: float,
    intent: Intent | None = None,
    sleeve: str = "core",
    reason: str = "test",
) -> Order:
    intent = intent or (Intent.OPEN if side is Side.BUY else Intent.CLOSE)
    return Order(
        symbol=symbol,
        side=side,
        qty=qty,
        limit_price=price,
        intent=intent,
        reason=reason,
        sleeve=sleeve,
    )


def veto_ids(result) -> set[str]:
    return {c.id for c in result.checks if not c.passed}


# --------------------------------------------------------------------- price series
def trending_bars(
    start: date,
    sessions: int,
    start_price: float = 100.0,
    daily_drift: float = 0.001,
    noise: float = 0.0,
    seed: int = 1,
) -> list[Bar]:
    """Deterministic series with a controlled drift, for trend/filter tests."""
    bars: list[Bar] = []
    price = start_price
    day = start
    state = seed
    for _ in range(sessions):
        state = (1103515245 * state + 12345) % (2**31)
        shock = ((state / 2**31) - 0.5) * 2 * noise
        price = price * (1 + daily_drift + shock)
        high = max(price, price * (1 + 0.002))
        low = min(price, price * (1 - 0.002))
        open_ = (high + low) / 2
        bars.append(Bar(day=day, open=open_, high=high, low=low, close=price, volume=1_000_000))
        day += timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
    return bars


def flat_bars(start: date, sessions: int, price: float = 100.0) -> list[Bar]:
    out: list[Bar] = []
    day = start
    for _ in range(sessions):
        out.append(Bar(day=day, open=price, high=price * 1.001, low=price * 0.999, close=price, volume=1_000_000))
        day += timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
    return out


def universe_bars(config, sessions: int = 300, start: date = date(2025, 1, 6), drift: float = 0.001):
    """Every trading symbol trending up, which makes the risk-on path the default."""
    return {
        symbol: trending_bars(start, sessions, start_price=100.0 + i, daily_drift=drift, noise=0.0005, seed=i + 3)
        for i, symbol in enumerate(config.trading_symbols)
    }


def bars_ending(
    day: date,
    sessions: int = 160,
    start_price: float = 100.0,
    daily_drift: float = 0.001,
    noise: float = 0.0005,
    seed: int = 1,
) -> list[Bar]:
    """Bars whose final session is exactly `day`, so the monitor sees a current bar."""
    start = day - timedelta(days=sessions * 2)
    bars = trending_bars(start, sessions, start_price, daily_drift, noise, seed)
    last = bars[-1]
    bars[-1] = Bar(day, last.open, last.high, last.low, last.close, last.volume)
    for i in range(1, len(bars)):
        if bars[i].day <= bars[i - 1].day:
            raise AssertionError("bars_ending produced a non-increasing calendar")
    return bars


def market_view(config, prices: dict[str, float] | None = None, now_et: datetime = NOW_ET, **overrides):
    """A MarketView on SESSION_DAY with fresh quotes and bars ending that day."""
    from strategy.market import MarketView

    bars = {s: bars_ending(SESSION_DAY, seed=i + 4) for i, s in enumerate(config.trading_symbols)}
    prices = prices or {s: bars[s][-1].close for s in bars}
    quotes = {s: quote(s, p, now_et) for s, p in prices.items()}
    view = MarketView(now_et=now_et, session_date=SESSION_DAY, bars=bars, quotes=quotes)
    for key, value in overrides.items():
        setattr(view, key, value)
    return view
