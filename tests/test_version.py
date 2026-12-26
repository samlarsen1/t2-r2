"""Run reports give the version of the installed package."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

from t2r2 import cli

PYPROJECT = Path(__file__).parents[1] / "pyproject.toml"


def _reported_version(command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The version in the report of a run that stops at a configuration error."""
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setenv("T2R2_LEDGER_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("T2R2_BENCHMARK", "VWRL.ZZ")
    path = tmp_path / "report.json"
    assert cli.main([command, "--report", str(path)]) == 2
    return json.loads(path.read_text())["version"]


@pytest.mark.parametrize("command", ["ingest", "performance"])
def test_reports_give_the_version_in_pyproject(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = tomllib.loads(PYPROJECT.read_text())["project"]["version"]
    assert _reported_version(command, tmp_path, monkeypatch) == expected


@pytest.mark.parametrize("command", ["ingest", "performance"])
def test_a_missing_package_is_reported_as_unknown(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "PACKAGE", "t2r2-not-installed")
    assert _reported_version(command, tmp_path, monkeypatch) == "unknown"
