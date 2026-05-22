"""Environment preflight checks — `docker --version` + OS warning.

These do not depend on any DraCorSnap instance state. Calling them from
`DraCorSnap.__init__` will become optional in a later phase (constructing
a snap shouldn't require Docker just to look at it).
"""

from __future__ import annotations

import logging
import os
import subprocess


def check_docker_installed() -> bool:
    """Return True iff `docker --version` runs and looks like Docker.

    Logs an INFO line on success or a WARNING with install instructions
    on failure. Never raises.
    """
    try:
        run_check = subprocess.run(["docker", "--version"], capture_output=True)
    except FileNotFoundError:
        run_check = None

    if run_check is not None and "Docker version" in run_check.stdout.decode("utf-8"):
        logging.info("Docker is available.")
        return True

    logging.warning(
        "Docker is not available and/or can not run subprocesses."
        "Install Docker Desktop: https://www.docker.com/products/docker-desktop/"
    )
    return False


def check_operation_system() -> str:
    """Return os.name; warn loudly if running on Windows."""
    operation_system = os.name
    logging.debug(f"Detected Operation System Type: {operation_system!r}")
    if operation_system == "nt":
        logging.warning(
            "The client has not been tested on Windows. There might be some "
            "limitations regarding the management of Docker images/containers. "
            "Please report any bugs."
        )
    return operation_system
