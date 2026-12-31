# T2-R2 — Trade Ledger

<p align="center"><img src="docs/images/t2-r2.jpg" width="320" alt="t2-r2: a robot cube; it has a tape recorder on its side, and its screen shows a log"></p>

Records every order and fill in the Trading212 account in one local SQLite file, and who placed
each one: `t2-d2`, `t2-k2`, the operator, or an automatic investment such as a pie. Then it
measures every fill against a shadow benchmark, so the droids, the operator's own trades and a
broad index fund can be compared.

Read-only: its Trading212 client can only send GET requests.

## Part of the T2 system

This repo is one of the T2 droids, coordinated from the `t2-hq` repo, which holds the system
architecture (`ARCHITECTURE.md`) and plan (`PLAN.md`, Part 8). All the T2 repos live under the
same GitHub owner as this one.

| Repo | Role |
|---|---|
| `t2-d2` | buys dips; places buy orders on its own timers |
| `t2-k2` | harvests gains from overbought holdings; places sell orders |
| `t2-bb8` | harvests the Trading212 instrument list; metadata only |
| `t2-3po` | advisory council; reviews theses, strategy and configuration; read-only |
| **t2-r2** (this repo) | trade ledger; records orders, fills and who placed them, and measures them; read-only |
| `t2-hq` | hub: plan, architecture, and the orchestrator and Telegram interface |
| `t2-core` | shared library: the price store |

The trading droids don't depend on T2-R2: they keep writing their run reports, and trading
continues if the ledger is down. It runs on its own timer.

---

## How it works

```
t2-d2 / t2-k2 run reports ──┐
  (order ids they placed)   ├──► t2r2 ingest ──► var/ledger.db ──► t2r2 export (CSV)
Trading212 order history ───┘                     source of truth
  (GET, read-only key)                                 │
                                                       ▼
Yahoo prices (t2-core price store) ───────────► t2r2 performance
                                                lot_performance, source_performance,
                                                realised_profit
```

1. **Run reports.** Reads every report in `<apps>/t2-d2/var/runs` and `<apps>/t2-k2/var/runs`
   and records the Trading212 order id of each order a droid says it placed (with the session,
   strategy and reason). Dry runs are ignored.
2. **Order history.** Reads `GET /api/v0/equity/history/orders`, newest first, 50 orders a page,
   11 seconds apart (the endpoint allows 6 requests a minute). It stops at the first page whose
   orders are all already stored as filled, cancelled or rejected, with their fills, so a normal run reads one or
   two pages. `--full` reads everything; the first run does that anyway. If a read fails part way,
   the ledger remembers (in its `meta` table), and the next run reads past the pages it already
   has until it reaches orders stored before the interruption, or the end of the history. A ledger from
   before the `fills` table kept one fill per order, so its next run reads everything once more.
3. **Attribution.** Every order gets a `source`, recomputed on each run so a late run report
   corrects an earlier guess:

   | Trading212 says it came from | Matching run report | `source` | `source_inferred` |
   |---|---|---|---|
   | `API` | yes | the droid that named it | 0 |
   | `API` | no, and it's a buy | `t2-d2` | 1 |
   | `API` | no, and it's a sell | `t2-k2` | 1 |
   | `AUTOINVEST`, `INSTRUMENT_AUTOINVEST`, `SYSTEM` | — | `automatic` | 0 |
   | a fill that isn't a trade (stock split, `FOP` transfer in) | — | `non-trade` | 0 |
   | anything else (app, website) | — | `manual` | 0 |

   Inferred sources cover orders placed before `t2-d2` recorded order ids in its run reports.

Every write is an upsert by Trading212 order id, fill id or run id, so re-running, or replaying all
history with `--full`, never duplicates anything. The raw history item is kept with each order,
so fields can be re-parsed later without fetching again.

4. **Performance.** `t2r2 performance` measures every filled order as its own lot (see below).

### Tables

