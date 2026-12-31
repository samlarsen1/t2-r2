"""``t2r2``: the trade ledger droid.

    t2r2 ingest [--full] [--no-t212]   run reports + Trading212 order history -> ledger
    t2r2 performance                   per-lot returns vs the shadow benchmark, and the profit
                                       made by selling (no Trading212 call)
    t2r2 export DIR                    each ledger table as CSV
    t2r2 sources                       orders per source (no Trading212 call)
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from .config import ConfigError, Settings, load_settings
from .ingest import IngestResult, ingest_history, ingest_runs
from .ledger import Ledger
from .performance import PerformanceError, PerformanceResult, measure
from .realised import summarise_sales
from .t2contract import Exit, RunReport, Skipped, run_lock, t212_lock
from .t212 import Trading212Error, Trading212Reader

DROID = "t2-r2"
PACKAGE = "t2r2"  # the name in pyproject.toml, which isn't the droid's name
logger = logging.getLogger("t2r2")


def _version() -> str:
    """The deployed release, which ``t2-deploy`` names, or else what the installed package says."""
    if released := os.getenv("T2_VERSION"):
        return released
    try:
        return version(PACKAGE)
    except PackageNotFoundError:
        return "unknown"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="t2r2", description="T2 trade ledger")
    sub = parser.add_subparsers(dest="command", required=True)
    ingest = sub.add_parser("ingest", help="fill the ledger")
    ingest.add_argument("--full", action="store_true",
                        help="read all of Trading212's order history, not just what's new")
    ingest.add_argument("--no-t212", action="store_true",
                        help="read run reports only; don't call Trading212")
    ingest.add_argument("--report", type=Path, help="write the run report here")
    performance = sub.add_parser(
        "performance", help="measure every filled order against the shadow benchmark"
    )
    performance.add_argument("--report", type=Path, help="write the run report here")
    export = sub.add_parser("export", help="write each table to CSV")
    export.add_argument("folder", type=Path)
    sub.add_parser("sources", help="orders per source")
    return parser


def _ingest(args: argparse.Namespace, settings: Settings, report: RunReport) -> Exit:
    ledger = Ledger(settings.ledger_db)
    result = IngestResult()
    try:
        with run_lock(DROID):
            ingest_runs(ledger, settings, result)
            if not args.no_t212:
                with t212_lock(), Trading212Reader(
                    settings.api_key, settings.api_secret, settings.base_url,
                    page_seconds=settings.history_page_seconds,
                ) as reader:
                    ingest_history(ledger, reader, result, full=args.full)
            result.by_source = ledger.attribute()
    except Skipped as exc:
        return report.finish(Exit.SKIPPED, exc.reason)
    except Trading212Error as exc:
        result.by_source = ledger.attribute()
        return report.finish(Exit.FAILED, "Trading212 history failed", result.to_dict(),
                             [str(exc)])
    print(result.summary())
    return report.finish(Exit.OK, result.summary(), result.to_dict())


def _price_store(settings: Settings) -> Any:
    """t2-core's price store (Yahoo Finance), imported late so other commands stay fast."""
    from t2core.prices import PriceStore

    return PriceStore(settings.price_db)


def _print_summary(result: PerformanceResult) -> None:
    def pct(value: Any) -> str:
        return f"{value:+.1%}" if isinstance(value, float) else "-"

    print(f"Benchmark: {result.benchmark}. Buys: value now vs the same money in the benchmark."
          " Sells: excess return of the shares sold over the next 60 trading days"
          " (negative = selling helped).")
    header = ("source", "side", "lots", "amount £", "return", "bench", "excess", "hit",
              "xirr", "bench", "60d exc")
    widths = (10, 5, 5, 10, 8, 8, 8, 8, 8, 8, 9)
    print("".join(h.ljust(w) if i < 2 else h.rjust(w)
                  for i, (h, w) in enumerate(zip(header, widths, strict=True))))
    for row in result.summary:
        if row["grouping"] != "source":
            continue
        cells = (row["source"], row["side"], str(row["lots"]), f"{row['amount_gbp']:,.0f}",
                 pct(row.get("return_to_date")), pct(row.get("bench_return_to_date")),
                 pct(row.get("excess_to_date")), pct(row.get("hit_rate")), pct(row.get("xirr")),
                 pct(row.get("bench_xirr")), pct(row.get("avg_excess_60d")))
        print("".join(c.ljust(w) if i < 2 else c.rjust(w)
                      for i, (c, w) in enumerate(zip(cells, widths, strict=True))))
    if result.unpriced:
        print(f"Unpriced: {', '.join(sorted(result.unpriced))}")


