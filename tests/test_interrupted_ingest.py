"""A history read that fails part way must not leave a permanent gap in the ledger."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from conftest import item
from t2r2.ingest import IngestResult, ingest_history
from t2r2.ledger import Ledger
from t2r2.t212 import Trading212Error


class Source:
    """Serves ``pages``, or fails once it has served ``fail_after`` of them."""

    def __init__(self, pages: list[list[dict[str, Any]]], fail_after: int | None = None) -> None:
        self.pages = pages
        self.fail_after = fail_after
        self.served = 0

    def history_pages(self) -> Iterator[list[dict[str, Any]]]:
        for page in self.pages:
            if self.served == self.fail_after:
                raise Trading212Error("history failed")
            self.served += 1
            yield page


def _pages(*order_ids: int) -> list[list[dict[str, Any]]]:
    """One order a page."""
    return [[item(order_id)] for order_id in order_ids]


def _read(ledger: Ledger, source: Source, *, full: bool = False) -> int:
    ingest_history(ledger, source, IngestResult(), full=full)
    return source.served


def _interrupt(ledger: Ledger, source: Source) -> None:
    with pytest.raises(Trading212Error):
        ingest_history(ledger, source, IngestResult())


def _stored(ledger: Ledger) -> list[int]:
    with ledger.connect() as conn:
        return [row[0] for row in conn.execute("SELECT order_id FROM orders ORDER BY order_id")]


def test_an_interrupted_first_read_is_completed_by_the_next(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    pages = _pages(5, 4, 3, 2, 1)
    _interrupt(ledger, Source(pages, fail_after=2))
    assert _stored(ledger) == [4, 5]

    assert _read(ledger, Source(pages)) == 5
    assert _stored(ledger) == [1, 2, 3, 4, 5]

    # That read completed, so the next one stops at the first page it knows
    assert _read(ledger, Source(pages)) == 1


def test_reading_stops_at_orders_stored_before_the_interruptions(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    _read(ledger, Source(_pages(2, 1)))

    pages = _pages(6, 5, 4, 3, 2, 1)
    _interrupt(ledger, Source(pages, fail_after=2))
    _interrupt(ledger, Source(pages, fail_after=3))  # keeps the first interruption's marker

    assert _read(ledger, Source(pages)) == 5  # order 2 was stored before either
    assert _stored(ledger) == [1, 2, 3, 4, 5, 6]


def test_a_full_read_clears_the_marker(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    pages = _pages(3, 2, 1)
    _interrupt(ledger, Source(pages, fail_after=1))
    assert _read(ledger, Source(pages), full=True) == 3
    assert _read(ledger, Source(pages)) == 1


def test_an_uninterrupted_ledger_stops_at_the_first_known_page(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    _read(ledger, Source(_pages(3, 2, 1)))
    assert _read(ledger, Source(_pages(4, 3, 2, 1))) == 2
