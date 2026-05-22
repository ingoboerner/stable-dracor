"""Characterize DraCorSnap.__init__ default config.

The constructor probes Docker and the API; both are mocked. We're locking
in current behaviour for Phase 2 — not endorsing the design of doing
side-effectful probes from __init__ (that's Phase 2's first target).
"""

from __future__ import annotations

import pytest


@pytest.fixture
def DraCorSnap(mock_subprocess, offline_api):  # noqa: N802 — pytest fixtures are conventionally lowercase
    """Import DraCorSnap with subprocess + network mocked out."""
    from dracor_snap import DraCorSnap as _Cls

    return _Cls


def test_init_defaults(DraCorSnap) -> None:
    """Constructing with no args picks expected defaults."""
    client = DraCorSnap()
    # Private attrs (single-underscore as of Phase 2).
    assert client._api_base_url == "http://localhost:8088/api/v1/"
    assert client._username == "admin"
    assert client._password == ""
    assert client._api_major_version == "v1"
    assert client._name is None
    assert client._description is None


def test_init_v0_uses_legacy_base(DraCorSnap) -> None:
    client = DraCorSnap(api_major_version="v0")
    assert client._api_base_url == "http://localhost:8088/api/"


def test_init_name_and_description(DraCorSnap) -> None:
    client = DraCorSnap(name="local-x", description="test stack")
    assert client._name == "local-x"
    assert client._description == "test stack"


def test_init_port_offset_shifts_the_api_url(DraCorSnap) -> None:
    """A port offset shifts the derived frontend port (8088 + N)."""
    client = DraCorSnap(port_offset=100)
    assert client._api_base_url == "http://localhost:8188/api/v1/"
    assert client._port_offset == 100


def test_init_explicit_api_url_overrides_port_offset(DraCorSnap) -> None:
    client = DraCorSnap(port_offset=100, api_base_url="http://example.org/api/v1/")
    assert client._api_base_url == "http://example.org/api/v1/"


def test_init_explicit_credentials(DraCorSnap) -> None:
    client = DraCorSnap(username="alice", password="hunter2")
    assert client._username == "alice"
    assert client._password == "hunter2"


def test_init_generates_uuid(DraCorSnap) -> None:
    import uuid

    client = DraCorSnap()
    # Should be a uuid.UUID instance, not a string (current behaviour).
    assert isinstance(client._id, uuid.UUID)


def test_init_runs_docker_version_check(DraCorSnap, mock_subprocess) -> None:
    """The constructor calls `docker --version` as part of __check_docker_installed."""
    DraCorSnap()
    docker_version_calls = [c for c in mock_subprocess if c.args[:2] == ["docker", "--version"]]
    assert len(docker_version_calls) >= 1


def test_stabledracor_alias_is_dracorsnap() -> None:
    """Phase 1 backwards-compat alias: `from dracor_snap import StableDraCor`."""
    from dracor_snap import DraCorSnap, StableDraCor

    assert StableDraCor is DraCorSnap
