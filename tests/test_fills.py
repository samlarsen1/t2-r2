"""Orders filled in several goes: one history item per fill. Every order here is made up."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from conftest import item
from t2r2.ingest import IngestResult, ingest_history
from t2r2.ledger import Ledger
from t2r2.t212 import Trading212Error


class Source:
    def __init__(self, *pages: list[dict[str, Any]], fail_after: int | None = None) -> None:
        self.pages, self.fail_after, self.served = pages, fail_after, 0

    def history_pages(self) -> Iterator[list[dict[str, Any]]]:
        for page in self.pages:
            if self.served == self.fail_after:
                raise Trading212Error("history failed")
            self.served += 1
            yield page


def part(order_id: int, fill_id: int, quantity: float, price: float, *, side: str = "SELL",
         profit: float | None = 10.0, at: str = "2026-11-19T09:01:00Z") -> dict[str, Any]:
    made = item(order_id, side=side)
    made["order"]["filledQuantity"] = 4.0
    made["fill"].update(id=fill_id, quantity=quantity, price=price, filledAt=at)
    impact = made["fill"]["walletImpact"]
    impact.update(netValue=quantity * price - 1, taxes=[{"name": "FEE", "quantity": -1.0}])
    if profit is not None:
        impact["realisedProfitLoss"] = profit
    return made


FIRST = part(7, 71, 1.0, 100.0, at="2026-11-19T09:00:00Z")
LAST = part(7, 72, 3.0, 120.0, profit=50.0, at="2026-11-19T10:00:00Z")


def _read(ledger: Ledger, *pages: list[dict[str, Any]], **kwargs: Any) -> int:
    source = Source(*pages, **kwargs)
    ingest_history(ledger, source, IngestResult())
    ledger.attribute()
    return source.served


def _order(ledger: Ledger, order_id: int = 7) -> tuple[Any, ...]:
    with ledger.connect() as conn:
        row = conn.execute(
            "SELECT filled_quantity, fill_price, fill_value, taxes, realised_profit, filled_at"
            " FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    return tuple(row)


TOTALS = (4.0, 115.0, 458.0, 2.0, 60.0, "2026-11-19T09:00:00Z")


@pytest.mark.parametrize("pages", [([LAST, FIRST],), ([FIRST, LAST],), ([LAST], [FIRST])])
def test_an_order_is_the_total_of_its_fills(
    tmp_path: Path, pages: tuple[list[dict[str, Any]], ...]
) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    for _ in range(2):  # reading them again adds nothing
        _read(ledger, *pages)
        assert _order(ledger) == TOTALS
    [sale] = ledger.sales()
    assert sale.is_complete and sale.profit_gbp == 60
    [measured], _ = ledger.filled_orders()
    assert (measured.cost_gbp, measured.fees_gbp) == (458, 2)


def test_a_fill_on_a_later_page_is_still_new(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    _read(ledger, [item(1)])
    # The first page stores order 7 as final; its other fill, on the second page, is not known
    assert _read(ledger, [LAST], [FIRST], [item(1)], [item(0)]) == 3
    assert _order(ledger) == TOTALS


def test_one_fill_without_a_profit_makes_the_sale_unknown(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    _read(ledger, [LAST, part(7, 71, 1.0, 100.0, profit=None)])
    assert _order(ledger)[4] is None


def _as_version_4(path: Path) -> None:
    """Turn a ledger back into one that kept only one fill per order."""
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE fills")
    conn.execute("UPDATE meta SET value = '4' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()


def test_an_older_ledger_reads_all_of_history_once_more(tmp_path: Path) -> None:
    path = tmp_path / "ledger.db"
    ledger = Ledger(path)
    history = [[item(9)], [LAST], [FIRST], [item(1, status="CANCELLED")]]
    _read(ledger, [item(9)], [FIRST], [item(1, status="CANCELLED")])
    _as_version_4(path)

    assert _order(ledger)[0] == 1.0  # nothing changes until the history is read
    assert not ledger.sales()[0].is_complete
    with pytest.raises(Trading212Error):  # an interrupted read is started again
        _read(ledger, *history, fail_after=1)
    assert _read(ledger, *history) == 4
    assert _order(ledger) == TOTALS
    assert _read(ledger, *history) == 1  # and after that it stops at the first known page


def test_a_new_ledger_has_nothing_to_read_again(tmp_path: Path) -> None:
    with Ledger(tmp_path / "ledger.db").connect() as conn:
        assert conn.execute("SELECT key FROM meta").fetchall() == [("schema_version",)]
