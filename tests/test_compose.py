"""Tests for the compose/lifecycle module (dracor_snap.compose).

Free functions over `docker compose` / `docker ps`. subprocess and the
network are faked, so these exercise command construction and parsing
without Docker.
"""

import json
import types

import pytest

from dracor_snap import compose


class FakeRun:
    """Records subprocess.run calls; returns a canned CompletedProcess."""

    def __init__(self, stdout: str = "", returncode: int = 0) -> None:
        self.calls: list = []
        self._stdout = stdout
        self._returncode = returncode

    def __call__(self, args, **kwargs):
        self.calls.append((list(args), kwargs))
        return types.SimpleNamespace(
            stdout=self._stdout.encode() if isinstance(self._stdout, str) else self._stdout,
            stderr="",
            returncode=self._returncode,
        )


# --- project_name ----------------------------------------------------------


def test_project_name() -> None:
    assert compose.project_name(None) == "dracor-snap"
    assert compose.project_name("my-stack") == "my-stack"


# --- list_containers -------------------------------------------------------


def test_list_containers_parses_json_lines(monkeypatch) -> None:
    payload = '{"ID": "a1", "Image": "dracor/api:1.3.0"}\n{"ID": "b2", "Image": "x"}\n'
    fake = FakeRun(stdout=payload)
    monkeypatch.setattr(compose.subprocess, "run", fake)

    containers = compose.list_containers(only_running=True)
    assert [c["ID"] for c in containers] == ["a1", "b2"]
    assert fake.calls[0][0] == ["docker", "ps", "--format", "{{json . }}"]


def test_list_containers_all_adds_dash_a(monkeypatch) -> None:
    fake = FakeRun(stdout="")
    monkeypatch.setattr(compose.subprocess, "run", fake)
    compose.list_containers(only_running=False)
    assert "-a" in fake.calls[0][0]


# --- detect_services -------------------------------------------------------


_CONTAINERS = [
    {"ID": "api1", "Image": "dracor/api:1.3.0"},
    {"ID": "fe1", "Image": "dracor/frontend:2.6.1"},
    {"ID": "m1", "Image": "dracor/metrics:1.5.1"},
    {"ID": "fk1", "Image": "dracor/fuseki:1.1.3"},
]


def test_detect_services_maps_all_four() -> None:
    services = compose.detect_services("v1", containers=_CONTAINERS)
    assert services["api"] == {"container": "api1", "image": "dracor/api:1.3.0"}
    assert services["triplestore"] == {"container": "fk1", "image": "dracor/fuseki:1.1.3"}
    assert set(services) == {"api", "frontend", "metrics", "triplestore"}


def test_detect_services_none_for_missing() -> None:
    services = compose.detect_services("v1", containers=[_CONTAINERS[0]])
    assert services["api"] is not None
    assert services["frontend"] is None


def test_detect_services_falls_back_to_stable_dracor_image() -> None:
    services = compose.detect_services(
        "v1", containers=[{"ID": "s1", "Image": "dracor/stable-dracor:v2"}]
    )
    assert services["api"] == {"container": "s1", "image": "dracor/stable-dracor:v2"}


def test_detect_one_ambiguous_returns_none() -> None:
    dupes = [
        {"ID": "x", "Image": "dracor/api:1.3.0"},
        {"ID": "y", "Image": "dracor/api:1.2.2"},
    ]
    assert compose._detect_one("api", "dracor/api", dupes) is None


# --- compose_up ------------------------------------------------------------


def test_compose_up_with_a_compose_file(monkeypatch) -> None:
    fake = FakeRun()
    monkeypatch.setattr(compose.subprocess, "run", fake)
    ok = compose.compose_up("my-stack", compose_file="/tmp/c.yml")
    assert ok is True
    assert fake.calls[0][0] == [
        "docker", "compose", "-p", "my-stack", "-f", "/tmp/c.yml", "up", "-d",
    ]


def test_compose_up_falls_back_to_default(monkeypatch) -> None:
    fake = FakeRun()
    monkeypatch.setattr(compose.subprocess, "run", fake)
    monkeypatch.setattr(compose, "fetch_default_compose", lambda: "services: {}\n")
    ok = compose.compose_up("s")
    assert ok is True
    # piped to `-f -` on stdin
    assert fake.calls[0][0][:6] == ["docker", "compose", "-p", "s", "-f", "-"]
    assert fake.calls[0][1]["input"] == b"services: {}\n"


def test_compose_up_returns_false_when_no_config(monkeypatch) -> None:
    monkeypatch.setattr(compose, "fetch_default_compose", lambda: None)
    assert compose.compose_up("s") is False


# --- stop / down -----------------------------------------------------------


def test_stop_services_counts_stopped(monkeypatch) -> None:
    fake = FakeRun()
    monkeypatch.setattr(compose.subprocess, "run", fake)
    services = {
        "api": {"container": "a1"},
        "frontend": {"container": "f1"},
        "metrics": None,
        "triplestore": {"image": "x"},  # no container -> skipped
    }
    assert compose.stop_services(services) == 2


def test_compose_down_plain(monkeypatch) -> None:
    fake = FakeRun()
    monkeypatch.setattr(compose.subprocess, "run", fake)
    assert compose.compose_down("s") is True
    assert fake.calls[0][0] == ["docker", "compose", "-p", "s", "down"]


def test_compose_down_with_volumes(monkeypatch) -> None:
    fake = FakeRun()
    monkeypatch.setattr(compose.subprocess, "run", fake)
    assert compose.compose_down("s", volumes=True) is True
    assert fake.calls[0][0] == ["docker", "compose", "-p", "s", "down", "-v"]


def test_compose_down_reports_failure(monkeypatch) -> None:
    monkeypatch.setattr(compose.subprocess, "run", FakeRun(returncode=1))
    assert compose.compose_down("s") is False


# --- write_compose_file ----------------------------------------------------


def test_write_compose_file(tmp_path) -> None:
    services = {
        "api": {"image": "dracor/api:1.3.0"},
        "frontend": {"image": "dracor/frontend:2.6.1"},
        "metrics": None,  # skipped
    }
    out = tmp_path / "compose.yml"
    path = compose.write_compose_file(services, name="mine", file_name=str(out))
    assert path == str(out)
    text = out.read_text()
    assert text.startswith("# Stable DraCor System 'mine'")
    import yaml
    parsed = yaml.safe_load(text)
    assert parsed["services"]["api"]["image"] == "dracor/api:1.3.0"
    assert parsed["services"]["api"]["ports"] == ["8080:8080"]
    assert "metrics" not in parsed["services"]  # None service skipped
