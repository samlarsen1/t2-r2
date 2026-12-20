from __future__ import annotations

import csv
import json
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from t2core.prices import Bar, PriceError

from conftest import item
from t2r2 import cli
from t2r2.ingest import IngestResult, ingest_history
from t2r2.ledger import Ledger
from t2r2.performance import (
    FilledOrder,
    PerformanceError,
    measure,
    quote_currency,
    summarise,
    xirr,
)

START = date(2026, 11, 16)  # a Monday
TODAY = date(2027, 6, 30)


def trading_days(n: int, start: date = START) -> list[date]:
    days: list[date] = []
    day = start
    while len(days) < n:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def bars(closes: list[float], start: date = START) -> list[Bar]:
    return [Bar(d, c, c, c, c, c, 1000.0) for d, c in zip(trading_days(len(closes), start),
                                                         closes, strict=True)]


class FakePrices:
    def __init__(self, series: dict[str, list[Bar]]) -> None:
        self.series = series
        self.calls: list[str] = []

    def history(self, symbol: str, start: date, today: date | None = None) -> list[Bar]:
        self.calls.append(symbol)
        if symbol not in self.series:
            raise PriceError(f"Yahoo returned no prices for {symbol}")
        return [b for b in self.series[symbol] if start <= b.day <= (today or TODAY)]


def order(order_id: int = 1, ticker: str = "RIOl_EQ", side: str = "BUY", source: str = "t2-d2",
          cost: float = 100.0, fees: float = 0.0, filled_at: str = "2026-11-16T10:00:00Z",
          strategy: str | None = "mild") -> FilledOrder:
    return FilledOrder(order_id, ticker, side, source, False, strategy, filled_at, cost, fees)


def flat(n: int, value: float = 100.0) -> list[float]:
    return [value] * n


def test_a_buy_is_measured_against_the_same_money_in_the_benchmark() -> None:
    # The stock rises 1% a day for 30 days; the benchmark is flat until day 20, then +10%
    stock = [100.0 * 1.01**i for i in range(30)]
    bench = flat(20) + flat(10, 110.0)
    prices = FakePrices({"RIO.L": bars(stock), "VWRP.L": bars(bench)})

    result = measure([order(fees=1.0)], prices, today=TODAY)

    [lot] = result.lots
    assert lot.entry_day == START
    # Fees are lost on day one: 99% of the money grows with the stock
    assert lot.returns["5d"] == pytest.approx(0.99 * 1.01**5 - 1)
    assert lot.bench["5d"] == pytest.approx(0.0)
    assert lot.returns["20d"] == pytest.approx(0.99 * 1.01**20 - 1)
    assert lot.bench["20d"] == pytest.approx(0.10)
    assert lot.excess("20d") == pytest.approx(0.99 * 1.01**20 - 1.10)
    # Not enough history yet for 60 or 250 trading days
    assert lot.returns["60d"] is None and lot.returns["250d"] is None
    assert lot.returns["to_date"] == pytest.approx(0.99 * 1.01**29 - 1)
    assert lot.value_now_gbp == pytest.approx(100.0 * 0.99 * 1.01**29)
    assert lot.bench_value_now_gbp == pytest.approx(110.0)


def test_a_dollar_stock_includes_the_currency_move() -> None:
    # The stock is flat in dollars, but the pound falls from 1.25 to 1.00 dollars
    fx = [1.25] * 3 + [1.00] * 3
    prices = FakePrices({"NVDA": bars(flat(6)), "VWRP.L": bars(flat(6)),
                         "GBPUSD=X": bars(fx)})

    result = measure([order(ticker="NVDA_US_EQ")], prices, today=TODAY)

    [lot] = result.lots
    assert lot.returns["5d"] == pytest.approx(0.25)
    assert lot.returns["to_date"] == pytest.approx(0.25)


def test_a_sell_measures_the_shares_sold_from_then_on() -> None:
    # The stock falls 20% after the sale, so selling avoided a loss; fees don't apply
    prices = FakePrices({"RIO.L": bars(flat(5) + flat(5, 80.0)), "VWRP.L": bars(flat(10))})

    result = measure([order(side="SELL", source="t2-k2", fees=5.0)], prices, today=TODAY)

    [lot] = result.lots
    assert lot.returns["5d"] == pytest.approx(-0.20)
    assert lot.value_now_gbp is None


