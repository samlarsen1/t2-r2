"""Profit actually made by selling, added up by who placed the sale.

The figure is Trading212's own (``fill.walletImpact.realisedProfitLoss``), so it agrees with what
Trading212 shows. It is in the account currency, against the average price paid, and includes
currency moves. It leaves out fees and taxes, on the purchase and on the sale, so the fees of the
sales are given beside it.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Sale:
    """One filled sell order as the ledger holds it. Amounts are in GBP."""

    source: str
    strategy: str | None
    net_gbp: float | None  # received, after fees; None if not known in GBP
    fees_gbp: float
    profit_gbp: float | None  # None if Trading212 gave no figure
    is_complete: bool = True  # False when the ledger holds only some of the order's fills

    @property
    def is_known(self) -> bool:
        return self.net_gbp is not None and self.profit_gbp is not None


def summarise_sales(sales: Sequence[Sale]) -> list[dict[str, Any]]:
    """One row per source, one for all of them, and one per strategy where it is known.

    A sale without a figure is counted in ``unknown`` and left out of every amount.
    """
    groups: dict[tuple[str, str, str | None], list[Sale]] = defaultdict(list)
    for sale in sales:
        groups[("source", sale.source, None)].append(sale)
        groups[("source", "all", None)].append(sale)
        if sale.strategy:
            groups[("strategy", sale.source, sale.strategy)].append(sale)

    rows = []
    for (grouping, source, strategy), members in sorted(
        groups.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2] or "")
    ):
        known = [s for s in members if s.is_known]
        fees = sum(s.fees_gbp for s in known)
        sold = sum(s.net_gbp or 0.0 for s in known) + fees
        profit = sum(s.profit_gbp or 0.0 for s in known)
        cost = sold - profit
        rows.append({
            "grouping": grouping, "source": source, "strategy": strategy,
            "sales": len(members),
            "unknown": len(members) - len(known),
            "incomplete": sum(1 for s in members if not s.is_complete),
            "sold_gbp": round(sold, 2) if known else None,
            "cost_gbp": round(cost, 2) if known else None,
            "profit_gbp": round(profit, 2) if known else None,
            "profit_on_cost": profit / cost if known and cost > 0 else None,
            "fees_gbp": round(fees, 2) if known else None,
        })
    return rows
