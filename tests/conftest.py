"""Shared pytest fixtures.

The tests in this suite are *characterization* tests for the legacy
DraCorSnap client. They lock down current behaviour as a safety net for
Phase 2's refactor, not as endorsement of the current design.

Two heavy fixtures: `mock_subprocess` (so DraCorSnap.__init__ doesn't
actually call `docker --version`) and `responses` from the `responses`
library (so module-level `api_get` doesn't hit the network).
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import pytest


@dataclass
class _SubprocessCall:
    """Record of one captured subprocess.run invocation."""

    args: list[str]
    kwargs: dict[str, Any] = field(default_factory=dict)


class _FakeCompletedProcess:
    """Stand-in for subprocess.CompletedProcess with a configurable stdout."""

    def __init__(self, stdout: str = "Docker version 24.0.0\n", returncode: int = 0) -> None:
        self.stdout = stdout.encode() if isinstance(stdout, str) else stdout
        self.returncode = returncode
        self.stderr = b""


@pytest.fixture
def mock_subprocess(monkeypatch: pytest.MonkeyPatch) -> list[_SubprocessCall]:
    """Replace subprocess.run with a recorder; return the call log.

    By default each call returns a CompletedProcess with a fake `docker --version`
    string and returncode 0. Tests that need a specific stdout can override
    via ``monkeypatch.setattr(subprocess, "run", lambda ...)``.
    """
    calls: list[_SubprocessCall] = []

    def fake_run(args: Iterable[str], **kwargs: Any) -> _FakeCompletedProcess:
        arg_list = list(args)
        calls.append(_SubprocessCall(arg_list, kwargs))
        # Dispatch by command. `docker --version` returns a version string so
        # __check_docker_installed logs INFO. Anything else (notably `docker ps`)
        # gets an empty stdout — same shape as "no containers running".
        if arg_list[:2] == ["docker", "--version"]:
            return _FakeCompletedProcess(stdout="Docker version 24.0.0\n")
        return _FakeCompletedProcess(stdout="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


@pytest.fixture
def offline_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the DraCor API connection probe to report 'not available' without network.

    The legacy DraCorSnap.__init__ calls __test_api_connection which catches
    ConnectionError. Easiest mock: make `requests.get` raise.
    """
    import requests

    def raise_conn(*_a: Any, **_kw: Any) -> None:
        raise requests.exceptions.ConnectionError("offline_api fixture")

    monkeypatch.setattr(requests, "get", raise_conn)
