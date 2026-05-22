"""Docker-environment diagnostics — is the host ready to run a DraCor stack?

A read-only health check: :func:`diagnose` runs `docker` subcommands and
reports what works and what does not, with a remediation hint per failed
check. It never raises — every probe is caught and turned into a check
result — so it is safe to run before anything else, to explain a cryptic
stack failure ("the Docker daemon isn't running") *before* it happens.

Free functions over the `docker` CLI, the same shape as the other lifecycle
modules. Used by the CLI `doctor` command and the MCP `diagnose` tool.
"""

from __future__ import annotations

import os
import subprocess

#: Per-probe subprocess timeout (seconds). `docker info` can hang briefly
#: while the daemon settles; anything longer is treated as a failure.
_TIMEOUT = 15

#: A check whose failure means a DraCor stack cannot run at all.
CRITICAL = "critical"
#: A check whose failure only degrades functionality (e.g. no bake).
ADVISORY = "advisory"


def _run(cmd: list[str]) -> tuple[bool, str]:
    """Run `cmd`, return (returncode == 0, combined output). Never raises."""
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {_TIMEOUT}s"
    except (FileNotFoundError, OSError) as err:
        return False, str(err)
    out = (proc.stdout + proc.stderr).decode("utf-8", "replace").strip()
    return proc.returncode == 0, out


def _check(name: str, ok: bool, detail: str, *,
           severity: str = CRITICAL, hint: str = "") -> dict:
    """Build one check-result dict (hint is only carried when the check failed)."""
    return {
        "name": name,
        "ok": ok,
        "severity": severity,
        "detail": detail,
        "hint": "" if ok else hint,
    }


def _report(checks: list[dict]) -> dict:
    """Fold a list of checks into the report envelope.

    ``ok`` is True only when every CRITICAL check passes — advisory failures
    (Windows host, missing buildx) leave ``ok`` True but are still listed.
    """
    failed_critical = [c["name"] for c in checks
                       if not c["ok"] and c["severity"] == CRITICAL]
    failed_advisory = [c["name"] for c in checks
                       if not c["ok"] and c["severity"] == ADVISORY]
    ok = not failed_critical

    if ok and not failed_advisory:
        summary = "all checks passed — the host is ready to run a DraCor stack"
    elif ok:
        summary = (f"ready, with advisories: {', '.join(failed_advisory)}")
    else:
        summary = (f"not ready — failed: {', '.join(failed_critical)}"
                   + (f" (also: {', '.join(failed_advisory)})"
                      if failed_advisory else ""))

    return {"ok": ok, "summary": summary, "checks": checks}


def diagnose() -> dict:
    """Run the Docker-environment health checks.

    Returns:
        ``{ok, summary, checks}``. ``checks`` is a list of
        ``{name, ok, severity, detail, hint}`` dicts. ``ok`` is True only when
        every CRITICAL check passes; advisory failures (a Windows host, a
        missing buildx plugin) are reported but do not flip ``ok``.
    """
    checks: list[dict] = []

    # -- operating system (advisory: Windows is untested, not unusable) -----
    os_name = os.name
    checks.append(_check(
        "operating-system", os_name != "nt", f"os.name={os_name!r}",
        severity=ADVISORY,
        hint="dracor-snap is untested on Windows — expect Docker-management "
             "quirks; please report bugs.",
    ))

    # -- docker CLI ---------------------------------------------------------
    cli_ok, cli_out = _run(["docker", "--version"])
    cli_ok = cli_ok and "Docker version" in cli_out
    checks.append(_check(
        "docker-cli", cli_ok, cli_out or "`docker` not found on PATH",
        hint="Install Docker Desktop: "
             "https://www.docker.com/products/docker-desktop/",
    ))

    # Everything below needs the CLI — short-circuit if it is missing.
    if not cli_ok:
        for name in ("docker-daemon", "docker-compose", "docker-buildx"):
            sev = ADVISORY if name == "docker-buildx" else CRITICAL
            checks.append(_check(name, False, "not checked — docker CLI unavailable",
                                 severity=sev, hint="fix docker-cli first"))
        return _report(checks)

    # -- docker daemon ------------------------------------------------------
    daemon_ok, daemon_out = _run(["docker", "info", "--format", "{{.ServerVersion}}"])
    checks.append(_check(
        "docker-daemon", daemon_ok,
        f"daemon running, server version {daemon_out}" if daemon_ok
        else (daemon_out or "the Docker daemon is unreachable"),
        hint="The Docker daemon is not running — start Docker Desktop "
             "(or `systemctl start docker`).",
    ))

    # -- docker compose v2 --------------------------------------------------
    compose_ok, compose_out = _run(["docker", "compose", "version"])
    checks.append(_check(
        "docker-compose", compose_ok,
        compose_out or "the `docker compose` subcommand is missing",
        hint="Install the Docker Compose v2 plugin (bundled with Docker "
             "Desktop).",
    ))

    # -- docker buildx (advisory: only `bake` needs it) ---------------------
    buildx_ok, buildx_out = _run(["docker", "buildx", "version"])
    checks.append(_check(
        "docker-buildx", buildx_ok,
        buildx_out or "the `docker buildx` subcommand is missing",
        severity=ADVISORY,
        hint="buildx is required for `bake` (multi-arch image builds); the "
             "rest of dracor-snap works without it.",
    ))

    return _report(checks)
