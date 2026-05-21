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
    # Private name-mangled attrs — necessary to reach in until Phase 2.
    assert client._DraCorSnap__api_base_url == "http://localhost:8088/api/v1/"
    assert client._DraCorSnap__username == "admin"
    assert client._DraCorSnap__password == ""
    assert client._DraCorSnap__api_major_version == "v1"
    assert client._DraCorSnap__name is None
    assert client._DraCorSnap__description is None


def test_init_v0_uses_legacy_base(DraCorSnap) -> None:
    client = DraCorSnap(api_major_version="v0")
    assert client._DraCorSnap__api_base_url == "http://localhost:8088/api/"


def test_init_name_and_description(DraCorSnap) -> None:
    client = DraCorSnap(name="local-x", description="test stack")
    assert client._DraCorSnap__name == "local-x"
    assert client._DraCorSnap__description == "test stack"


def test_init_explicit_credentials(DraCorSnap) -> None:
    client = DraCorSnap(username="alice", password="hunter2")
    assert client._DraCorSnap__username == "alice"
    assert client._DraCorSnap__password == "hunter2"


def test_init_generates_uuid(DraCorSnap) -> None:
    import uuid

    client = DraCorSnap()
    # Should be a uuid.UUID instance, not a string (current behaviour).
    assert isinstance(client._DraCorSnap__id, uuid.UUID)


def test_init_runs_docker_version_check(DraCorSnap, mock_subprocess) -> None:
    """The constructor calls `docker --version` as part of __check_docker_installed."""
    DraCorSnap()
    docker_version_calls = [c for c in mock_subprocess if c.args[:2] == ["docker", "--version"]]
    assert len(docker_version_calls) >= 1


def test_stabledracor_alias_is_dracorsnap() -> None:
    """Phase 1 backwards-compat alias: `from dracor_snap import StableDraCor`."""
    from dracor_snap import DraCorSnap, StableDraCor

    assert StableDraCor is DraCorSnap
