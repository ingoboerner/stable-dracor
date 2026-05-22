"""Tests for dracor_snap._preflight environment checks."""

import subprocess

import pytest

from dracor_snap import _preflight


def test_check_docker_installed_true(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Proc:
        stdout = b"Docker version 24.0.0, build abc\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Proc())
    assert _preflight.check_docker_installed() is True


def test_check_docker_installed_false_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_fnf(*_a, **_kw):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(subprocess, "run", raise_fnf)
    assert _preflight.check_docker_installed() is False


def test_check_docker_installed_false_on_garbage_output(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Proc:
        stdout = b"command not found\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Proc())
    assert _preflight.check_docker_installed() is False


def test_check_operation_system_returns_os_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_preflight.os, "name", "posix")
    assert _preflight.check_operation_system() == "posix"
