"""Docker-Compose stack lifecycle — bringing a DraCor stack up and down.

Free functions over the ``docker compose`` / ``docker ps`` CLIs (no docker-py;
see MODERNIZATION.md NF4). :class:`~dracor_snap.client.DraCorSnap` keeps thin
``run`` / ``stop`` / ``down`` methods that delegate here — the same
module-of-free-functions shape as :mod:`dracor_snap.bake`,
:mod:`dracor_snap.corpus` and :mod:`dracor_snap.restore`.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import subprocess
from pathlib import Path

import requests
import yaml

#: Fallback empty-stack compose, fetched when run() is given nothing.
DEFAULT_COMPOSE_URL = (
    "https://raw.githubusercontent.com/ingoboerner/stable-dracor/"
    "api_v1/configurations/compose.fullstack.v1.empty.yml"
)

#: Upstream service images, by canonical service name.
_SERVICE_IMAGES = {
    "api": "dracor/api",
    "frontend": "dracor/frontend",
    "metrics": "dracor/metrics",
    "triplestore": "dracor/fuseki",
}
#: The pre-rename image names (api v0-era stacks).
_SERVICE_IMAGES_LEGACY = {
    "api": "dracor/dracor-api",
    "frontend": "dracor/dracor-frontend",
    "metrics": "dracor/dracor-metrics",
    "triplestore": "dracor/dracor-fuseki",
}


def project_name(name: str | None) -> str:
    """The docker-compose project name for a stack (the ``-p`` value).

    Docker Compose only accepts project names matching ``[a-z0-9][a-z0-9_-]*``
    — lowercase, no spaces. Any name is sanitised to that shape, so a human
    display name (e.g. a manifest's ``system.name`` like "dracor-snap
    snapshot", which restore reuses) still yields a valid ``-p`` value rather
    than failing ``compose up``. Sanitisation is deterministic, so detection
    and teardown resolve to the same project as the original ``up``.
    """
    if not name:
        return "dracor-snap"
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")
    return slug or "dracor-snap"


# ---------------------------------------------------------------------------
# Container discovery
# ---------------------------------------------------------------------------


def list_containers(only_running: bool = False, project: str | None = None) -> list[dict]:
    """Return Docker containers as a list of dicts (``docker ps [-a]``).

    With ``project`` the result is filtered to one docker-compose project
    (the ``com.docker.compose.project`` label) — so a stack can be inspected
    in isolation when several run side by side.
    """
    cmd = ["docker", "ps", "--format", "{{json . }}"]
    if not only_running:
        cmd.insert(2, "-a")
    if project:
        cmd += ["--filter", f"label=com.docker.compose.project={project}"]
    operation = subprocess.run(cmd, capture_output=True)
    return [
        json.loads(item)
        for item in operation.stdout.decode("utf-8").split("\n")
        if item
    ]


def _detect_one(name: str, expected_image: str, containers: list) -> dict | None:
    """Find the single running container whose image matches ``expected_image``."""
    matches = [c for c in containers if expected_image in c["Image"]]
    if not matches:
        # Best-effort detection — a missing service is normal (the stack may
        # be down, or this service simply absent). The caller reports the
        # overall conclusion; no need to warn per service.
        logging.debug(
            "No running Docker container derived from a %s image.", expected_image
        )
        return None
    if len(matches) > 1:
        logging.warning(
            "Found %d running Docker containers derived from a '%s' image — cannot "
            "auto-pick one. Register it manually with set_service().",
            len(matches), expected_image,
        )
        return None
    container = matches[0]
    logging.info(
        "Found %s container %s (image %s).",
        expected_image, container["ID"], container["Image"],
    )
    return {"container": container["ID"], "image": container["Image"]}


def detect_services(
    major_version: str = "v1",
    project: str | None = None,
    containers: list | None = None,
) -> dict:
    """Detect running DraCor service containers by image name.

    Returns a fresh ``{api, frontend, metrics, triplestore}`` dict; each value
    is ``{"container": id, "image": image}`` for a detected service, else
    ``None``. Assumes the stack uses the standard ``dracor/*`` images.

    With ``project`` only that docker-compose project's containers are
    considered — the way to tell two side-by-side stacks apart. If the
    project filter matches nothing at all, detection retries unfiltered, so
    a stack started outside dracor-snap (a different project) is still found.
    """
    if containers is None:
        containers = list_containers(only_running=True, project=project)
    images = _SERVICE_IMAGES_LEGACY if major_version == "v0" else _SERVICE_IMAGES

    services: dict = {
        name: _detect_one(name, expected, containers)
        for name, expected in images.items()
    }
    # The api/eXist container may instead derive from dracor/stable-dracor.
    if services["api"] is None:
        services["api"] = _detect_one("api", "dracor/stable-dracor", containers)

    if project and all(v is None for v in services.values()):
        logging.debug(
            "No containers in compose project %r — retrying detection unfiltered.",
            project,
        )
        return detect_services(major_version, project=None)
    return services


# ---------------------------------------------------------------------------
# Bringing the stack up
# ---------------------------------------------------------------------------


def _download(url: str) -> str | None:
    """Download a compose file from ``url``. Returns its text or None."""
    response = requests.get(url)
    if response.status_code == 200:
        return response.text
    logging.warning("Could not download a compose file from %s (HTTP %s).", url, response.status_code)
    return None


def fetch_default_compose() -> str | None:
    """Download the bundled fallback empty-stack compose file."""
    raw = _download(DEFAULT_COMPOSE_URL)
    if raw is not None:
        logging.info("Fetched default compose file from %s.", DEFAULT_COMPOSE_URL)
    return raw


#: Canonical host port a non-offset DraCor stack publishes the frontend on.
#: The api's ``DRACOR_API_BASE`` embeds it; a port offset shifts it.
_FRONTEND_HOST_PORT = 8088


def _shift_port(entry, offset: int):
    """Shift the *host* side of a ``"HOST:CONTAINER"`` compose port mapping."""
    host, sep, rest = str(entry).partition(":")
    if not sep or not host.isdigit():
        return entry  # a bare container port, or non-numeric — leave it
    return f"{int(host) + offset}:{rest}"


def _shift_env(env, offset: int):
    """Shift the frontend host port embedded in service environment values."""
    old = f"localhost:{_FRONTEND_HOST_PORT}"
    new = f"localhost:{_FRONTEND_HOST_PORT + offset}"
    if isinstance(env, dict):
        return {k: (v.replace(old, new) if isinstance(v, str) else v) for k, v in env.items()}
    if isinstance(env, list):
        return [e.replace(old, new) if isinstance(e, str) else e for e in env]
    return env


def apply_port_offset(compose: dict, offset: int) -> dict:
    """Return a copy of a compose dict with every host port shifted by ``offset``.

    Container ports are left untouched — only the host side of each
    ``"HOST:CONTAINER"`` mapping moves — so several stacks can run side by
    side. The api service's ``DRACOR_API_BASE`` (which embeds the frontend
    host port) is shifted to match. ``offset`` of 0 is a no-op.
    """
    if not offset:
        return compose
    shifted = copy.deepcopy(compose)
    for svc in shifted.get("services", {}).values():
        if not isinstance(svc, dict):
            continue
        if "ports" in svc:
            svc["ports"] = [_shift_port(p, offset) for p in svc["ports"]]
        if "environment" in svc:
            svc["environment"] = _shift_env(svc["environment"], offset)
    return shifted


def compose_up(stack_name: str, *, compose_file: str | None = None,
               url: str | None = None, port_offset: int = 0) -> bool:
    """Bring a stack up with ``docker compose up -d``.

    Uses a local ``compose_file``, a compose downloaded from ``url``, or — when
    neither is given — the bundled default. ``port_offset`` shifts every host
    port (see :func:`apply_port_offset`) so the stack can run alongside others.
    Returns True if the up command was issued successfully.
    """
    # Fast path: a compose file, default ports — hand the file straight to docker.
    if compose_file is not None and not port_offset:
        result = subprocess.run(
            ["docker", "compose", "-p", stack_name, "-f", compose_file, "up", "-d"]
        )
        logging.debug("Started stack %r from compose file %s.", stack_name, compose_file)
        return result.returncode == 0

    # Otherwise resolve the compose to text (so it can be offset and/or piped).
    if compose_file is not None:
        raw = Path(compose_file).read_text(encoding="utf-8")
    elif url is not None:
        raw = _download(url)
    else:
        raw = fetch_default_compose()
    if raw is None:
        logging.warning("No compose configuration available — cannot start the stack.")
        return False
    if port_offset:
        raw = yaml.safe_dump(apply_port_offset(yaml.safe_load(raw), port_offset))

    result = subprocess.run(
        ["docker", "compose", "-p", stack_name, "-f", "-", "up", "-d"],
        input=raw.encode("utf-8"),
    )
    logging.info(
        "Started stack %r%s.",
        stack_name, f" with port offset {port_offset}" if port_offset else "",
    )
    return result.returncode == 0


# ---------------------------------------------------------------------------
# Tearing the stack down
# ---------------------------------------------------------------------------


def stop_container(container_id: str) -> None:
    """Stop a single container (``docker stop``)."""
    subprocess.run(["docker", "stop", container_id])


def stop_services(services: dict) -> int:
    """Stop every detected service container. Returns the number stopped."""
    stopped = 0
    for name, svc in services.items():
        if not svc or "container" not in svc:
            continue
        stop_container(svc["container"])
        logging.info("Stopped %s container '%s'.", name, svc["container"])
        stopped += 1
    return stopped


def compose_down(stack_name: str, *, volumes: bool = False) -> bool:
    """Tear a stack down with ``docker compose -p <name> down``.

    With ``volumes`` the data volumes are removed too (``down -v``) — a full
    reset. Returns True if the command succeeded.
    """
    cmd = ["docker", "compose", "-p", stack_name, "down"]
    if volumes:
        cmd.append("-v")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        logging.warning(
            "docker compose down for %r failed: %s", stack_name, result.stderr.strip()
        )
        return False
    logging.info("Stopped stack %r%s.", stack_name, " (with volumes)" if volumes else "")
    return True


# ---------------------------------------------------------------------------
# Writing a compose file from a running configuration
# ---------------------------------------------------------------------------


def write_compose_file(services: dict, *, name: str | None = None,
                       instance_id: str | None = None,
                       file_name: str | None = None) -> str:
    """Write the current service configuration as a docker-compose file.

    Returns the path written. NB: ports and environment are still hardcoded to
    the canonical 8080/8088/3030/8030 layout — a known limitation.
    """
    compose: dict = {"services": {}}
    for key, svc in services.items():
        if not svc:
            continue
        entry: dict = {"image": svc.get("image")}
        if key == "api":
            entry["environment"] = [
                "DRACOR_API_BASE=http://localhost:8088/api",
                "EXIST_PASSWORD =",
            ]
            entry["ports"] = ["8080:8080"]
            entry["depends_on"] = ["triplestore", "metrics"]
        elif key == "metrics":
            entry["ports"] = ["8030:8030"]
        elif key == "frontend":
            entry["environment"] = ["DRACOR_API=http://api:8080/exist/restxq"]
            entry["ports"] = ["8088:80"]
            entry["depends_on"] = ["api"]
        elif key == "triplestore":
            entry["environment"] = ["ADMIN_PASSWORD=qwerty"]
            entry["ports"] = ["3030:3030"]
        compose["services"][key] = entry

    title = f"# Stable DraCor System '{name}'" if name else "# Stable DraCor System"
    if file_name is None:
        file_name = f"compose.{name or instance_id}.yml"
    with open(file_name, "w") as fh:
        fh.write(title + "\n")
        yaml.dump(compose, fh)
    logging.info("Stored configuration (docker-compose file) as %s.", file_name)
    return file_name
