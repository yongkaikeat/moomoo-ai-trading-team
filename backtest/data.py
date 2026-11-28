"""Daily bar loader for backtesting.

Live trading never uses this module: handbook §11 says the simulation's own records
prevail, so live data comes from the Moomoo MCP only. Yahoo's public chart endpoint
is used here, exclusively for research, and every figure produced from it is
labelled as such.

Cached to CSV so a re-run is reproducible without a network call.
"""

from __future__ import annotations

import csv
import json
import math
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

from broker.types import Bar

CACHE_DIR = Path("data/cache")
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
USER_AGENT = "Mozilla/5.0 (compatible; qoder-moomoo-agent/1.0; research use)"


@dataclass(frozen=True)
class DataSource:
    name: str
    note: str


YAHOO_SOURCE = DataSource(
    "yahoo_chart_api",
    "Free public source, backtesting only. Adjusted OHLC (splits and dividends).",
)


def _cache_path(symbol: str, cache_dir: Path) -> Path:
    return cache_dir / f"{symbol}.csv"


def _read_cache(path: Path) -> list[Bar]:
    if not path.exists():
        return []
    bars: list[Bar] = []
    with path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            try:
                bars.append(
                    Bar(
                        day=date.fromisoformat(row["date"]),
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        volume=float(row.get("volume") or 0.0),
                    )
                )
            except (ValueError, KeyError):
                continue
    return bars


def _write_cache(path: Path, bars: Sequence[Bar]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["date", "open", "high", "low", "close", "volume"])
        for bar in bars:
            writer.writerow([bar.day.isoformat(), bar.open, bar.high, bar.low, bar.close, int(bar.volume)])


def _fetch_yahoo(symbol: str, start: date, end: date, retries: int = 3) -> list[Bar]:
    period1 = int(datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc).timestamp())
    period2 = int(datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc).timestamp())
    url = (
        f"{YAHOO.format(symbol=symbol)}?period1={period1}&period2={period2}"
        "&interval=1d&events=div%2Csplit&includeAdjustedClose=true"
    )
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.loads(response.read().decode("utf-8"))
            return _parse_yahoo(symbol, payload)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"{symbol}: download failed ({last_error})")


def _parse_yahoo(symbol: str, payload: dict) -> list[Bar]:
    chart = (payload or {}).get("chart") or {}
    if chart.get("error"):
        raise RuntimeError(f"{symbol}: {chart['error']}")
    results = chart.get("result") or []
    if not results:
        raise RuntimeError(f"{symbol}: empty chart result")
    result = results[0]
    stamps = result.get("timestamp") or []
    quote = (result.get("indicators", {}).get("quote") or [{}])[0]
    adj = (result.get("indicators", {}).get("adjclose") or [{}])[0].get("adjclose") or []
    bars: list[Bar] = []
    for i, stamp in enumerate(stamps):
        try:
            close = quote["close"][i]
            open_ = quote["open"][i]
            high = quote["high"][i]
            low = quote["low"][i]
        except (KeyError, IndexError):
            continue
        if close is None or open_ is None or high is None or low is None:
            continue
        factor = 1.0
        if i < len(adj) and adj[i] and close:
            factor = adj[i] / close
        day = datetime.fromtimestamp(stamp, tz=timezone.utc).date()
        volume = quote.get("volume", [0] * len(stamps))[i] or 0
        bars.append(
            Bar(
                day=day,
                open=round(open_ * factor, 6),
                high=round(high * factor, 6),
                low=round(low * factor, 6),
                close=round(close * factor, 6),
                volume=float(volume),
            )
        )
    bars.sort(key=lambda b: b.day)
    return bars


def load(
    symbol: str,
    start: date,
    end: date,
    cache_dir: str | Path = CACHE_DIR,
    refresh: bool = False,
) -> list[Bar]:
    cache_dir = Path(cache_dir)
    path = _cache_path(symbol, cache_dir)
    cached = [] if refresh else _read_cache(path)
    if cached and cached[0].day <= start and cached[-1].day >= end - timedelta(days=5):
        return [b for b in cached if start <= b.day <= end]
    fetch_start = min(start, cached[0].day) if cached else start
    bars = _fetch_yahoo(symbol, fetch_start, end)
    if bars:
        _write_cache(path, bars)
    return [b for b in bars if start <= b.day <= end]


def load_universe(
    symbols: Iterable[str],
    start: date,
    end: date,
    cache_dir: str | Path = CACHE_DIR,
    refresh: bool = False,
    offline: bool = False,
) -> dict[str, list[Bar]]:
    out: dict[str, list[Bar]] = {}
    for symbol in symbols:
        if offline:
            path = _cache_path(symbol, Path(cache_dir))
            cached = _read_cache(path)
            if not cached:
                raise RuntimeError(f"{symbol}: no cached bars and offline=True")
            out[symbol] = [b for b in cached if start <= b.day <= end]
            continue
        try:
            out[symbol] = load(symbol, start, end, cache_dir, refresh)
        except Exception as exc:
            print(f"  ! {symbol}: {exc}")
    return out


# --------------------------------------------------------------------------- test data
def synthetic(
    symbol: str,
    start: date,
    sessions: int,
    drift: float = 0.0004,
    vol: float = 0.011,
    seed: int = 7,
) -> list[Bar]:
    """Deterministic pseudo-random walk, for tests only. Never used for a reported run."""
    price = 100.0
    bars: list[Bar] = []
    state = seed * 7919 + sum(ord(c) for c in symbol)
    day = start
    for _ in range(sessions):
        state = (1103515245 * state + 12345) % (2**31)
        shock = ((state / 2**31) - 0.5) * 2 * vol * math.sqrt(3)
        price = max(1.0, price * (1 + drift + shock))
        high = price * (1 + abs(shock) * 0.3 + 0.001)
        low = price * (1 - abs(shock) * 0.3 - 0.001)
        open_ = low + (high - low) * 0.5
        bars.append(Bar(day=day, open=open_, high=high, low=low, close=price, volume=1_000_000))
        day += timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
    return bars
