"""Run reports give the deployed release, or else the version of the installed package."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from t2r2 import cli

SERIES = Path(__file__).parents[1] / "VERSION"


def _reported_version(command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The version in the report of a run that stops at a configuration error."""
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setenv("T2R2_LEDGER_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("T2R2_BENCHMARK", "VWRL.ZZ")
    path = tmp_path / "report.json"
    assert cli.main([command, "--report", str(path)]) == 2
    return json.loads(path.read_text())["version"]


@pytest.mark.parametrize("command", ["ingest", "performance"])
def test_reports_give_the_deployed_release(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("T2_VERSION", "9.8.7")
    assert _reported_version(command, tmp_path, monkeypatch) == "9.8.7"
    monkeypatch.delenv("T2_VERSION")
    assert _reported_version(command, tmp_path, monkeypatch) == SERIES.read_text().strip()


@pytest.mark.parametrize("command", ["ingest", "performance"])
def test_a_missing_package_is_reported_as_unknown(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("T2_VERSION", raising=False)
    monkeypatch.setattr(cli, "PACKAGE", "t2r2-not-installed")
    assert _reported_version(command, tmp_path, monkeypatch) == "unknown"
