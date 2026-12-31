#!/usr/bin/env python3
"""Print T2 performance by who bought, over which period, from t2-r2's ledger.

Read-only, and needs nothing but Python. Shows percentages, never amounts of money.

    performance.py [--ledger var/ledger.db]
"""

from __future__ import annotations

import argparse
import os
import shlex
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

YOU = ("manual", "automatic")
SHORT_DAYS = 365  # a yearly rate means little before this
MIN_LOTS = 30
HORIZONS = (5, 20, 60, 250)
# What the benchmark fund tracks. Any other is shown by its symbol alone.
INDEXES = {"VWRP.L": "FTSE All-World", "VWRL.L": "FTSE All-World"}


@dataclass(frozen=True)
class Lot:
    source: str
    symbol: str
    bought: date
    cost: float
    now: float
    index_now: float
    excess: dict[int, float | None]


def find_ledger(named: str | None) -> Path:
    """The named ledger, or the deployed t2-r2's, by T2_APPS or t2-hq's deploy.conf."""
    if named:
        return Path(named).expanduser()
    apps = os.environ.get("T2_APPS")
    conf = Path.home() / ".config/t2/deploy.conf"
    if not apps and conf.is_file():
        for line in conf.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("T2_APPS="):
                words = shlex.split(line.strip().removeprefix("T2_APPS="), comments=True)
                apps = os.path.expandvars(words[0]) if words else None
    if not apps:
        raise SystemExit("Set T2_APPS, or name the ledger with --ledger.")
    return Path(apps).expanduser() / "t2-r2/var/ledger.db"


def load(ledger: Path) -> tuple[list[Lot], date, str, int]:
    """The measured buys, the day the prices run to, the benchmark, and buys left out."""
    if not ledger.is_file():
        raise SystemExit(f"No ledger at {ledger}.")
    conn = sqlite3.connect(f"{ledger.resolve().as_uri()}?mode=ro", uri=True)
    try:
        horizons = ", ".join(f"excess_{h}d" for h in HORIZONS)
        rows = conn.execute(
            "SELECT source, symbol, entry_day, cost_gbp, value_now_gbp, bench_value_now_gbp, "  # nosec B608
            f"last_day, {horizons} FROM lot_performance WHERE side = 'BUY'"
        ).fetchall()
        found = conn.execute("SELECT benchmark FROM source_performance LIMIT 1").fetchone()
        (bought,) = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE side = 'BUY' AND status = 'FILLED' "
            "AND source <> 'non-trade'"
        ).fetchone()
    finally:
        conn.close()
    lots = [
        Lot(r[0], r[1], date.fromisoformat(r[2]), r[3], r[4], r[5],
            dict(zip(HORIZONS, r[7:], strict=True)))
        for r in rows
        if r[4] is not None and r[5] is not None
    ]
    if not lots:
        raise SystemExit("The ledger has no measured buys yet. Run `t2r2 performance` first.")
    return lots, date.fromisoformat(max(r[6] for r in rows)), str(found[0]), bought - len(lots)


def yearly(flows: Sequence[tuple[date, float]], end: date, value: float) -> float | None:
    """The yearly rate at which the purchases would have grown to ``value``."""
    def grown(rate: float) -> float:
        return sum(cost * (1 + rate) ** ((end - day).days / 365) for day, cost in flows)

    low, high = -0.99, 10.0
    if not grown(low) <= value <= grown(high):
        return None
    for _ in range(100):
        middle = (low + high) / 2
        low, high = (middle, high) if grown(middle) < value else (low, middle)
    return (low + high) / 2


def length(days: float) -> str:
    if days < 60:
        return f"{days:.0f} days"
    return f"{days / 30.44:.0f} months" if days < 730 else f"{days / 365.25:.1f} years"


