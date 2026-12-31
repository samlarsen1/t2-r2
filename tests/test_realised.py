"""Profit made by selling. Every order here is made up."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from t2core.prices import PriceError

from conftest import item, write_report
from t2r2 import cli
from t2r2.config import load_settings
from t2r2.ingest import IngestResult, ingest_history, ingest_runs
from t2r2.ledger import Ledger
from t2r2.realised import Sale, summarise_sales


class Pages:
    def __init__(self, *items: dict[str, Any]) -> None:
        self.items = list(items)

    def history_pages(self) -> Iterator[list[dict[str, Any]]]:
        yield self.items


def sell(order_id: int, net: float, profit: float | None, *, fee: float = 0.0,
         origin: str = "IOS", **kwargs: Any) -> dict[str, Any]:
    made = item(order_id, side="SELL", origin=origin, **kwargs)
    impact = made["fill"]["walletImpact"]
    impact["netValue"] = net
    impact["taxes"] = [{"name": "CURRENCY_CONVERSION_FEE", "quantity": -fee}] if fee else []
    if profit is not None:
        impact["realisedProfitLoss"] = profit
    return made


def _rows(ledger: Ledger) -> dict[tuple[str, str | None], dict[str, Any]]:
    return {(r["source"], r["strategy"]): r for r in summarise_sales(ledger.sales())}


def test_adds_up_profit_by_who_sold(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    settings = load_settings({"T2R2_APPS_DIR": str(tmp_path / "apps")}, need_key=False)
    write_report(tmp_path / "apps", "t2-k2", "a.json",
                 {"decisions": [{"ticker": "RIOl_EQ", "order": {"id": 1}}]})
    ingest_runs(ledger, settings, IngestResult())
    dollar = sell(2, 109.0, 10.0, fee=1.0, ticker="NVDA_US_EQ")  # sold for 110, bought for 100
    dollar["fill"]["walletImpact"]["fxRate"] = 1.25
    ingest_history(ledger, Pages(
        sell(1, 150.0, 50.0, origin="API"),
        dollar,
        sell(3, 80.0, -20.0),
        item(4),  # a buy
        sell(5, 500.0, 400.0, fill_type="STOCK_SPLIT"),
    ), IngestResult())
    ledger.attribute()

    rows = _rows(ledger)
    assert set(rows) == {("all", None), ("manual", None), ("t2-k2", None), ("t2-k2", "harvest")}
    k2 = rows[("t2-k2", None)]
    assert (k2["sales"], k2["sold_gbp"], k2["cost_gbp"], k2["profit_gbp"]) == (1, 150, 100, 50)
    assert k2["profit_on_cost"] == pytest.approx(0.5)
    mine = rows[("manual", None)]
    assert (mine["sold_gbp"], mine["cost_gbp"], mine["profit_gbp"]) == (190, 200, -10)
    assert mine["fees_gbp"] == 1
    assert mine["profit_on_cost"] == pytest.approx(-0.05)
    assert rows[("all", None)]["profit_gbp"] == 40


def test_a_sale_without_the_figure_is_unknown_not_zero(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    euros = sell(3, 60.0, 6.0)
    euros["fill"]["walletImpact"]["currency"] = "EUR"
    ingest_history(ledger, Pages(sell(1, 120.0, 20.0), sell(2, 70.0, None), euros),
                   IngestResult())
    ledger.attribute()

    row = _rows(ledger)[("manual", None)]
    assert (row["sales"], row["unknown"]) == (3, 2)
    assert (row["sold_gbp"], row["profit_gbp"]) == (120, 20)
    [none_known, _] = summarise_sales([Sale("manual", None, 70.0, 0.0, None)])
    assert none_known["unknown"] == 1 and none_known["profit_gbp"] is None


def test_partly_filled_orders_count_and_missing_fills_are_flagged(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    part_filled = sell(1, 48.0, 8.0, status="PARTIALLY_FILLED")
    part_filled["order"]["filledQuantity"] = part_filled["fill"]["quantity"] = -1.0
    several_fills = sell(2, 24.0, 4.0)
    several_fills["fill"]["quantity"] = 0.5  # one of the fills of an order for 2.5
    by_value = sell(3, 120.0, 20.0)
    by_value["order"].pop("filledQuantity")
    ingest_history(ledger, Pages(part_filled, several_fills, by_value), IngestResult())
    ledger.attribute()

    row = _rows(ledger)[("manual", None)]
    assert (row["sales"], row["unknown"], row["incomplete"]) == (3, 0, 1)
    assert row["profit_gbp"] == 32


def test_an_older_ledger_is_filled_in_once_from_the_raw_items(tmp_path: Path) -> None:
    path = tmp_path / "ledger.db"
    ingest_history(Ledger(path), Pages(sell(1, 120.0, 20.0), item(2)), IngestResult())
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE orders DROP COLUMN realised_profit")
    conn.execute("DROP TABLE realised_profit")
    conn.commit()
    conn.close()

    for _ in range(2):
        with Ledger(path).connect() as conn:
            assert conn.execute(
                "SELECT realised_profit FROM orders ORDER BY order_id").fetchall() == [
                (20.0,), (None,)]
            assert conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'").fetchone() == ("4",)


def test_an_interrupted_upgrade_starts_again(tmp_path: Path) -> None:
    path = tmp_path / "ledger.db"
    ingest_history(Ledger(path), Pages(sell(1, 120.0, 20.0)), IngestResult())
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE orders DROP COLUMN realised_profit")
    conn.execute("UPDATE orders SET raw = 'not json'")
    conn.commit()
    with pytest.raises(sqlite3.OperationalError), Ledger(path).connect():
        pass
    assert "realised_profit" not in [r[1] for r in conn.execute("PRAGMA table_info(orders)")]
    conn.close()


def test_the_command_shows_it_even_without_prices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class NoPrices:
        def history(self, *_: Any) -> list[Any]:
            raise PriceError("no prices")

    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setenv("T2R2_LEDGER_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setattr(cli, "_price_store", lambda settings: NoPrices())
    several_fills = sell(2, 24.0, 4.0)
    several_fills["fill"]["quantity"] = 0.5
    ledger = Ledger(tmp_path / "ledger.db")
    ingest_history(ledger, Pages(sell(1, 120.0, 20.0), several_fills, sell(3, 9.0, None)),
                   IngestResult())
    ledger.attribute()

    for _ in range(2):  # the table is replaced, not added to
        assert cli.main(["performance"]) == 1

    out = capsys.readouterr().out
    assert "+24.00" in out and "+20.0%" in out
    assert "Not counted: 1 sales" in out and "Counted in part: 1 sales" in out
    report = json.loads(next((tmp_path / "own-runs").glob("*.json")).read_text())
    assert [r["source"] for r in report["result"]["realised"]] == ["all", "manual"]
    with ledger.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM realised_profit").fetchone() == (2,)
