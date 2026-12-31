"""The ledger: one SQLite file of runs, orders and fills, and who placed each order.

Every write is an upsert by a natural key (run id, Trading212 order id or fill id), so ingesting
the same run reports or history again never duplicates anything. Attribution is recomputed after
every ingest, so a run report that arrives late corrects an earlier guess.

An order can be filled in several goes. Each fill is a row in ``fills``, and the order's own fill
columns are their totals.
"""

from __future__ import annotations

import csv
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .history import AUTOMATIC_ORIGINS, TRADE_FILL_TYPE, OrderRow
from .performance import HORIZONS, FilledOrder, PerformanceResult
from .realised import Sale
from .runs import RunOrder, RunRow

SCHEMA_VERSION = 5
# Marks a ledger whose whole history has to be read again: no order was stored before this
READ_ALL_AGAIN = "1970-01-01T00:00:00+00:00"

_TEXT = "TEXT"
_LOT_TYPES = {"source": _TEXT, "side": _TEXT, "ticker": _TEXT, "symbol": _TEXT,
              "strategy": _TEXT, "entry_day": _TEXT, "last_day": _TEXT, "computed_at": _TEXT,
              "source_inferred": "INTEGER", "days": "INTEGER"}
_SUMMARY_TYPES = {"grouping": _TEXT, "source": _TEXT, "strategy": _TEXT, "side": _TEXT,
                  "benchmark": _TEXT, "computed_at": _TEXT, "lots": "INTEGER"}

