---
name: t2-performance
description: How the T2 portfolio is doing against a world index fund - a table by who bought (you, t2-d2), with the timeframe of each, and short commentary. Use when the user asks about returns, performance, or whether the droids beat the index or their own picks. Read-only.
---

# T2 performance

Read-only. Never run a droid, never call Trading212, and never read `.env` files. The figures are the
operator's own: show them in the chat only, never in an issue, pull request, commit or file.

## 1. Collect

Run the script beside this file once:

```bash
python3 <this skill's folder>/performance.py
```

It reads the ledger of the deployed `t2-r2`, which measures every purchase at 23:15 each night. It finds the
ledger through `T2_APPS` or `~/.config/t2/deploy.conf`; `--ledger FILE` names another.

## 2. Report

1. **One line first:** ahead of the index or behind, by how much, and over what period.
2. **The table,** as printed. Leave out a column only if the user asks. If it is too wide for their screen,
   keep who, since, average time held, return, index and ahead by. Keep the index's name in the "ahead by" heading.
3. **Commentary,** three to five short bullets in plain words:
   - **Compare like with like.** Rows cover different periods, so never rank a droid's total return against
     the operator's. Use the "you, since … started" row, or the per-year column where both have one.
   - **How sure it is.** Repeat each `CAUTION` line's point. Few buys or a few weeks can be luck.
   - **What drove it.** Name the stocks that helped and hurt most. Say so if one or two explain the result.
   - **How often.** A good return with few buys beating the index means a few big winners.
4. **What it doesn't show,** in one line: every purchase counts as if still held, so it isn't the profit made
   from sales, and it can differ from the return Trading212 shows.

These are results, not advice: don't recommend trades from them. Use absolute dates.