def test_a_fill_on_a_weekend_uses_the_last_close_before_it() -> None:
    prices = FakePrices({"RIO.L": bars([100.0, 101.0, 102.0, 103.0, 104.0, 110.0]),
                         "VWRP.L": bars(flat(6))})
    # Saturday 21 Nov: the entry is Friday 20 Nov's close (104)
    result = measure([order(filled_at="2026-11-21T09:00:00+00:00")], prices, today=TODAY)
    [lot] = result.lots
    assert lot.entry_day == date(2026, 11, 20)
    assert lot.returns["to_date"] == pytest.approx(110.0 / 104.0 - 1)


def test_unpriced_tickers_are_reported_and_the_rest_still_measured() -> None:
    prices = FakePrices({"RIO.L": bars(flat(6)), "VWRP.L": bars(flat(6))})

    result = measure([order(1), order(2, ticker="NVDA_US_EQ"), order(3, ticker="NVDA_US_EQ")],
                     prices, today=TODAY)

    assert [lot.order.order_id for lot in result.lots] == [1]
    assert set(result.unpriced) == {"NVDA_US_EQ"}
    assert result.skipped_orders == 2
    # The missing ticker is asked for once, not once per order
    assert prices.calls.count("NVDA") == 1


def test_no_benchmark_prices_fails_the_whole_run() -> None:
    with pytest.raises(PerformanceError, match="VWRP.L"):
        measure([order()], FakePrices({"RIO.L": bars(flat(6))}), today=TODAY)


def test_no_orders_needs_no_prices() -> None:
    prices = FakePrices({})
    assert measure([], prices, today=TODAY).lots == []
    assert prices.calls == []


def test_xirr() -> None:
    assert xirr([(date(2025, 1, 1), -100.0), (date(2026, 1, 1), 110.0)]) == pytest.approx(
        0.10, abs=1e-6)
    assert xirr([(date(2025, 1, 1), -100.0)]) is None
    assert xirr([]) is None


def test_summary_compares_sources_and_modes() -> None:
    stock = [100.0 * 1.01**i for i in range(70)]
    prices = FakePrices({"RIO.L": bars(stock), "VWRP.L": bars(flat(70)),
                         "NG.L": bars(flat(70, 50.0))})
    orders = [
        order(1, source="t2-d2", strategy="mild"),
        order(2, source="t2-d2", strategy="moderate", ticker="NGl_EQ"),
        order(3, source="manual", strategy=None, cost=300.0),
        order(4, source="t2-k2", side="SELL", strategy=None),
    ]
    result = measure(orders, prices, today=TODAY)

    by_key = {(r["grouping"], r["source"], r["strategy"], r["side"]): r for r in result.summary}
    d2 = by_key[("source", "t2-d2", None, "BUY")]
    assert d2["lots"] == 2 and d2["amount_gbp"] == 200.0
    # One lot beat the flat benchmark (RIO), one matched it (NG)
    assert d2["hit_rate"] == pytest.approx(0.5)
    assert d2["return_to_date"] == pytest.approx((1.01**69 - 1) / 2)
    assert d2["bench_return_to_date"] == pytest.approx(0.0)
    assert "xirr" not in d2  # under a year old
    a_year_on = summarise(result.lots, START + timedelta(days=400))
    d2_later = next(r for r in a_year_on if (r["grouping"], r["source"]) == ("source", "t2-d2")
                    and r["side"] == "BUY")
    assert d2_later["xirr"] is not None and d2_later["xirr"] > d2_later["bench_xirr"]
    assert by_key[("strategy", "t2-d2", "mild", "BUY")]["lots"] == 1
    assert by_key[("source", "manual", None, "BUY")]["amount_gbp"] == 300.0
    assert by_key[("source", "all", None, "BUY")]["lots"] == 3
    sell = by_key[("source", "t2-k2", None, "SELL")]
    assert "return_to_date" not in sell
    assert sell["avg_return_20d"] == pytest.approx(1.01**20 - 1)
    assert "t2-d2 " in result.summary_text()


