"""Per-lot performance against a shadow benchmark, grouped by who placed each order.

Every filled order is a lot with its own source (``t2-d2``, ``t2-k2``, ``manual``,
``automatic``). For each lot:

- **Buys** are measured from the close on the fill day: the return to date and at fixed horizons
  (5, 20, 60, 250 trading days), in GBP, with FX moves included and the order's fees counted as a
  cost. The **shadow benchmark** puts the same money into a broad index fund on the same day;
  the excess return is what the decision added.
- **Sells** are measured the other way: the return of the shares sold over the following
  horizons. A negative figure means selling avoided a loss.

Prices come from ``t2-core``'s price store (dividend-adjusted closes, so total return). Ratios of
Yahoo's own closes are used throughout, so a stock quoted in pence needs no conversion. FX comes
from Yahoo's ``GBP<CCY>=X`` pairs.

Known simplifications: the entry is the fill day's close, not the fill price; a sold lot is
still measured "as if held" in the buy summary, which compares decisions (``realised.py`` has the
profit made); the currency of a stock is inferred from its exchange suffix.
"""

from __future__ import annotations

import bisect
import logging
import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from t2core.prices import Bar, PriceError, SymbolError, to_yahoo_symbol

logger = logging.getLogger(__name__)

HORIZONS = (5, 20, 60, 250)
DEFAULT_BENCHMARK = "VWRP.L"  # Vanguard FTSE All-World, accumulating, in GBP
# Annualising a few weeks or months of returns gives meaningless figures (a 10% gain in a month
# is over 200% a year), so XIRR is reported only once the oldest lot is a year old
MIN_XIRR_DAYS = 365
# Days of prices fetched before the first lot, so a fill on a non-trading day finds a close
LOOKBACK_DAYS = 10

SUFFIX_CURRENCY = {
    "": "USD",
    ".L": "GBP",
    ".DE": "EUR",
    ".PA": "EUR",
    ".AS": "EUR",
    ".MC": "EUR",
    ".MI": "EUR",
    ".BR": "EUR",
    ".SW": "CHF",
    ".TO": "CAD",
}


class PerformanceError(Exception):
    """Performance can't be measured at all (for example, no benchmark prices)."""


class Prices(Protocol):
    """Daily bars, oldest first; ``t2core.prices.PriceStore`` satisfies this."""

    def history(self, symbol: str, start: date, today: date | None = None) -> list[Bar]: ...


@dataclass(frozen=True)
class FilledOrder:
    """A filled order as the ledger holds it."""

    order_id: int
    ticker: str
    side: str
    source: str
    source_inferred: bool
    strategy: str | None
    filled_at: str
    cost_gbp: float  # fill value in the account currency, fees included
    fees_gbp: float


@dataclass
class Lot:
    """One fill's performance. Returns are fractions (0.05 is 5%); ``None`` if not reached."""

    order: FilledOrder
    symbol: str
    entry_day: date
    last_day: date
    returns: dict[str, float | None]
    bench: dict[str, float | None]
    value_now_gbp: float | None = None
    bench_value_now_gbp: float | None = None

    def excess(self, key: str) -> float | None:
        stock, bench = self.returns.get(key), self.bench.get(key)
        return None if stock is None or bench is None else stock - bench

    @property
    def days(self) -> int:
        return (self.last_day - self.entry_day).days


@dataclass
class PerformanceResult:
    lots: list[Lot] = field(default_factory=list)
    summary: list[dict[str, Any]] = field(default_factory=list)
    unpriced: dict[str, str] = field(default_factory=dict)
    skipped_orders: int = 0
    benchmark: str = DEFAULT_BENCHMARK

    def summary_text(self) -> str:
        parts = []
        for row in self.summary:
            if row["grouping"] != "source" or row["side"] != "BUY":
                continue
            ret, bench = row["return_to_date"], row["bench_return_to_date"]
            if ret is None or bench is None:
                continue
            parts.append(f"{row['source']} {ret:+.1%} vs {bench:+.1%}")
        text = "; ".join(parts) or "no priced buys"
        extra = f", {len(self.unpriced)} tickers unpriced" if self.unpriced else ""
        return f"{len(self.lots)} lots against {self.benchmark}: {text}{extra}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "benchmark": self.benchmark,
            "lots": len(self.lots),
            "skipped_orders": self.skipped_orders,
            "unpriced": self.unpriced,
            "by_source": [r for r in self.summary if r["grouping"] == "source"],
        }


