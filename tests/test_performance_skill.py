"""The t2-performance skill's script, against a ledger made by this version of T2-R2."""

from __future__ import annotations

import importlib.util
import sys
from datetime import date, timedelta
from pathlib import Path
from types import ModuleType

import pytest

from t2r2.ledger import Ledger

SCRIPT = Path(__file__).parent.parent / ".claude/skills/t2-performance/performance.py"


@pytest.fixture
def skill(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("t2_performance_skill", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _ledger(path: Path, lots: list[tuple[str, str, int, float, float, float]]) -> Path:
    """``lots``: source, symbol, days ago, cost, value now, index value now."""
    today = date.today()
    with Ledger(path).connect() as conn:
        for number, (source, symbol, ago, cost, now, index) in enumerate(lots):
            conn.execute(
                "INSERT INTO lot_performance (order_id, source, source_inferred, side, ticker, "
                "symbol, entry_day, last_day, days, cost_gbp, fees_gbp, value_now_gbp, "
                "bench_value_now_gbp, excess_5d, computed_at) "
                "VALUES (?, ?, 0, 'BUY', ?, ?, ?, ?, ?, ?, 0, ?, ?, 0.01, 'now')",
                (number, source, symbol, symbol, str(today - timedelta(days=ago)), str(today),
                 ago, cost, now, index),
            )
        conn.execute(
            "INSERT INTO source_performance (grouping, source, side, lots, amount_gbp, benchmark, "
            "computed_at) VALUES ('source', 'all', 'BUY', 1, 1, 'VWRP.L', 'now')"
        )
    return path


def _cells(text: str, label: str) -> list[str]:
    [line] = [x for x in text.splitlines() if x.startswith(f"| {label} |")]
    return [cell.strip() for cell in line.strip("|").split("|")]


def test_groups_the_operators_buys_and_compares_the_same_period(
    skill: ModuleType, tmp_path: Path
) -> None:
    ledger = _ledger(tmp_path / "ledger.db", [
        ("manual", "AAA", 730, 100, 144, 121),
        ("automatic", "BBB", 730, 300, 300, 363),
        ("manual", "CCC", 10, 100, 90, 100),
        ("t2-d2", "DDD", 20, 50, 60, 51),
    ])
    text = skill.report(ledger)

    assert "| Index (VWRP) | vs index (VWRP) |" in text and "FTSE All-World" in text
    you = _cells(text, "**You**")
    assert you[3:6] == ["3", "+6.8%", "+16.8%"]  # from the totals, not an average of the two
    assert _cells(text, "– bought by hand")[7] == "+15.6% vs +9.9%"
    droid = _cells(text, "**t2-d2**")
    assert droid[2:8] == ["20 days", "1", "+20.0%", "+2.0%", "+18.0 pts", "too soon"]
    assert _cells(text, "– you, since t2-d2 started")[3:5] == ["1", "-10.0%"]
    assert "t2-d2 has only 1 buy" in text and "£" not in text


def test_the_yearly_rate(skill: ModuleType) -> None:
    end = date(2027, 1, 1)
    flows = [(end - timedelta(days=730), 100.0)]
    assert skill.yearly(flows, end, 121.0) == pytest.approx(0.10, abs=1e-6)
    assert skill.yearly(flows, end, 0.0) is None


def test_finds_the_deployed_ledger(
    skill: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("T2_APPS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(SystemExit, match="T2_APPS"):
        skill.find_ledger(None)
    (tmp_path / ".config/t2").mkdir(parents=True)
    (tmp_path / ".config/t2/deploy.conf").write_text('T2_APPS="$HOME/apps"  # here\n')
    assert skill.find_ledger(None) == tmp_path / "apps/t2-r2/var/ledger.db"
    with pytest.raises(SystemExit, match="No ledger"):
        skill.report(tmp_path / "missing.db")
