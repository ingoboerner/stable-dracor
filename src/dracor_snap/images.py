"""Docker image inspection helpers.

Read-only operations over local Docker images: list them, read their
labels. Both shell out to `docker` via subprocess (no docker-py — see
MODERNIZATION.md NF4).

The image *baking* operations (`docker commit`, `docker push`) still live
on `DraCorSnap` because they mutate snap state (the list of images to
publish); they will move here in a later phase once that state is untangled.
"""

from __future__ import annotations

import json
import subprocess


def list_docker_images() -> list[dict]:
    """Return all local Docker images as a list of dicts (`docker images`)."""
    operation = subprocess.run(
        ["docker", "images", "--format", "{{json . }}"],
        capture_output=True,
    )
    images = []
    for item in operation.stdout.decode("utf-8").split("\n"):
        if item != "":
            images.append(json.loads(item))
    return images


def get_labels_from_docker_image(image_id: str) -> dict:
    """Return the `Config.Labels` of a Docker image as a dict.

    Args:
        image_id: ID or tag of the image.
    """
    operation = subprocess.run(
        ["docker", "inspect", image_id, "--format", "{{ json .Config.Labels }}"],
        capture_output=True,
    )
    return json.loads(operation.stdout.decode())
