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


def test_project_name_sanitises_invalid_names() -> None:
    """Docker Compose rejects spaces / uppercase — names are sanitised.

    A manifest's `system.name` (a human display name) is reused as the
    restored stack's project name; "dracor-snap snapshot" must not break
    `compose up`.
    """
    assert compose.project_name("dracor-snap snapshot") == "dracor-snap-snapshot"
    assert compose.project_name("My Stack!") == "my-stack"
    assert compose.project_name("  ") == "dracor-snap"
    # already-valid names pass through unchanged (deterministic)
    assert compose.project_name("stack_2") == "stack_2"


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


def test_list_containers_filters_by_project(monkeypatch) -> None:
    fake = FakeRun(stdout="")
    monkeypatch.setattr(compose.subprocess, "run", fake)
    compose.list_containers(only_running=True, project="stack2")
    assert "label=com.docker.compose.project=stack2" in fake.calls[0][0]


def test_detect_services_falls_back_when_project_is_empty(monkeypatch) -> None:
    """A project filter that matches nothing retries unfiltered."""
    seen: list = []

    def fake_list(only_running=True, project=None):
        seen.append(project)
        return [] if project else [{"ID": "a1", "Image": "dracor/api:1.3.0"}]

    monkeypatch.setattr(compose, "list_containers", fake_list)
    services = compose.detect_services("v1", project="ghost-project")
    assert services["api"] == {"container": "a1", "image": "dracor/api:1.3.0"}
    assert None in seen  # detection retried without the project filter


# --- port offset (multi-stack) ---------------------------------------------


def test_shift_port() -> None:
    assert compose._shift_port("8088:80", 100) == "8188:80"
    assert compose._shift_port("8080:8080", 100) == "8180:8080"
    assert compose._shift_port("80", 100) == "80"  # bare container port — unchanged


def test_apply_port_offset_shifts_host_ports() -> None:
    original = {"services": {
        "api": {"ports": ["8080:8080"],
                "environment": ["DRACOR_API_BASE=http://localhost:8088/api/v1"]},
        "frontend": {"ports": ["8088:80"]},
        "fuseki": {"ports": ["3030:3030"]},
        "metrics": {"ports": ["8030:8030"]},
    }}
    out = compose.apply_port_offset(original, 100)
    assert out["services"]["api"]["ports"] == ["8180:8080"]      # host shifts
    assert out["services"]["frontend"]["ports"] == ["8188:80"]
    assert out["services"]["fuseki"]["ports"] == ["3130:3030"]
    assert out["services"]["metrics"]["ports"] == ["8130:8030"]
    assert out["services"]["api"]["environment"] == [
        "DRACOR_API_BASE=http://localhost:8188/api/v1"]
    assert original["services"]["api"]["ports"] == ["8080:8080"]  # original untouched


def test_apply_port_offset_zero_is_a_noop() -> None:
    c = {"services": {"api": {"ports": ["8080:8080"]}}}
    assert compose.apply_port_offset(c, 0) is c


def test_apply_port_offset_handles_dict_environment() -> None:
    c = {"services": {"frontend": {
        "ports": ["8088:80"],
        "environment": {"DRACOR_API_BASE": "http://localhost:8088/api"}}}}
    out = compose.apply_port_offset(c, 50)
    assert out["services"]["frontend"]["environment"]["DRACOR_API_BASE"] == (
        "http://localhost:8138/api")


def test_compose_up_with_offset_pipes_a_shifted_compose(monkeypatch, tmp_path) -> None:
    fake = FakeRun()
    monkeypatch.setattr(compose.subprocess, "run", fake)
    cf = tmp_path / "c.yml"
    cf.write_text("services:\n  api:\n    ports:\n      - '8080:8080'\n")
    assert compose.compose_up("s", compose_file=str(cf), port_offset=100) is True
    # offset forces the piped (`-f -`) path, with shifted ports
    assert fake.calls[0][0][:6] == ["docker", "compose", "-p", "s", "-f", "-"]
    import yaml
    piped = yaml.safe_load(fake.calls[0][1]["input"].decode())
    assert piped["services"]["api"]["ports"] == ["8180:8080"]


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