| Table | Holds |
|---|---|
| `orders` | every order: ticker, side, type, status, origin, quantities, limit and fill price, fill value and taxes in the account currency, Trading212's profit on a sell (`realised_profit`), times, `source`, `source_inferred`, `run_id` |
| `fills` | every fill: an order filled in several goes has several, and its fill columns in `orders` are their totals (average price, time of the first) |
| `runs` | one row per trading-droid run report |
| `run_orders` | the orders each run report names, with strategy and reason |
| `lot_performance` | one row per filled order: source, mode, cost, value now, and the return, benchmark return and excess return to date and at 5, 20, 60 and 250 trading days |
| `realised_profit` | one row per source that sold (and per droid mode): number of sales, amount sold, what the shares cost, profit made, fees |
| `source_performance` | one row per source and side (and per droid mode): amount, value now, return vs benchmark, hit rate, money-weighted return (XIRR), average excess return per horizon |

---

## Performance

`t2r2 performance` compares three things: the droids' trades (`t2-d2`, `t2-k2`), your own
(`manual`, plus `automatic` for pies), and a **shadow benchmark**: the same money put into a broad
index fund (`T2R2_BENCHMARK`, `VWRP.L` by default) on the same day.

- **Buys** are measured from the close on the fill day, in GBP: dividend-adjusted, with the
  currency move for non-GBP stocks, and the order's fees and stamp duty counted as a cost. The
  excess return is the lot's return minus the benchmark's over the same days.
- **Sells** are measured the other way: what the shares sold did afterwards. A negative figure
  means selling avoided a loss.
- **Only trades are measured.** Stock splits, shares transferred in (`FOP`) and other fills that
  aren't trades get the source `non-trade` and are left out. Partly filled orders count for what
  filled. Recurring investments (`INSTRUMENT_AUTOINVEST`) count as `automatic`, like pies.
- **Per source**, the buy summary adds up the lots "as if held": value now against the
  benchmark's value now, the share of lots that beat it (hit rate), and the money-weighted
  return (XIRR) of the same cash flows in each, once the oldest lot is a year old.

It downloads prices through `t2-core`'s price store (`T2_PRICE_DB`) and never calls Trading212.
A ticker Yahoo can't price is listed in the run report and left out; a benchmark it can't price
fails the comparison. The tables are rebuilt in full on every run.

```bash
uv run t2r2 performance
sqlite3 var/ledger.db "SELECT source, side, lots, ROUND(return_to_date, 4),
                       ROUND(bench_return_to_date, 4), ROUND(hit_rate, 2)
                       FROM source_performance WHERE grouping = 'source'"
```

### Profit made by selling

The figures above treat every purchase as still held. `t2r2 performance` also shows what selling actually
made, separately, for each source that placed a sale: the number of sales, the amount sold, what those shares
cost, and the profit in pounds and as a share of that cost.

- **The figure is Trading212's own,** `fill.walletImpact.realisedProfitLoss`, stored with each sell. A ledger
  made before this was added fills it in from the raw items it already holds.
- **What it covers.** Trading212 doesn't document it, so it was checked against sales rebuilt from their
  purchases. It is in the account currency, measured against the average price paid, and includes currency
  moves. It **leaves out fees and taxes** on both the purchase and the sale. The sales' own fees are shown
  beside it.
- **It credits who sold, not who bought.** `t2-k2` only sells, so its profit comes from shares that someone
  else chose.
- A sell without the figure is counted as unknown, never as zero. Splits and transfers are left out.
- An order filled in several goes counts for all of its fills. If the ledger lacks some of them, the report
  says how many sales are counted in part.

```bash
sqlite3 var/ledger.db "SELECT source, sales, sold_gbp, profit_gbp, ROUND(profit_on_cost, 4), fees_gbp
                       FROM realised_profit WHERE grouping = 'source'"
```