# ---------------------------------------------------------------------- price series


@dataclass(frozen=True)
class Series:
    """A symbol's dividend-adjusted closes, oldest first."""

    days: list[date]
    closes: list[float]

    @classmethod
    def from_bars(cls, bars: Sequence[Bar]) -> Series:
        valid = [b for b in bars if b.adj_close and math.isfinite(b.adj_close) and b.adj_close > 0]
        return cls([b.day for b in valid], [b.adj_close for b in valid])

    def index_on_or_before(self, day: date) -> int | None:
        i = bisect.bisect_right(self.days, day) - 1
        return i if i >= 0 else None

    def close_on_or_before(self, day: date) -> float | None:
        i = self.index_on_or_before(day)
        return None if i is None else self.closes[i]


def quote_currency(symbol: str) -> str | None:
    """The currency of a Yahoo symbol, from its exchange suffix; ``None`` if unknown."""
    suffix = "." + symbol.rsplit(".", 1)[1] if "." in symbol else ""
    return SUFFIX_CURRENCY.get(suffix)


class Market:
    """Price series for stocks, the benchmark and FX, fetched once each."""

    def __init__(self, prices: Prices, start: date, today: date) -> None:
        self._prices = prices
        self._start = start
        self._today = today
        self._series: dict[str, Series] = {}

    def series(self, symbol: str) -> Series:
        if symbol not in self._series:
            series = Series.from_bars(self._prices.history(symbol, self._start, self._today))
            if not series.days:
                raise PriceError(f"no usable prices for {symbol}")
            self._series[symbol] = series
        return self._series[symbol]

    def gbp_factor(self, symbol: str, start: date, end: date) -> float | None:
        """Growth of £1 held in ``symbol`` from ``start``'s close to ``end``'s, FX included."""
        currency = quote_currency(symbol)
        if currency is None:
            raise SymbolError(f"unknown currency for {symbol}")
        series = self.series(symbol)
        first, last = series.close_on_or_before(start), series.close_on_or_before(end)
        if first is None or last is None:
            return None
        factor = last / first
        if currency != "GBP":
            fx = self.series(f"GBP{currency}=X")  # units of currency per pound
            fx_first, fx_last = fx.close_on_or_before(start), fx.close_on_or_before(end)
            if fx_first is None or fx_last is None:
                return None
            factor *= fx_first / fx_last
        return factor


# ---------------------------------------------------------------------- measuring


def _fill_day(filled_at: str) -> date:
    return datetime.fromisoformat(filled_at.replace("Z", "+00:00")).date()


def measure_lot(order: FilledOrder, market: Market, benchmark: str) -> Lot | None:
    """Measure one filled order; ``None`` if its fill day is before any price."""
    symbol = to_yahoo_symbol(order.ticker)
    series = market.series(symbol)
    entry_index = series.index_on_or_before(_fill_day(order.filled_at))
    if entry_index is None:
        return None
    entry_day = series.days[entry_index]
    last_day = series.days[-1]
    is_buy = order.side == "BUY"
    # A buy loses its fees on day one; the shadow benchmark and a sell's forward return don't
    kept = (order.cost_gbp - order.fees_gbp) / order.cost_gbp if is_buy else 1.0

    returns: dict[str, float | None] = {}
    bench: dict[str, float | None] = {}
    checkpoints = {f"{h}d": entry_index + h for h in HORIZONS}
    checkpoints["to_date"] = len(series.days) - 1
    for key, index in checkpoints.items():
        if index >= len(series.days) or (key != "to_date" and index == entry_index):
            returns[key] = bench[key] = None
            continue
        day = series.days[index]
        stock = market.gbp_factor(symbol, entry_day, day)
        shadow = market.gbp_factor(benchmark, entry_day, day)
        returns[key] = None if stock is None else kept * stock - 1
        bench[key] = None if shadow is None else shadow - 1

    lot = Lot(order, symbol, entry_day, last_day, returns, bench)
    if is_buy and returns["to_date"] is not None and bench["to_date"] is not None:
        lot.value_now_gbp = order.cost_gbp * (1 + returns["to_date"])
        lot.bench_value_now_gbp = order.cost_gbp * (1 + bench["to_date"])
    return lot