def test_short_histories_get_no_xirr() -> None:
    prices = FakePrices({"RIO.L": bars(flat(6)), "VWRP.L": bars(flat(6))})
    lots = measure([order()], prices, today=TODAY).lots
    rows = summarise(lots, START + timedelta(days=10))
    assert rows and all("xirr" not in r for r in rows)
    # The same lots a year on do get one
    later = summarise(lots, START + timedelta(days=365))
    assert any("xirr" in r for r in later)


def test_quote_currency() -> None:
    assert quote_currency("NVDA") == "USD"
    assert quote_currency("NG.L") == "GBP"
    assert quote_currency("ASML.AS") == "EUR"
    assert quote_currency("BRK-B") == "USD"
    assert quote_currency("X.ZZ") is None


class Pages:
    def __init__(self, *pages: list[dict[str, Any]]) -> None:
        self.pages = list(pages)

    def history_pages(self) -> Iterator[list[dict[str, Any]]]:
        yield from self.pages


def test_ledger_round_trip_and_csv_export(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    unfilled = item(3, status="CANCELLED")
    no_value = item(4)
    no_value["fill"]["walletImpact"].pop("netValue")
    ingest_history(ledger, Pages([item(1), item(2, origin="IOS"), unfilled, no_value]),
                   IngestResult())
    ledger.attribute()

    orders, left_out = ledger.filled_orders()
    assert [(o.order_id, o.source, o.cost_gbp, o.fees_gbp) for o in orders] == [
        (1, "t2-d2", 120.6, 0.6), (2, "manual", 120.6, 0.6)]
    assert left_out == 1  # filled but without a fill value

    prices = FakePrices({"RIO.L": bars([4800.0, 4900.0, 5000.0, 5100.0, 5200.0, 5300.0, 5400.0],
                                       start=date(2026, 11, 19)),
                         "VWRP.L": bars(flat(7), start=date(2026, 11, 19))})
    result = measure(orders, prices, today=TODAY)
    ledger.replace_performance(result)
    ledger.replace_performance(result)  # rebuilt, not appended

    paths = {p.name: p for p in ledger.export_csv(tmp_path / "out")}
    with paths["lot_performance.csv"].open() as handle:
        rows = list(csv.DictReader(handle))
    assert [r["source"] for r in rows] == ["t2-d2", "manual"]
    # Pence prices need no conversion: only ratios are used
    assert float(rows[0]["return_5d"]) == pytest.approx((120.0 / 120.6) * 5300 / 4800 - 1)
    with paths["source_performance.csv"].open() as handle:
        summary = list(csv.DictReader(handle))
    assert {r["source"] for r in summary} == {"t2-d2", "manual", "all"}
    assert all(r["benchmark"] == "VWRP.L" for r in summary)


def test_performance_command_writes_a_contract_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setenv("T2R2_LEDGER_DB", str(tmp_path / "ledger.db"))
    ledger = Ledger(tmp_path / "ledger.db")
    ingest_history(ledger, Pages([item(1), item(2, ticker="NVDA_US_EQ")]), IngestResult())
    ledger.attribute()
    prices = FakePrices({"RIO.L": bars(flat(10), start=date(2026, 11, 19)),
                         "VWRP.L": bars(flat(10), start=date(2026, 11, 19))})
    monkeypatch.setattr(cli, "_price_store", lambda settings: prices)

    assert cli.main(["performance"]) == 0

    [path] = (tmp_path / "own-runs").glob("*.json")
    report = json.loads(path.read_text())
    assert (report["command"], report["status"]) == ("performance", "ok")
    assert report["result"]["lots"] == 1
    assert report["result"]["unpriced"] == {"NVDA_US_EQ": "Yahoo returned no prices for NVDA"}
    assert report["errors"] == ["NVDA_US_EQ: Yahoo returned no prices for NVDA"]
    assert "Unpriced: NVDA_US_EQ" in capsys.readouterr().out


def test_performance_command_fails_without_benchmark_prices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setenv("T2R2_LEDGER_DB", str(tmp_path / "ledger.db"))
    ledger = Ledger(tmp_path / "ledger.db")
    ingest_history(ledger, Pages([item(1)]), IngestResult())
    monkeypatch.setattr(cli, "_price_store", lambda settings: FakePrices({}))
    assert cli.main(["performance"]) == 1


def test_an_unpriceable_benchmark_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setenv("T2R2_LEDGER_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("T2R2_BENCHMARK", "VWRL.ZZ")
    assert cli.main(["performance"]) == 2
