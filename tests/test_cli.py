"""CLI surface tests using Click's CliRunner.

These exercise the CLI without spinning up Docker — the underlying
DraCorSnap commands (`up`, `down`, `status`) are not invoked here;
that's integration-tier work (tests/integration/).
"""

import pytest
from click.testing import CliRunner

from dracor_snap.cli import main


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def test_help_lists_all_commands(runner: CliRunner) -> None:
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    for cmd in ("up", "down", "status", "profiles", "load", "list-corpora", "remove", "inspect", "bake"):
        assert cmd in result.output


def test_version(runner: CliRunner) -> None:
    result = runner.invoke(main, ["--version"])
    assert result.exit_code == 0
    assert "dracor-snap" in result.output


def test_profiles_list(runner: CliRunner) -> None:
    result = runner.invoke(main, ["profiles", "list"])
    assert result.exit_code == 0
    assert "api-1.0" in result.output
    assert "api-1.3" in result.output
    assert "latest" in result.output


def test_profiles_show(runner: CliRunner) -> None:
    result = runner.invoke(main, ["profiles", "show", "api-1.3"])
    assert result.exit_code == 0
    assert "dracor/api:1.3.0" in result.output


def test_profiles_show_unknown_errors(runner: CliRunner) -> None:
    result = runner.invoke(main, ["profiles", "show", "nope"])
    assert result.exit_code != 0
    assert "not found" in result.output.lower()


def test_phase3_stubs_signal_unimplemented(runner: CliRunner) -> None:
    for cmd in [["load", "ger"], ["list-corpora"], ["remove", "ger"], ["inspect", "img"]]:
        result = runner.invoke(main, cmd)
        assert result.exit_code != 0
        assert "phase 3" in result.output.lower()


def test_bake_signals_phase5(runner: CliRunner) -> None:
    result = runner.invoke(main, ["bake", "mytag"])
    assert result.exit_code != 0
    assert "phase 5" in result.output.lower()
