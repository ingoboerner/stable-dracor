"""Tests for the Docker-environment diagnostics (dracor_snap.doctor).

Every probe goes through the module-level `_run`, so the tests stub that out
— no real `docker` is invoked.
"""

import dracor_snap.doctor as doctor


def _all_green(cmd):
    """A `_run` stub where every docker probe succeeds."""
    out = {
        ("docker", "--version"): "Docker version 27.0.0",
        ("docker", "info", "--format", "{{.ServerVersion}}"): "27.0.0",
        ("docker", "compose", "version"): "Docker Compose version v2.29.0",
        ("docker", "buildx", "version"): "github.com/docker/buildx v0.16.0",
    }
    return True, out[tuple(cmd)]


def test_diagnose_all_pass(monkeypatch):
    monkeypatch.setattr(doctor, "_run", _all_green)
    monkeypatch.setattr(doctor.os, "name", "posix")
    report = doctor.diagnose()
    assert report["ok"] is True
    assert {c["name"] for c in report["checks"]} == {
        "operating-system", "docker-cli", "docker-daemon",
        "docker-compose", "docker-buildx",
    }
    assert all(c["ok"] for c in report["checks"])
    assert "ready" in report["summary"]


def test_diagnose_no_docker_cli_short_circuits(monkeypatch):
    """With no docker CLI, the daemon/compose/buildx checks are not probed."""
    monkeypatch.setattr(doctor, "_run", lambda cmd: (False, "docker: not found"))
    monkeypatch.setattr(doctor.os, "name", "posix")
    report = doctor.diagnose()
    assert report["ok"] is False
    cli = next(c for c in report["checks"] if c["name"] == "docker-cli")
    assert cli["ok"] is False and cli["hint"]
    daemon = next(c for c in report["checks"] if c["name"] == "docker-daemon")
    assert daemon["ok"] is False
    assert "docker CLI" in daemon["detail"]


def test_diagnose_daemon_down_is_critical(monkeypatch):
    def stub(cmd):
        if cmd[:2] == ["docker", "--version"]:
            return True, "Docker version 27.0.0"
        if cmd[:2] == ["docker", "info"]:
            return False, "Cannot connect to the Docker daemon"
        return True, "ok"

    monkeypatch.setattr(doctor, "_run", stub)
    monkeypatch.setattr(doctor.os, "name", "posix")
    report = doctor.diagnose()
    assert report["ok"] is False
    daemon = next(c for c in report["checks"] if c["name"] == "docker-daemon")
    assert daemon["ok"] is False and daemon["severity"] == doctor.CRITICAL


def test_diagnose_missing_buildx_is_advisory_only(monkeypatch):
    def stub(cmd):
        if cmd[:2] == ["docker", "--version"]:
            return True, "Docker version 27.0.0"
        if cmd[:2] == ["docker", "buildx"]:
            return False, "unknown command: buildx"
        return True, "27.0.0"

    monkeypatch.setattr(doctor, "_run", stub)
    monkeypatch.setattr(doctor.os, "name", "posix")
    report = doctor.diagnose()
    # an advisory failure must not flip overall ok
    assert report["ok"] is True
    buildx = next(c for c in report["checks"] if c["name"] == "docker-buildx")
    assert buildx["ok"] is False and buildx["severity"] == doctor.ADVISORY
    assert "bake" in buildx["hint"]


def test_diagnose_windows_is_advisory(monkeypatch):
    monkeypatch.setattr(doctor, "_run", _all_green)
    monkeypatch.setattr(doctor.os, "name", "nt")
    report = doctor.diagnose()
    os_check = next(c for c in report["checks"] if c["name"] == "operating-system")
    assert os_check["ok"] is False and os_check["severity"] == doctor.ADVISORY
    assert report["ok"] is True  # advisory only — host is still usable
