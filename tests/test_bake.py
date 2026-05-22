"""Tests for the bake pipeline (dracor_snap.bake).

Sub-phase 5a: sanitize(). The eXist client and the docker calls are faked,
so these exercise the translation of bake/sanitize.sh without a real stack.
"""

import types

import pytest

from dracor_snap import bake
from dracor_snap.bake import BakeError, sanitize


class FakeExist:
    """Stand-in for ExistClient — records puts/queries, canned ping + probe."""

    def __init__(self, ping_ok: bool = True, password_empty: bool = True) -> None:
        self.base_url = "http://localhost:8080/exist"
        self.ping_ok = ping_ok
        self.password_empty = password_empty
        self.puts: list = []
        self.queries: list = []

    def ping(self, path: str = "/restxq/v1/info") -> bool:
        return self.ping_ok

    def put(self, db_path, body, content_type="application/xml") -> int:
        self.puts.append((db_path, body))
        return 201

    def get(self, db_path, *, auth=None):
        # The empty-password probe passes auth=("admin", ""); a plain read
        # (the report) passes auth=None and always succeeds here.
        ok = self.password_empty if auth is not None else True
        return types.SimpleNamespace(ok=ok)

    def run_query(self, query) -> str:
        self.queries.append(query)
        return ""


@pytest.fixture
def patched_docker(monkeypatch):
    """Patch the docker helpers; record the docker exec arg-lists."""
    monkeypatch.setattr(bake, "_container_running", lambda _c: True)
    calls: list = []

    def fake_exec(_container, args):
        calls.append(args)
        return types.SimpleNamespace(stdout="no")

    monkeypatch.setattr(bake, "_docker_exec", fake_exec)
    return calls


def test_sanitize_happy_path(patched_docker) -> None:
    exist = FakeExist()
    report = sanitize(exist, "stable-dracor-api-1")

    # secrets.xml wiped to the stub
    assert ("data/dracor/secrets.xml", bake.SECRETS_STUB) in exist.puts
    # WAL flushed
    assert "xmldb:sync()" in exist.queries
    # .docker_secret deletion was issued
    assert any("rm" in args for args in patched_docker)
    assert report == {"docker_secret_present": "no", "secrets_xml_wiped": True}


def test_sanitize_raises_when_container_down(monkeypatch) -> None:
    monkeypatch.setattr(bake, "_container_running", lambda _c: False)
    with pytest.raises(BakeError, match="not running"):
        sanitize(FakeExist(), "missing-api")


def test_sanitize_raises_when_api_unreachable(patched_docker) -> None:
    with pytest.raises(BakeError, match="not responding"):
        sanitize(FakeExist(ping_ok=False), "stable-dracor-api-1")


def test_sanitize_raises_on_nonempty_admin_password(patched_docker) -> None:
    with pytest.raises(BakeError, match="password is NOT empty"):
        sanitize(FakeExist(password_empty=False), "stable-dracor-api-1")