def _print_realised(summary: list[dict[str, Any]]) -> None:
    rows = [r for r in summary if r["grouping"] == "source"]
    if not rows:
        return
    print("\nProfit made by selling, as Trading212 reports it: against the average price paid,"
          " before fees.")
    header = ("source", "sales", "sold £", "cost £", "profit £", "profit", "fees £")
    widths = (10, 7, 11, 11, 11, 9, 9)

    def show(cells: tuple[str, ...]) -> None:
        print("".join(c.ljust(w) if i == 0 else c.rjust(w)
                      for i, (c, w) in enumerate(zip(cells, widths, strict=True))))

    def money(value: float | None, spec: str = ",.2f") -> str:
        return "-" if value is None else format(value, spec)

    show(header)
    for row in rows:
        show((row["source"], str(row["sales"]), money(row["sold_gbp"]), money(row["cost_gbp"]),
              money(row["profit_gbp"], "+,.2f"), money(row["profit_on_cost"], "+.1%"),
              money(row["fees_gbp"])))
    [total] = [r for r in rows if r["source"] == "all"]
    if total["unknown"]:
        print(f"Not counted: {total['unknown']} sales with no profit figure from Trading212.")
    if total["incomplete"]:
        print(f"Counted in part: {total['incomplete']} sales with fills that the ledger doesn't"
              " have yet. The next full history read adds them.")


def _performance(settings: Settings, report: RunReport) -> Exit:
    ledger = Ledger(settings.ledger_db)
    try:
        with run_lock(DROID):
            # Needs no prices, so it is stored even if the comparison below fails
            realised = summarise_sales(ledger.sales())
            ledger.replace_realised(realised)
            orders, left_out = ledger.filled_orders()
            result = measure(orders, _price_store(settings), benchmark=settings.benchmark)
            result.skipped_orders += left_out
            ledger.replace_performance(result)
    except Skipped as exc:
        return report.finish(Exit.SKIPPED, exc.reason)
    except PerformanceError as exc:
        _print_realised(realised)
        return report.finish(Exit.FAILED, "performance failed", {"realised": realised},
                             [str(exc)])
    _print_summary(result)
    _print_realised(realised)
    errors = [f"{ticker}: {reason}" for ticker, reason in sorted(result.unpriced.items())]
    return report.finish(Exit.OK, result.summary_text(),
                         {**result.to_dict(), "realised": realised}, errors or None)


def main(argv: list[str] | None = None) -> int:
    """Run a command; exit codes follow the droid contract (0 ok, 1 failed, 2 config, 3 skip)."""
    load_dotenv()
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    args = _parser().parse_args(argv)

    if args.command == "performance":
        report = RunReport(droid=DROID, version=_version(), command="performance",
                           dry_run=None)
        try:
            try:
                settings = load_settings(os.environ, need_key=False)
            except ConfigError as exc:
                code = report.finish(Exit.CONFIG, "configuration error", errors=[str(exc)])
            else:
                code = _performance(settings, report)
        except Exception as exc:
            report.finish(Exit.FAILED, f"crashed: {type(exc).__name__}",
                          errors=[type(exc).__name__])
            report.write(args.report)
            raise
        report.write(args.report)
        return int(code)

    if args.command != "ingest":
        try:
            settings = load_settings(os.environ, need_key=False)
        except ConfigError as exc:
            print(exc, file=sys.stderr)
            return int(Exit.CONFIG)
        ledger = Ledger(settings.ledger_db)
        if args.command == "export":
            for path in ledger.export_csv(args.folder):
                print(path)
        else:
            for source, count in ledger.attribute().items():
                print(f"{source:<10}{count:>6}")
        return int(Exit.OK)

    report = RunReport(droid=DROID, version=_version(), command="ingest", dry_run=None)
    try:
        try:
            settings = load_settings(os.environ, need_key=not args.no_t212)
        except ConfigError as exc:
            code = report.finish(Exit.CONFIG, "configuration error", errors=[str(exc)])
        else:
            code = _ingest(args, settings, report)
    except Exception as exc:
        report.finish(Exit.FAILED, f"crashed: {type(exc).__name__}", errors=[type(exc).__name__])
        report.write(args.report)
        raise
    report.write(args.report)
    return int(code)


if __name__ == "__main__":
    sys.exit(main())
