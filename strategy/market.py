"""A single read-only view of what the system knows about the market at a moment.

Both the live path and the backtest build a MarketView, so signals, the risk
monitor and the gate run against identical inputs in both modes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from functools import lru_cache
from typing import Sequence
from zoneinfo import ZoneInfo

import exchange_calendars as xcals

from broker.types import Bar, Quote
from settings import Config


ET = ZoneInfo("America/New_York")


@lru_cache(maxsize=8)
def _us_equity_calendar(year: int):
    """Offline exchange holidays, exceptional closures and early closes.

    Explicit bounds keep historical checks independent of the machine's date.
    XNYS supplies the US equity session calendar for this ETF-only universe.
    Calendar failures propagate: never silently substitute a weekday calendar.
    """
    return xcals.get_calendar(
        "XNYS", start=f"{year - 1}-01-01", end=f"{year + 1}-12-31"
    )


@dataclass
class MarketView:
    now_et: datetime
    session_date: date
    bars: dict[str, list[Bar]] = field(default_factory=dict)
    quotes: dict[str, Quote] = field(default_factory=dict)

    # ------------------------------------------------------------------ series
    def daily_bars(self, symbol: str) -> list[Bar]:
        return self.bars.get(symbol, [])

    def closes(self, symbol: str) -> list[float]:
        return [b.close for b in self.bars.get(symbol, [])]

    def quote(self, symbol: str) -> Quote | None:
        return self.quotes.get(symbol)

    def price(self, symbol: str) -> float | None:
        quote = self.quotes.get(symbol)
        if quote is not None and quote.last > 0:
            return quote.last
        bars = self.bars.get(symbol)
        return bars[-1].close if bars else None

    def band_reference(self, symbol: str) -> float | None:
        """The price the gate measures a limit against.

        risk/gate.py O6 compares an order's limit with `Quote.mid`, so a limit built
        from the last trade has no headroom whenever that print sits at the ask (a buy)
        or the bid (a sell) and the whole band is spent. Offline fixtures quote
        bid == ask == last, so this equals `price()` there.
        """
        quote = self.quotes.get(symbol)
        if quote is not None and quote.mid > 0:
            return quote.mid
        return self.price(symbol)

    def prices(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for symbol in set(self.bars) | set(self.quotes):
            price = self.price(symbol)
            if price is not None:
                out[symbol] = price
        return out

    # -------------------------------------------------------------- integrity
    def stale_symbols(self, symbols: Sequence[str], max_age_seconds: float) -> list[str]:
        stale: list[str] = []
        for symbol in symbols:
            quote = self.quotes.get(symbol)
            if quote is None or quote.age_seconds(self.now_et) > max_age_seconds:
                stale.append(symbol)
        return sorted(stale)

    def bar_freshness(self, symbols: Sequence[str]) -> dict[str, dict[str, str | None]]:
        """Compare each latest bar with the latest completed US equity session.

        Before the scheduled close (including premarket), the previous session
        suffices. A current trading-day candle is also accepted if supplied.
        At/after the close, today's bar is required. Weekends and holidays use
        the preceding session; early closes come from the exchange calendar.
        Future and non-session dates never pass. Naive clocks are treated as ET,
        matching the legacy now_et contract; aware clocks are converted to ET.
        """
        if not symbols:
            return {}
        now = self.now_et
        now = now.replace(tzinfo=ET) if now.tzinfo is None else now.astimezone(ET)
        today = now.date()
        calendar = _us_equity_calendar(today.year)
        session = calendar.date_to_session(today, direction="previous")
        if now < calendar.session_close(session):
            session = calendar.previous_session(session)
        expected = session.date()
        details = {}
        for symbol in sorted(set(symbols)):
            bars = self.bars.get(symbol)
            actual = bars[-1].day if bars else None
            if actual is None:
                status = "absent"
            elif actual < expected:
                status = "stale"
            elif actual > today:
                status = "future"
            elif not calendar.is_session(actual):
                status = "non_session"
            else:
                status = "fresh"
            details[symbol] = {
                "actual": actual.isoformat() if actual is not None else None,
                "expected": expected.isoformat(),
                "status": status,
            }
        return details

    def missing_bars(self, symbols: Sequence[str]) -> list[str]:
        """Symbols whose latest bar is absent, stale or invalid for this clock."""
        return [s for s, detail in self.bar_freshness(symbols).items() if detail["status"] != "fresh"]

    def symbols(self) -> list[str]:
        return sorted(set(self.bars) | set(self.quotes))


def build(bars: dict[str, list[Bar]], quotes: dict[str, Quote], now_et: datetime, cfg: Config) -> MarketView:
    session_date = now_et.date()
    trimmed = {s: list(b) for s, b in bars.items()}
    return MarketView(now_et=now_et, session_date=session_date, bars=trimmed, quotes=dict(quotes))