def row(label: str, lots: Sequence[Lot], end: date) -> str:
    cost = sum(lot.cost for lot in lots)
    now, index = sum(lot.now for lot in lots), sum(lot.index_now for lot in lots)
    first = min(lot.bought for lot in lots)
    held = sum(lot.cost * (end - lot.bought).days for lot in lots) / cost
    rates = "too soon"
    if (end - first).days >= SHORT_DAYS:
        flows = [(lot.bought, lot.cost) for lot in lots]
        mine, theirs = yearly(flows, end, now), yearly(flows, end, index)
        rates = "–" if mine is None or theirs is None else f"{mine:+.1%} vs {theirs:+.1%}"
    beat = sum(lot.now > lot.index_now for lot in lots) / len(lots)
    return (
        f"| {label} | {first:%-d %b %Y} | {length(held)} | {len(lots)} | {now / cost - 1:+.1%} "
        f"| {index / cost - 1:+.1%} | {(now - index) / cost * 100:+.1f} pts | {rates} "
        f"| {beat:.0%} |"
    )


def drivers(lots: Sequence[Lot]) -> str:
    """The stocks that moved the result against the index most, in points of the money invested."""
    cost = sum(lot.cost for lot in lots)
    ahead: dict[str, float] = {}
    for lot in lots:
        ahead[lot.symbol] = ahead.get(lot.symbol, 0) + (lot.now - lot.index_now) / cost * 100
    ranked = sorted(ahead.items(), key=lambda item: -item[1])
    best = [f"{name} {points:+.1f}" for name, points in ranked[:3] if points > 0]
    worst = [f"{name} {points:+.1f}" for name, points in ranked[::-1][:3] if points < 0]
    return f"helped: {', '.join(best) or 'none'}; hurt: {', '.join(worst) or 'none'}"


def report(ledger: Path) -> str:
    lots, end, benchmark, left_out = load(ledger)
    you = [lot for lot in lots if lot.source in YOU]
    droids = sorted({lot.source for lot in lots} - set(YOU))
    groups: list[tuple[str, list[Lot]]] = [("**Everything**", lots), ("**You**", you)]
    groups += [
        (f"– {label}", [lot for lot in lots if lot.source == source])
        for label, source in (("bought by hand", "manual"), ("pies and auto-invest", "automatic"))
    ]
    for name in droids:
        own = [lot for lot in lots if lot.source == name]
        since = min(lot.bought for lot in own)
        groups.append((f"**{name}**", own))
        groups.append(
            (f"– you, since {name} started", [lot for lot in you if lot.bought >= since])
        )
    groups = [(label, members) for label, members in groups if members]

    index = INDEXES.get(benchmark, benchmark)
    fund = f"{benchmark}, a fund that tracks the {index} index" if index != benchmark else index
    name = benchmark.split(".")[0]
    out = [
        f"Prices to {end:%-d %B %Y}. Index: the same money in {fund}, on the same days.",
        "",
        "| Who bought | Buying since | Average time held | Buys | Return "
        f"| Index ({name}) | vs index ({name}) | Per year, vs index | Buys that beat it |",
        "|---|---|---|---|---|---|---|---|---|",
        *(row(label, members, end) for label, members in groups),
        "",
        "Facts for the commentary:",
        *(f"- {label.strip('*– ')} {drivers(members)}" for label, members in groups),
    ]
    for name in droids:
        own = [lot for lot in lots if lot.source == name]
        after = []
        for h in HORIZONS:
            known = [x for lot in own if (x := lot.excess[h]) is not None]
            if known:
                mean = sum(known) / len(known)
                after.append(f"{h} trading days {mean:+.1%} ({len(known)} buys)")
        out.append(f"- {name} average lead over the index after: {'; '.join(after) or 'too soon'}")
    out += [
        f"- CAUTION: {label.strip('*– ')} has only {len(members)} buy{'s' * (len(members) > 1)}"
        for label, members in groups
        if len(members) < MIN_LOTS
    ]
    if left_out > 0:
        out.append(f"- {left_out} buys left out: no usable prices")
    age = (date.today() - end).days
    if age > 5:
        out.append(f"- CAUTION: the newest price is {age} days old, so the report may be stale")
    return "\n".join(out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--ledger", help="ledger file (default: the deployed t2-r2's)")
    print(report(find_ledger(parser.parse_args(argv).ledger)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
