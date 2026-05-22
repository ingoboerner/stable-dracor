"""Tests for DraCorSnap.stop() — backs the `dracor-snap down` command.

Regression cover for the bug where `down` no-opped: `stop()` used to act
only when `_docker_compose_file` was set, which a freshly-constructed
instance (as the CLI builds) never has. It must instead stop the services
detected in `__init__`.
"""

import pytest


@pytest.fixture
def snap(mock_subprocess, offline_api):
    from dracor_snap import DraCorSnap

    return DraCorSnap()


def test_stop_returns_false_when_no_services_detected(snap) -> None:
    # Fresh instance: `docker ps` is mocked empty -> no services detected.
    assert snap.stop() is False


def test_stop_stops_every_detected_service(snap, mock_subprocess) -> None:
    snap._services["api"] = {"container": "api123"}
    snap._services["fuseki"] = {"container": "fus456"}

    assert snap.stop() is True

    stop_calls = [c.args for c in mock_subprocess if c.args[:2] == ["docker", "stop"]]
    assert ["docker", "stop", "api123"] in stop_calls
    assert ["docker", "stop", "fus456"] in stop_calls


def test_stop_tolerates_undetected_services(snap) -> None:
    # Only one service detected; the others are None — must not crash.
    snap._services["api"] = {"container": "api123"}
    assert snap.stop() is True


def test_stop_single_service_not_running(snap) -> None:
    assert snap.stop(service="api") is False
