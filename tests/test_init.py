"""DraCorSnap.__init__ — pure construction.

Constructing a DraCorSnap is side-effect free: it touches neither Docker
nor the network. Docker probing and API access happen lazily, on the first
operation that needs them — so a client can be built offline and is cheap
to instantiate.
"""

from __future__ import annotations

import pytest


@pytest.fixture
def DraCorSnap():  # noqa: N802 — pytest fixtures are conventionally lowercase
    """Import the DraCorSnap class. Construction needs no mocks — it is pure."""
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


def test_init_does_no_docker_probe(DraCorSnap, mock_subprocess) -> None:
    """Construction touches no subprocess — no Docker probe until it's needed."""
    DraCorSnap()
    assert mock_subprocess == []


def test_services_detection_is_lazy(DraCorSnap, mock_subprocess) -> None:
    """`docker ps` runs on first access to .services, not at construction."""
    client = DraCorSnap()
    assert mock_subprocess == []  # nothing yet
    _ = client.services  # first access triggers detection
    assert any(c.args[:2] == ["docker", "ps"] for c in mock_subprocess)


def test_stabledracor_alias_is_dracorsnap() -> None:
    """Phase 1 backwards-compat alias: `from dracor_snap import StableDraCor`."""
    from dracor_snap import DraCorSnap, StableDraCor

    assert StableDraCor is DraCorSnap
