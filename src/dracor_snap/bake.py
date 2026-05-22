"""The bake pipeline — snapshotting a populated DraCor stack into a
self-describing, reproducible Docker image.

This lifts the validated reference shell scripts at
``botond-local-dracor/v2/bake/`` (``sanitize.sh``, ``build.sh``) into Python.
The pipeline:

1. :func:`sanitize` — scrub the running api container's eXist data dir
2. capture provenance (commits, base-image digest, …)        — sub-phase 5b
3. assemble the manifest                                     — sub-phase 5b
4. render a Dockerfile + runtime files                       — sub-phase 5c
5. extract the data dir + ``docker buildx`` multi-arch build — sub-phase 5c

Sub-phase 5a (this commit) implements step 1.
"""

from __future__ import annotations

import logging
import subprocess

from dracor_snap._exist import ExistClient

#: A wiped GitHub-webhook secrets file — no placeholder secret leaks into the image.
SECRETS_STUB = "<secrets><gh-webhook/></secrets>"


class BakeError(RuntimeError):
    """Raised when a step of the bake pipeline fails a precondition."""


def _container_running(container: str) -> bool:
    """True iff a container with exactly this name is running."""
    result = subprocess.run(
        ["docker", "ps", "--filter", f"name={container}", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
    )
    return container in result.stdout.split()


def _docker_exec(container: str, args: list[str]) -> subprocess.CompletedProcess:
    """Run a command inside the container via ``docker exec``."""
    return subprocess.run(
        ["docker", "exec", container, *args],
        capture_output=True,
        text=True,
    )


def sanitize(exist: ExistClient, container: str) -> dict:
    """Pre-bake sanitisation of the running api container's eXist data dir.

    A faithful translation of ``bake/sanitize.sh``. Mutates the data dir in
    place; idempotent. After this returns cleanly the data dir is safe to
    ``docker cp`` out and bake into a published image. Without it, the bake
    would leak the GitHub-webhook secret placeholder, prevent runtime
    password rotation, and might carry mid-flight WAL fragments.

    Steps:
      0. preflight — the container is running, the eXist API responds
      1. wipe ``/db/data/dracor/secrets.xml`` to a ``<gh-webhook/>`` stub
      2. confirm the admin password is empty (the bake assumes empty)
      3. delete ``/opt/exist/data/.docker_secret`` (so the deployed image
         applies ``EXIST_PASSWORD`` from env on every cold boot)
      4. truncate the eXist WAL log files
      5. ``xmldb:sync()`` to flush in-memory writes to disk

    Args:
        exist: Client for the stack's eXist-db server.
        container: Name of the api container (for ``docker exec``).

    Returns:
        A report dict: ``docker_secret_present`` (expect ``"no"``) and
        ``secrets_xml_wiped`` (expect ``True``).

    Raises:
        BakeError: on a failed precondition (container down, API not
            responding, or a non-empty admin password).
    """
    # 0. preflight
    logging.info("sanitize: preflight")
    if not _container_running(container):
        raise BakeError(f"container {container!r} is not running")
    if not exist.ping("/restxq/v1/info"):
        raise BakeError(f"eXist API not responding at {exist.base_url}/restxq/v1/info")

    # 1. wipe secrets.xml to a stub
    logging.info("sanitize: wiping secrets.xml to a <gh-webhook/> stub")
    exist.put("data/dracor/secrets.xml", SECRETS_STUB)

    # 2. confirm the admin password is empty
    logging.info("sanitize: confirming the admin password is empty")
    if not exist.get("data/dracor/secrets.xml", auth=("admin", "")).ok:
        raise BakeError(
            "admin password is NOT empty — reset it to empty before baking "
            "(the baked image's entrypoint assumes an empty password)"
        )

    # 3. delete .docker_secret
    logging.info("sanitize: deleting .docker_secret")
    _docker_exec(container, ["rm", "-f", "/opt/exist/data/.docker_secret"])

    # 4. truncate WAL log files
    logging.info("sanitize: truncating WAL logs")
    _docker_exec(
        container,
        ["sh", "-c", 'for f in /opt/exist/data/[0-9]*.log; do : > "$f"; done'],
    )

    # 5. flush in-memory writes to disk
    logging.info("sanitize: xmldb:sync()")
    exist.run_query("xmldb:sync()")

    report = _sanitisation_report(exist, container)
    logging.info("sanitize: done — %s", report)
    return report


def _sanitisation_report(exist: ExistClient, container: str) -> dict:
    """Assemble a post-sanitisation report dict (best-effort)."""
    docker_secret = _docker_exec(
        container,
        ["sh", "-c", "test -e /opt/exist/data/.docker_secret && echo yes || echo no"],
    ).stdout.strip()
    return {
        "docker_secret_present": docker_secret or "?",
        "secrets_xml_wiped": exist.get("data/dracor/secrets.xml").ok,
    }