def xirr(flows: Sequence[tuple[date, float]]) -> float | None:
    """Annual money-weighted return of dated cash flows; ``None`` if it has no solution."""
    if not flows or all(v >= 0 for _, v in flows) or all(v <= 0 for _, v in flows):
        return None
    t0 = min(d for d, _ in flows)

    def npv(rate: float) -> float:
        return sum(v / float((1 + rate) ** ((d - t0).days / 365.0)) for d, v in flows)

    lo, hi = -0.9999, 100.0
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if abs(f_mid) < 1e-9:
            break
        if f_lo * f_mid < 0:
            hi = mid
        else:
            lo, f_lo = mid, f_mid
    return (lo + hi) / 2


def _mean(values: Iterable[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return sum(present) / len(present) if present else None


def summarise(lots: Sequence[Lot], today: date) -> list[dict[str, Any]]:
    """One row per source and side, then per source, mode and side for the droids' lots."""
    groups: dict[tuple[str, str, str | None, str], list[Lot]] = defaultdict(list)
    for lot in lots:
        o = lot.order
        groups[("source", o.source, None, o.side)].append(lot)
        if o.strategy:
            groups[("strategy", o.source, o.strategy, o.side)].append(lot)
        if o.side == "BUY":
            groups[("source", "all", None, "BUY")].append(lot)

    rows = []
    for (grouping, source, strategy, side), members in sorted(
        groups.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2] or "", kv[0][3])
    ):
        row: dict[str, Any] = {
            "grouping": grouping, "source": source, "strategy": strategy, "side": side,
            "lots": len(members),
            "amount_gbp": round(sum(m.order.cost_gbp for m in members), 2),
        }
        valued = [m for m in members if m.value_now_gbp is not None]
        if side == "BUY" and valued:
            invested = sum(m.order.cost_gbp for m in valued)
            now = sum(m.value_now_gbp or 0.0 for m in valued)
            bench_now = sum(m.bench_value_now_gbp or 0.0 for m in valued)
            row["value_now_gbp"] = round(now, 2)
            row["bench_value_now_gbp"] = round(bench_now, 2)
            row["return_to_date"] = now / invested - 1
            row["bench_return_to_date"] = bench_now / invested - 1
            row["excess_to_date"] = row["return_to_date"] - row["bench_return_to_date"]
            beat = [m.excess("to_date") for m in valued]
            row["hit_rate"] = sum(1 for x in beat if x is not None and x > 0) / len(valued)
            oldest = min(m.entry_day for m in valued)
            if (today - oldest).days >= MIN_XIRR_DAYS:
                flows = [(m.entry_day, -m.order.cost_gbp) for m in valued]
                row["xirr"] = xirr([*flows, (today, now)])
                row["bench_xirr"] = xirr([*flows, (today, bench_now)])
        for h in HORIZONS:
            row[f"avg_return_{h}d"] = _mean(m.returns.get(f"{h}d") for m in members)
            row[f"avg_excess_{h}d"] = _mean(m.excess(f"{h}d") for m in members)
        rows.append(row)
    return rows


def measure(
    orders: Sequence[FilledOrder],
    prices: Prices,
    *,
    benchmark: str = DEFAULT_BENCHMARK,
    today: date | None = None,
) -> PerformanceResult:
    """Measure every filled order against the benchmark.

    Raises:
        PerformanceError: If the benchmark has no prices, so nothing can be compared.
    """
    today = today or date.today()
    result = PerformanceResult(benchmark=benchmark)
    if not orders:
        return result
    start = min(_fill_day(o.filled_at) for o in orders) - timedelta(days=LOOKBACK_DAYS)
    market = Market(prices, start, today)
    try:
        market.series(benchmark)
        if (currency := quote_currency(benchmark)) not in (None, "GBP"):
            market.series(f"GBP{currency}=X")
    except PriceError as exc:
        raise PerformanceError(f"benchmark {benchmark}: {exc}") from exc

    for order in orders:
        if order.ticker in result.unpriced:
            result.skipped_orders += 1
            continue
        try:
            lot = measure_lot(order, market, benchmark)
        except (PriceError, SymbolError) as exc:
            logger.warning("no prices for %s: %s", order.ticker, exc)
            result.unpriced[order.ticker] = str(exc)
            result.skipped_orders += 1
            continue
        if lot is None:
            result.skipped_orders += 1
        else:
            result.lots.append(lot)
    result.summary = summarise(result.lots, today)
    return result
