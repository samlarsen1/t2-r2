"""Fill the ledger from run reports and Trading212's order history."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .config import TRADING_DROIDS, Settings
from .history import parse_item
from .ledger import READ_ALL_AGAIN, Ledger
from .runs import read_runs

logger = logging.getLogger(__name__)


class HistorySource(Protocol):
    def history_pages(self) -> Iterable[list[dict[str, Any]]]: ...


@dataclass
class IngestResult:
    runs: int = 0
    run_orders: int = 0
    pages: int = 0
    orders: int = 0
    skipped_items: int = 0
    by_source: dict[str, int] = field(default_factory=dict)

    def summary(self) -> str:
        sources = ", ".join(f"{k} {v}" for k, v in self.by_source.items()) or "none"
        return (f"{self.runs} run reports ({self.run_orders} orders named), "
                f"{self.orders} orders from {self.pages} history pages; by source: {sources}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "runs": self.runs,
            "run_orders": self.run_orders,
            "history_pages": self.pages,
            "orders": self.orders,
            "skipped_items": self.skipped_items,
            "by_source": self.by_source,
        }


def ingest_runs(ledger: Ledger, settings: Settings, result: IngestResult) -> None:
    for droid in TRADING_DROIDS:
        runs, orders = ledger.add_runs(read_runs(droid, settings.runs_dir(droid)))
        result.runs += runs
        result.run_orders += orders


def ingest_history(
    ledger: Ledger, source: HistorySource, result: IngestResult, *, full: bool = False
) -> None:
    """Store history pages, newest first, until a page holds nothing new.

    A page is "nothing new" when every order on it is already stored with a final status
    (filled, cancelled or rejected), and so is every fill. ``full`` reads every page.

    If the last read didn't finish, the orders it stored don't count: there may be a gap below
    them, so reading goes on to the orders stored before that read began.
    """
    unfinished_since = ledger.begin_history()
    if unfinished_since == READ_ALL_AGAIN:
        logger.info("reading the whole history again, for fills an older version didn't keep")
    elif unfinished_since is not None:
        logger.warning("the history read begun at %s didn't finish; reading past its orders",
                       unfinished_since)
    for page in source.history_pages():
        result.pages += 1
        rows = []
        for item in page:
            row = parse_item(item)
            if row is None:
                result.skipped_items += 1
            else:
                rows.append(row)
        nothing_new = ledger.all_known(rows, before=unfinished_since)
        result.orders += ledger.add_orders(rows)
        if not full and rows and nothing_new:
            logger.info("history caught up after %d pages", result.pages)
            break
    ledger.finish_history()