# Per-horizon columns, e.g. return_5d, bench_5d, excess_5d
_LOT_HORIZON_COLUMNS = [f"{kind}_{h}d" for h in HORIZONS for kind in ("return", "bench", "excess")]
_SUMMARY_HORIZON_COLUMNS = [f"avg_{kind}_{h}d" for h in HORIZONS for kind in ("return", "excess")]
LOT_COLUMNS = [
    "order_id", "source", "source_inferred", "side", "ticker", "symbol", "strategy",
    "entry_day", "last_day", "days", "cost_gbp", "fees_gbp", "value_now_gbp",
    "bench_value_now_gbp", "return_to_date", "bench_to_date", "excess_to_date",
    *_LOT_HORIZON_COLUMNS, "computed_at",
]
SUMMARY_COLUMNS = [
    "grouping", "source", "strategy", "side", "lots", "amount_gbp", "value_now_gbp",
    "bench_value_now_gbp", "return_to_date", "bench_return_to_date", "excess_to_date",
    "hit_rate", "xirr", "bench_xirr", *_SUMMARY_HORIZON_COLUMNS, "benchmark", "computed_at",
]
REALISED_COLUMNS = [
    "grouping", "source", "strategy", "sales", "unknown", "incomplete", "sold_gbp", "cost_gbp",
    "profit_gbp", "profit_on_cost", "fees_gbp", "computed_at",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id     TEXT PRIMARY KEY,
    droid      TEXT NOT NULL,
    command    TEXT NOT NULL,
    started_at TEXT NOT NULL,
    status     TEXT NOT NULL,
    dry_run    INTEGER,
    summary    TEXT NOT NULL
);
-- Orders a droid's run report says it placed
CREATE TABLE IF NOT EXISTS run_orders (
    order_id INTEGER PRIMARY KEY,
    droid    TEXT NOT NULL,
    run_id   TEXT NOT NULL REFERENCES runs(run_id),
    ticker   TEXT,
    strategy TEXT,
    reason   TEXT
);
-- Every order in Trading212's history, with the totals of its fills
CREATE TABLE IF NOT EXISTS orders (
    order_id        INTEGER PRIMARY KEY,
    ticker          TEXT NOT NULL,
    side            TEXT,
    type            TEXT,
    status          TEXT,
    origin          TEXT,
    quantity        REAL,
    filled_quantity REAL,
    limit_price     REAL,
    fill_price      REAL,
    fill_value      REAL,
    fx_rate         REAL,
    taxes           REAL,
    currency        TEXT,
    created_at      TEXT,
    filled_at       TEXT,
    -- TRADE, or STOCK_SPLIT, FOP (shares transferred in) and so on; NULL in the older flat shape
    fill_type       TEXT,
    -- Trading212's profit on a sell, before fees; NULL for a buy, or when it gave none
    realised_profit REAL,
    -- t2-d2 | t2-k2 | manual | automatic | non-trade | unknown
    source          TEXT NOT NULL DEFAULT 'unknown',
    -- 1 when the source was guessed from the side, with no run report naming the order
    source_inferred INTEGER NOT NULL DEFAULT 0,
    run_id          TEXT,
    raw             TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
-- Each fill of an order: several when it was filled in several goes
CREATE TABLE IF NOT EXISTS fills (
    fill_id         INTEGER PRIMARY KEY,
    order_id        INTEGER NOT NULL,
    quantity        REAL,
    price           REAL,
    value           REAL,
    fx_rate         REAL,
    taxes           REAL,
    currency        TEXT,
    filled_at       TEXT,
    fill_type       TEXT,
    realised_profit REAL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS fills_order ON fills(order_id);
CREATE INDEX IF NOT EXISTS orders_ticker ON orders(ticker, filled_at);
CREATE INDEX IF NOT EXISTS orders_source ON orders(source, filled_at);
-- Derived by `t2r2 performance`: rebuilt in full on every run
CREATE TABLE IF NOT EXISTS lot_performance (
    order_id INTEGER PRIMARY KEY,
    {lot_columns}
);
CREATE TABLE IF NOT EXISTS source_performance (
    {summary_columns}
);
CREATE TABLE IF NOT EXISTS realised_profit (
    grouping       TEXT,
    source         TEXT,
    strategy       TEXT,
    sales          INTEGER,
    unknown        INTEGER,
    incomplete     INTEGER,
    sold_gbp       REAL,
    cost_gbp       REAL,
    profit_gbp     REAL,
    profit_on_cost REAL,
    fees_gbp       REAL,
    computed_at    TEXT
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

SCHEMA = SCHEMA.replace(
    "{lot_columns}", ",\n    ".join(f"{c} {_LOT_TYPES.get(c, 'REAL')}" for c in LOT_COLUMNS[1:])
).replace(
    "{summary_columns}",
    ",\n    ".join(f"{c} {_SUMMARY_TYPES.get(c, 'REAL')}" for c in SUMMARY_COLUMNS),
)

ATTRIBUTE = f"""
UPDATE orders SET
    source = CASE
        WHEN COALESCE(fill_type, '{TRADE_FILL_TYPE}') <> '{TRADE_FILL_TYPE}' THEN 'non-trade'
        WHEN origin = 'API'
            AND EXISTS (SELECT 1 FROM run_orders r WHERE r.order_id = orders.order_id)
            THEN (SELECT droid FROM run_orders r WHERE r.order_id = orders.order_id)
        WHEN origin = 'API' AND side = 'BUY' THEN 't2-d2'
        WHEN origin = 'API' AND side = 'SELL' THEN 't2-k2'
        WHEN origin IN ({", ".join(f"'{o}'" for o in sorted(AUTOMATIC_ORIGINS))}) THEN 'automatic'
        WHEN origin IS NULL THEN 'unknown'
        WHEN origin = 'API' THEN 'unknown'
        ELSE 'manual'
    END,
    source_inferred = CASE
        WHEN origin = 'API'
            AND NOT EXISTS (SELECT 1 FROM run_orders r WHERE r.order_id = orders.order_id)
            THEN 1
        ELSE 0
    END,
    run_id = (SELECT run_id FROM run_orders r WHERE r.order_id = orders.order_id)
"""  # nosec B608 - built from a constant set, not from input

EXPORT_TABLES = ("orders", "fills", "runs", "run_orders", "lot_performance", "source_performance",
                 "realised_profit")


# An order's fill columns from its fills. A sum with an unknown part is unknown, not smaller.
TOTAL_FILLS = """
UPDATE orders SET
    filled_quantity = f.quantity, fill_price = f.price, fill_value = f.value, fx_rate = f.fx_rate,
    taxes = f.taxes, currency = f.currency, filled_at = f.filled_at, fill_type = f.fill_type,
    realised_profit = f.realised_profit
FROM (
    SELECT order_id,
        SUM(quantity) AS quantity,
        SUM(price * quantity) / SUM(quantity) AS price,
        CASE WHEN COUNT(value) = COUNT(*) THEN SUM(value) END AS value,
        SUM(fx_rate * quantity) / SUM(quantity) AS fx_rate,
        SUM(taxes) AS taxes, MIN(currency) AS currency,
        MIN(filled_at) AS filled_at, MIN(fill_type) AS fill_type,
        CASE WHEN COUNT(realised_profit) = COUNT(*) THEN SUM(realised_profit) END
            AS realised_profit
    FROM fills WHERE order_id = ? GROUP BY order_id
) AS f
WHERE orders.order_id = f.order_id
"""

# Columns added to ``orders`` since the first schema, and how to fill them for older rows. The raw
# item is kept with every order, so they can be re-parsed in place.
_ADDED_COLUMNS = {
    "fill_type": ("TEXT", "UPDATE orders SET fill_type = json_extract(raw, '$.fill.type')"),
    "realised_profit": (
        "REAL",
        "UPDATE orders SET realised_profit ="
        " json_extract(raw, '$.fill.walletImpact.realisedProfitLoss') WHERE side = 'SELL'",
    ),
}


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring a ledger from an older schema up to date. Safe to run on every connection."""

    def missing() -> list[str]:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(orders)")}
        return [name for name in _ADDED_COLUMNS if name not in columns]

    def version() -> int:
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        return int(row[0]) if row else 0

    if version() >= SCHEMA_VERSION and not missing():
        return
    # One transaction, so an interrupted upgrade can't leave a column added but never filled
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        # Both are asked again: another process may have upgraded the ledger meanwhile
        for name in missing():
            kind, fill = _ADDED_COLUMNS[name]
            conn.execute(f"ALTER TABLE orders ADD COLUMN {name} {kind}")
            conn.execute(fill)
        if version() < 5 and conn.execute("SELECT 1 FROM orders LIMIT 1").fetchone():
            _start_fills(conn)
        conn.execute(
            "INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
        )


def _start_fills(conn: sqlite3.Connection) -> None:
    """Fill ``fills`` from a ledger that kept one fill per order, and ask for the rest.

    The other fills were never stored, so the next history read has to be a full one.
    """
    conn.execute(
        """
        INSERT OR IGNORE INTO fills
        SELECT json_extract(raw, '$.fill.id'), order_id, filled_quantity, fill_price, fill_value,
               fx_rate, taxes, currency, filled_at, fill_type, realised_profit, updated_at
        FROM orders WHERE json_type(raw, '$.fill.id') = 'integer'
        """
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta VALUES ('history_unfinished_since', ?)", (READ_ALL_AGAIN,)
    )


class Ledger:
    """The ledger file. Opens a connection per call, so it is safe to share between processes."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """A connection in one transaction, with the schema in place."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=30)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(SCHEMA)
            _migrate(conn)
            with conn:
                yield conn

    # ------------------------------------------------------------------ run reports

    def add_runs(self, runs: Iterable[tuple[RunRow, list[RunOrder]]]) -> tuple[int, int]:
        """Upsert runs and the orders they name. Returns (runs, orders) written."""
        run_count = order_count = 0
        with self.connect() as conn:
            for run, orders in runs:
                conn.execute(
                    "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(run_id) DO UPDATE"
                    " SET status = excluded.status, summary = excluded.summary",
                    (run.run_id, run.droid, run.command, run.started_at, run.status,
                     None if run.dry_run is None else int(run.dry_run), run.summary),
                )
                run_count += 1
                for order in orders:
                    conn.execute(
                        "INSERT OR REPLACE INTO run_orders VALUES (?, ?, ?, ?, ?, ?)",
                        (order.order_id, order.droid, order.run_id, order.ticker,
                         order.strategy, order.reason),
                    )
                    order_count += 1
        return run_count, order_count

    # ------------------------------------------------------------------ Trading212 history

    def begin_history(self) -> str | None:
        """Mark a history read as unfinished, until ``finish_history``.

        Returns when the earlier read that never finished began, or None if there wasn't one.
        That time is kept, however many reads in a row are interrupted.
        """
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'history_unfinished_since'"
            ).fetchone()
            if row is not None:
                return str(row[0])
            conn.execute("INSERT INTO meta VALUES ('history_unfinished_since', ?)",
                         (datetime.now(UTC).isoformat(),))
        return None

    def finish_history(self) -> None:
        """Record that a history read completed."""
        with self.connect() as conn:
            conn.execute("DELETE FROM meta WHERE key = 'history_unfinished_since'")

    def all_known(self, items: Sequence[OrderRow], *, before: str | None = None) -> bool:
        """Whether every one of ``items`` is stored: its order with a final status, and its fill.

        With ``before`` (an ISO time), only orders last written before it count.
        """
        with self.connect() as conn:
            return all(
                conn.execute(
                    "SELECT 1 FROM orders WHERE order_id = ?"
                    " AND status IN ('FILLED', 'CANCELLED', 'REJECTED')"
                    " AND (? IS NULL OR updated_at < ?)"
                    " AND (? IS NULL OR EXISTS (SELECT 1 FROM fills WHERE fill_id = ?))",
                    (o.order_id, before, before, o.fill_id, o.fill_id),
                ).fetchone()
                for o in items
            )

    def add_orders(self, orders: Iterable[OrderRow]) -> int:
        """Upsert history items, then total each order's fills. Returns how many orders."""
        now = datetime.now(UTC).isoformat()
        written: set[int] = set()
        with self.connect() as conn:
            for o in orders:
                conn.execute(
                    """
                    INSERT INTO orders (order_id, ticker, side, type, status, origin, quantity,
                        filled_quantity, limit_price, fill_price, fill_value, fx_rate, taxes,
                        currency, created_at, filled_at, fill_type, realised_profit, raw,
                        updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(order_id) DO UPDATE SET
                        ticker = excluded.ticker, side = excluded.side, type = excluded.type,
                        status = excluded.status, origin = excluded.origin,
                        quantity = excluded.quantity, filled_quantity = excluded.filled_quantity,
                        limit_price = excluded.limit_price, fill_price = excluded.fill_price,
                        fill_value = excluded.fill_value, fx_rate = excluded.fx_rate,
                        taxes = excluded.taxes, currency = excluded.currency,
                        created_at = excluded.created_at, filled_at = excluded.filled_at,
                        fill_type = excluded.fill_type,
                        realised_profit = excluded.realised_profit, raw = excluded.raw,
                        updated_at = excluded.updated_at
                    """,
                    (o.order_id, o.ticker, o.side, o.type, o.status, o.origin, o.quantity,
                     o.filled_quantity, o.limit_price, o.fill_price, o.fill_value, o.fx_rate,
                     o.taxes, o.currency, o.created_at, o.filled_at, o.fill_type,
                     o.realised_profit, o.raw, now),
                )
                if o.fill_id is not None:
                    conn.execute(
                        "INSERT OR REPLACE INTO fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (o.fill_id, o.order_id, o.filled_quantity, o.fill_price, o.fill_value,
                         o.fx_rate, o.taxes, o.currency, o.filled_at, o.fill_type,
                         o.realised_profit, now),
                    )
                written.add(o.order_id)
            conn.executemany(TOTAL_FILLS, [(order_id,) for order_id in written])
        return len(written)

    def attribute(self) -> dict[str, int]:
        """Recompute every order's source. Returns the number of orders per source."""
        with self.connect() as conn:
            conn.execute(ATTRIBUTE)
            rows = conn.execute(
                "SELECT source, COUNT(*) FROM orders GROUP BY source ORDER BY source"
            ).fetchall()
        return {source: count for source, count in rows}

    # ------------------------------------------------------------------ performance

    def filled_orders(self) -> tuple[list[FilledOrder], int]:
        """Filled trades with a GBP fill value, oldest first, and how many were left out.

        Partly filled orders count, for what filled. Splits, transfers in and other fills that
        aren't trades are not decisions, so they aren't measured or counted. An order is left out
        when it has no fill time or fill value, or its value isn't in GBP.
        """
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT o.order_id, o.ticker, o.side, o.source, o.source_inferred, r.strategy,
                       o.filled_at, o.fill_value, COALESCE(o.taxes, 0), o.currency
                FROM orders o LEFT JOIN run_orders r ON r.order_id = o.order_id
                WHERE o.status IN ('FILLED', 'PARTIALLY_FILLED') AND o.side IN ('BUY', 'SELL')
                  AND COALESCE(o.fill_type, '{TRADE_FILL_TYPE}') = '{TRADE_FILL_TYPE}'
                ORDER BY o.filled_at, o.order_id
                """  # nosec B608 - built from a constant, not from input
            ).fetchall()
        orders: list[FilledOrder] = []
        left_out = 0
        for (order_id, ticker, side, source, inferred, strategy, filled_at, value, taxes,
             currency) in rows:
            if not filled_at or not value or value <= 0 or currency not in (None, "GBP"):
                left_out += 1
                continue
            orders.append(FilledOrder(
                order_id=order_id, ticker=ticker, side=side, source=source,
                source_inferred=bool(inferred), strategy=strategy, filled_at=filled_at,
                cost_gbp=float(value), fees_gbp=min(float(taxes), float(value)),
            ))
        return orders, left_out

    def sales(self) -> list[Sale]:
        """Every filled sell that was a trade, with Trading212's profit on it where it gave one."""
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT o.source, r.strategy, o.fill_value, COALESCE(o.taxes, 0), o.currency,
                       o.realised_profit, o.filled_quantity,
                       ABS(json_extract(o.raw, '$.order.filledQuantity'))
                FROM orders o LEFT JOIN run_orders r ON r.order_id = o.order_id
                WHERE o.status IN ('FILLED', 'PARTIALLY_FILLED') AND o.side = 'SELL'
                  AND COALESCE(o.fill_type, '{TRADE_FILL_TYPE}') = '{TRADE_FILL_TYPE}'
                ORDER BY o.filled_at, o.order_id
                """  # nosec B608 - built from a constant, not from input
            ).fetchall()
        return [
            Sale(
                source=source, strategy=strategy,
                net_gbp=value if currency in (None, "GBP") else None,
                fees_gbp=float(taxes), profit_gbp=profit,
                # What the order says was filled, against the fills stored
                is_complete=not (filled and total) or total - filled <= total * 1e-6,
            )
            for source, strategy, value, taxes, currency, profit, filled, total in rows
        ]

    def replace_realised(self, summary: list[dict[str, Any]]) -> None:
        """Replace the realised profit table with ``summary``, in one transaction."""
        now = datetime.now(UTC).isoformat()
        with self.connect() as conn:
            conn.execute("DELETE FROM realised_profit")
            conn.executemany(
                f"INSERT INTO realised_profit VALUES ({', '.join('?' * len(REALISED_COLUMNS))})",  # nosec B608
                [[{**row, "computed_at": now}[c] for c in REALISED_COLUMNS] for row in summary],
            )

    def replace_performance(self, result: PerformanceResult) -> None:
        """Replace both performance tables with ``result``, in one transaction."""
        now = datetime.now(UTC).isoformat()
        lot_rows = []
        for lot in result.lots:
            o = lot.order
            row: dict[str, object] = {
                "order_id": o.order_id, "source": o.source,
                "source_inferred": int(o.source_inferred), "side": o.side, "ticker": o.ticker,
                "symbol": lot.symbol, "strategy": o.strategy,
                "entry_day": lot.entry_day.isoformat(), "last_day": lot.last_day.isoformat(),
                "days": lot.days, "cost_gbp": o.cost_gbp, "fees_gbp": o.fees_gbp,
                "value_now_gbp": lot.value_now_gbp, "bench_value_now_gbp": lot.bench_value_now_gbp,
                "return_to_date": lot.returns.get("to_date"),
                "bench_to_date": lot.bench.get("to_date"),
                "excess_to_date": lot.excess("to_date"), "computed_at": now,
            }
            for h in HORIZONS:
                row[f"return_{h}d"] = lot.returns.get(f"{h}d")
                row[f"bench_{h}d"] = lot.bench.get(f"{h}d")
                row[f"excess_{h}d"] = lot.excess(f"{h}d")
            lot_rows.append([row[c] for c in LOT_COLUMNS])
        summary_rows = [
            [{**s, "benchmark": result.benchmark, "computed_at": now}.get(c)
             for c in SUMMARY_COLUMNS]
            for s in result.summary
        ]
        with self.connect() as conn:
            conn.execute("DELETE FROM lot_performance")
            conn.execute("DELETE FROM source_performance")
            conn.executemany(
                f"INSERT INTO lot_performance VALUES ({', '.join('?' * len(LOT_COLUMNS))})",  # nosec B608
                lot_rows,
            )
            conn.executemany(
                f"INSERT INTO source_performance VALUES ({', '.join('?' * len(SUMMARY_COLUMNS))})",  # nosec B608
                summary_rows,
            )

    # ------------------------------------------------------------------ export

    def export_csv(self, folder: Path) -> list[Path]:
        """Write each table (without raw payloads) to ``folder/<table>.csv``."""
        folder.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        with self.connect() as conn:
            for table in EXPORT_TABLES:
                cursor = conn.execute(f"SELECT * FROM {table} ORDER BY 1")  # nosec B608
                columns = [d[0] for d in cursor.description if d[0] != "raw"]
                keep = [i for i, d in enumerate(cursor.description) if d[0] != "raw"]
                path = folder / f"{table}.csv"
                with path.open("w", newline="", encoding="utf-8") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(columns)
                    for row in cursor:
                        writer.writerow([row[i] for i in keep])
                written.append(path)
        return written