**In Claude Code,** the `t2-performance` skill (`.claude/skills/t2-performance`) shows this as one table with
commentary: who bought, since when, how long the money has been in on average, and the return against the
index. It adds up your own purchases as "you", and compares them with each droid over the droid's own
period. To use it outside this repository, link it from your own skills folder:

```bash
ln -s "$PWD/.claude/skills/t2-performance" ~/.claude/skills/t2-performance
```

**Simplifications:** the entry is the fill day's close, not the fill price; a sold lot still
counts "as if held" in the buy summary, which compares decisions (the profit made is shown separately);
a stock's currency is inferred from its exchange suffix (`.L` GBP, none USD, `.AS` EUR and so on);
an order whose fill value isn't in GBP is left out.

```bash
sqlite3 var/ledger.db "SELECT source, COUNT(*), ROUND(SUM(fill_value), 2) FROM orders
                       WHERE status = 'FILLED' GROUP BY source"
```

> **Field names.** Trading212 has returned two shapes of order history over time; both are
> parsed. If a column you expect is empty, the raw item in `orders.raw` shows what Trading212
> sent.

---

## Quick Start

### Prerequisites
- Python 3.12+
- [uv](https://github.com/astral-sh/uv)
- A Trading212 API key and secret with **read-only** permissions (order history). Never give it
  "Orders execute".

### Local Setup

```bash
uv sync
cp .env.example .env          # then fill in the key

uv run t2r2 ingest --no-t212  # run reports only, no Trading212 call
uv run t2r2 ingest            # run reports + order history (the first run reads all of it)
uv run t2r2 sources           # orders per source
uv run t2r2 performance       # every fill vs the shadow benchmark (downloads prices)
uv run t2r2 export exports/   # every table as CSV, performance included (no raw payloads)
```

### Run reports, exit codes and locks

T2-R2 follows the T2 droid contract (t2-hq `CONTRACT.md`) for `ingest`:

- **Run report** in `var/runs/` (or `$T2_RUNS_DIR`), with counts per source in `result`.
  Its `version` is the deployed release (`T2_VERSION`, set by `t2-deploy`), or else the installed package's.
- **Exit codes:** `0` ok, `1` failed (Trading212 history failed; run reports are still stored),
  `2` configuration error, `3` skipped (a lock is held).
- **Locks:** its own run lock, and the shared Trading212 account lock around history calls.

### Schedule

`deploy/systemd/` has a daily timer at 23:15 Europe/London, after the US close, with
`Persistent=true`. It runs `ingest`, then `performance`. Deploy it with t2-hq's `bin/t2-deploy deploy t2-r2`.

### Environment variables

| Variable | Description |
|---|---|
| `T212_API_KEY`, `T212_API_SECRET` | Trading212 key with read-only permissions |
| `T212_BASE_URL` | `https://live.trading212.com` (default) or `https://demo.trading212.com` |
| `T2R2_LEDGER_DB` | Optional. The ledger file (default `var/ledger.db`) |
| `T2R2_APPS_DIR` | Optional. Folder holding the droids' app directories (default `..`) |
| `T2R2_HISTORY_PAGE_SECONDS` | Optional. Pause between history pages (default 11) |
| `T2R2_BENCHMARK` | Optional. Yahoo symbol of the shadow benchmark (default `VWRP.L`) |
| `T2_PRICE_DB` | Optional. `t2-core`'s price cache (default `var/prices.db`); share it between droids |
| `T2_RUNS_DIR`, `T2_LOCK_DIR`, `T2_T212_LOCK_TIMEOUT` | Droid contract settings |
| `LOG_LEVEL` | Default `INFO` |

## Development

```bash
.venv/bin/pre-commit install --install-hooks
.venv/bin/pre-commit run --all-files   # detect-secrets, ruff, bandit, semgrep, pip-audit, mypy --strict, pytest
```

## Planned

- Google Sheets sink (optional, one-way, append-only) with a `sync_state` table.
- Whose purchases made the profit on a sale, matching sells to buys first in, first out.

## License

MIT
