"""The bake pipeline — snapshotting a populated DraCor stack into a
self-describing, reproducible Docker image.

This lifts the validated reference shell scripts at
``botond-local-dracor/v2/bake/`` (``sanitize.sh``, ``build.sh``) into Python.
The pipeline:

1. :func:`sanitize` — scrub the running api container's eXist data dir
2. :func:`capture_provenance` — commits, base-image digest, UUID, timestamp
3. :func:`assemble_manifest` — build the manifest dict (MODERNIZATION.md §4.5)
4. render a Dockerfile + runtime files                       — sub-phase 5c
5. extract the data dir + ``docker buildx`` multi-arch build — sub-phase 5c

Sub-phases 5a–5b (this commit) implement steps 1–3.
"""

from __future__ import annotations

import base64
import copy
import json
import logging
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

from dracor_snap._exist import ExistClient
from dracor_snap.manifest import manifest_to_labels

#: Default security notice embedded in the manifest of a baked image.
DEFAULT_SECURITY_NOTICE = (
    "Contains a populated eXist-DB with pre-loaded DraCor corpora. The admin "
    "password is empty by default — override via the EXIST_PASSWORD env var. "
    "Treat the bundled state as world-readable; do not embed sensitive data."
)

#: A wiped GitHub-webhook secrets file — no placeholder secret leaks into the image.
SECRETS_STUB = "<secrets><gh-webhook/></secrets>"


class BakeError(RuntimeError):
    """Raised when a step of the bake pipeline fails a precondition."""


def _container_running(container: str) -> bool:
    """True iff the container is running. Accepts a container name *or* ID."""
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Running}}", container],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "true"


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

    # 5. flush in-memory writes to disk — best-effort.
    #    eXist journals its writes regardless, and the sync function name
    #    varies across eXist versions (`xmldb:sync()` is undefined in eXist
    #    6.4.0). The reference sanitize.sh issued the same call but its
    #    `curl -s` silently swallowed the resulting 400 — so the validated
    #    Botond v2 bake never really synced either. Don't hard-fail on it.
    logging.info("sanitize: flush to disk (best-effort)")
    try:
        exist.run_query("xmldb:sync()")
    except requests.RequestException as exc:
        logging.warning("sanitize: explicit sync skipped — %s", exc)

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


# ---------------------------------------------------------------------------
# Step 2 — capture provenance
# ---------------------------------------------------------------------------


def _docker_repo_digest(image: str) -> str | None:
    """Return the content-addressable digest (``sha256:…``) of a local image.

    Reads ``RepoDigests`` via ``docker inspect``; returns ``None`` if the
    image has no digest yet (e.g. never pushed/pulled) or isn't present.
    """
    result = subprocess.run(
        ["docker", "inspect", image, "--format", "{{json .RepoDigests}}"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        digests = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if digests:
        # e.g. "dracor/api@sha256:abc…" -> "sha256:abc…"
        return digests[0].split("@", 1)[-1]
    return None


def capture_provenance(api, base_image: str, branch: str = "main") -> dict:
    """Snapshot what is loaded in the running stack right now.

    Translation of ``build.sh`` step 2. Queries the live API for each
    corpus's commit SHA + play count (the API records the SHA in ``git.xml``
    at native-load time), reads the base image's digest, mints a system
    UUID, and stamps an RFC-3339 UTC timestamp.

    Args:
        api: HTTP client for the local DraCor API.
        base_image: The api service's image (e.g. ``dracor/api:1.3.0``).
        branch: Branch label recorded for every corpus. Defaults to ``"main"``.

    Returns:
        ``{system_id, timestamp, base_image, base_image_digest, corpora}``
        where ``corpora`` maps each name to ``{commit, branch, num_of_plays,
        repository}``.
    """
    corpora: dict = {}
    for entry in api.get(method="corpora"):
        name = entry["name"]
        detail = api.get(corpusname=name)
        corpora[name] = {
            "commit": detail.get("commit"),
            "branch": branch,
            "num_of_plays": len(detail.get("plays", [])),
            "repository": detail.get("repository"),
        }

    return {
        "system_id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "base_image": base_image,
        "base_image_digest": _docker_repo_digest(base_image),
        "corpora": corpora,
    }


# ---------------------------------------------------------------------------
# Step 3 — assemble the manifest
# ---------------------------------------------------------------------------


def assemble_manifest(
    provenance: dict,
    *,
    system_name: str,
    system_description: str,
    security_notice: str,
    services: dict,
) -> dict:
    """Build the manifest dict from captured provenance (MODERNIZATION.md §4.5).

    Translation of ``build.sh`` step 3. The per-corpus ``sources`` structure
    is preserved (not flattened) — every corpus here has one source of
    ``type: repository``, but the shape keeps the schema's expressive power.

    Args:
        provenance: The dict returned by :func:`capture_provenance`.
        system_name / system_description / security_notice: System metadata.
        services: The services block, e.g.
            ``{"api": {"image", "base-image", "version", "existdb"},
            "frontend": {"image"}, ...}``.

    Returns:
        The manifest dict — ready to JSON-encode for the ``org.dracor.manifest``
        label and to flatten via :func:`dracor_snap.manifest.manifest_to_labels`.
    """
    corpora: dict = {}
    for cname, c in provenance["corpora"].items():
        repo_url = c.get("repository")
        source_key = (
            repo_url.rstrip("/").rsplit("/", 1)[-1] if repo_url else f"{cname}dracor"
        )
        source: dict = {
            "type": "repository",
            "corpusname": cname,
            "branch": c.get("branch", "main"),
            "num-of-plays": c["num_of_plays"],
        }
        if repo_url:
            source["url"] = repo_url
        if c.get("commit"):
            source["commit"] = c["commit"]
        corpora[cname] = {
            "corpusname": cname,
            "num-of-plays": c["num_of_plays"],
            "sources": {source_key: source},
        }

    return {
        "version": "v1",
        "system": {
            "id": provenance["system_id"],
            "name": system_name,
            "description": system_description,
            "timestamp": provenance["timestamp"],
            "security-notice": security_notice,
        },
        "services": services,
        "corpora": corpora,
    }


# ---------------------------------------------------------------------------
# Step 4 — runtime files, image labels, Dockerfile
# ---------------------------------------------------------------------------

#: Where the bundled runtime files land inside the baked image.
RUNTIME_COMPOSE_PATH = "/etc/dracor/runtime/compose.yaml"
RUNTIME_README_PATH = "/etc/dracor/runtime/README.md"


def _runtime_readme(image_tag: str) -> str:
    """A short consumer-facing README bundled into the baked image."""
    return (
        f"# {image_tag}\n\n"
        "A self-describing DraCor snapshot baked with dracor-snap.\n\n"
        "## Run it\n\n"
        "```sh\n"
        f"docker run --rm -p 8080:8080 {image_tag}\n"
        "```\n\n"
        "Or run the full stack with the bundled compose file:\n\n"
        "```sh\n"
        f"docker cp $(docker create {image_tag}):{RUNTIME_COMPOSE_PATH} ./compose.yaml\n"
        "docker compose -f compose.yaml up -d\n"
        "```\n\n"
        "## Provenance\n\n"
        "The full reproducibility manifest — every corpus, its source repo and\n"
        "commit — is in the image's Docker labels under `org.dracor.manifest`.\n"
        "Read it with `dracor-snap inspect " + image_tag + "` or `docker inspect`.\n"
    )


def generate_runtime_files(image_tag: str, profile: dict) -> tuple[str, str]:
    """Produce the runtime ``compose.yaml`` + ``README.md`` for a baked image.

    The compose file is a copy of ``profile`` with the ``api`` service's
    image pointed at ``image_tag`` — so a consumer can run the baked image
    as a full stack. Returns ``(compose_yaml, readme_markdown)``.
    """
    compose = copy.deepcopy(profile)
    services = compose.get("services", {})
    if "api" in services:
        services["api"]["image"] = image_tag
    compose_yaml = yaml.safe_dump(compose, sort_keys=False)
    return compose_yaml, _runtime_readme(image_tag)


def _b64(text: str) -> str:
    """Base64-encode text, newlines stripped — safe for a Docker label value."""
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _runtime_labels(compose_yaml: str, readme_md: str) -> dict[str, str]:
    """The ``org.dracor.manifest.runtime.*`` self-sufficiency labels."""
    return {
        "org.dracor.manifest.runtime.compose-path": RUNTIME_COMPOSE_PATH,
        "org.dracor.manifest.runtime.readme-path": RUNTIME_README_PATH,
        "org.dracor.manifest.runtime.compose-b64": _b64(compose_yaml),
        "org.dracor.manifest.runtime.readme-b64": _b64(readme_md),
        "org.dracor.manifest.runtime.quickstart": (
            "docker inspect <image> --format "
            "'{{ index .Config.Labels \"org.dracor.manifest.runtime.compose-b64\" }}' "
            "| base64 -d > compose.yaml && docker compose -f compose.yaml up -d"
        ),
    }


def _oci_labels(manifest: dict, base_image: str, base_image_digest: str | None) -> dict[str, str]:
    """The ``org.opencontainers.image.*`` standard labels (for non-DraCor tooling)."""
    system = manifest.get("system", {})
    labels = {
        "org.opencontainers.image.title": system.get("name", "DraCor snapshot"),
        "org.opencontainers.image.description": system.get("description", ""),
        "org.opencontainers.image.created": system.get("timestamp", ""),
        "org.opencontainers.image.authors": "Ingo Börner <ingo.boerner@uni-potsdam.de>",
        "org.opencontainers.image.vendor": "dracor.org",
        "org.opencontainers.image.url": "https://dracor.org/",
        "org.opencontainers.image.documentation": "https://dracor.org/doc/api",
        "org.opencontainers.image.base.name": base_image,
    }
    if base_image_digest:
        labels["org.opencontainers.image.base.digest"] = base_image_digest
    return labels


def assemble_image_labels(
    manifest: dict,
    *,
    base_image: str,
    base_image_digest: str | None,
    runtime_compose: str,
    runtime_readme: str,
) -> dict[str, str]:
    """Assemble the complete Docker label set for a baked image.

    Combines: the indexed ``org.dracor.manifest.*`` labels, the single
    JSON ``org.dracor.manifest`` label (round-trip source of truth), the
    ``runtime.*`` self-sufficiency labels, and the OCI standard labels.
    """
    api = manifest.get("services", {}).get("api", {})
    labels = dict(
        manifest_to_labels(
            manifest,
            service="api",
            this_image=api.get("image"),
            base_image=api.get("base-image"),
        )
    )
    labels["org.dracor.manifest"] = json.dumps(manifest, separators=(",", ":"))
    labels.update(_runtime_labels(runtime_compose, runtime_readme))
    labels.update(_oci_labels(manifest, base_image, base_image_digest))
    return labels


_DOCKERFILE_HEADER = "# Generated by dracor-snap at bake time — do not edit.\n"


def render_dockerfile(labels: dict[str, str], *, base_image: str) -> tuple[str, dict[str, str]]:
    """Render the Dockerfile for a bake.

    The image is ``base_image`` plus the populated eXist data dir and the
    runtime files, stamped with ``labels``. Every label *value* is passed as
    a build arg (returned alongside the text) rather than inlined — so no
    value needs Dockerfile escaping, however much JSON or base64 it carries.

    Returns ``(dockerfile_text, build_args)``.
    """
    build_args: dict[str, str] = {}
    arg_lines: list[str] = []
    label_pairs: list[str] = []
    for i, (key, value) in enumerate(labels.items()):
        arg = f"DRACOR_LBL_{i}"
        build_args[arg] = value
        arg_lines.append(f"ARG {arg}")
        label_pairs.append(f'      "{key}"="${{{arg}}}"')

    text = (
        _DOCKERFILE_HEADER
        + f"FROM {base_image}\n\n"
        + "COPY --chown=dracor:dracor exist-data /opt/exist/data\n"
        + "COPY --chown=dracor:dracor runtime /etc/dracor/runtime\n\n"
        + "\n".join(arg_lines)
        + "\n\n"
        + "LABEL \\\n"
        + " \\\n".join(label_pairs)
        + "\n"
    )
    return text, build_args


# ---------------------------------------------------------------------------
# Step 5 — extract the data dir + docker buildx
# ---------------------------------------------------------------------------


def _buildx_available() -> bool:
    """True iff ``docker buildx`` is usable."""
    return subprocess.run(["docker", "buildx", "version"], capture_output=True).returncode == 0


def _docker_cp(container: str, src: str, dst: str) -> None:
    """Copy a path out of a container (``docker cp``). Raises on failure."""
    result = subprocess.run(
        ["docker", "cp", f"{container}:{src}", dst], capture_output=True, text=True
    )
    if result.returncode != 0:
        raise BakeError(f"docker cp {container}:{src} failed: {result.stderr.strip()}")


def _buildx_build(
    context: Path,
    tag: str,
    build_args: dict[str, str],
    platforms: tuple[str, ...],
    push: bool,
) -> None:
    """Invoke ``docker buildx build``.

    ``push=True`` builds every requested platform and pushes to the registry;
    ``push=False`` builds a single (host) arch and ``--load``s it locally —
    buildx cannot ``--load`` a multi-platform image.
    """
    cmd = ["docker", "buildx", "build", "-t", tag, "-f", str(context / "Dockerfile")]
    if push:
        cmd += ["--platform", ",".join(platforms), "--push"]
    else:
        cmd += ["--load"]
    for key, value in build_args.items():
        cmd += ["--build-arg", f"{key}={value}"]
    cmd.append(str(context))

    logging.info("bake: docker buildx build (%s)", "push" if push else "load")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise BakeError(f"docker buildx build failed:\n{result.stderr.strip()}")


def bake_image(
    *,
    tag: str,
    api,
    exist: ExistClient,
    container: str,
    base_image: str,
    services: dict,
    profile: dict,
    system_name: str,
    system_description: str,
    security_notice: str = DEFAULT_SECURITY_NOTICE,
    platforms: tuple[str, ...] = ("linux/amd64", "linux/arm64"),
    push: bool = False,
    do_sanitize: bool = True,
) -> dict:
    """The full bake pipeline: sanitise → provenance → manifest → Dockerfile
    → extract the data dir → ``docker buildx build``.

    Returns build metadata (tag, platforms, corpora, manifest size).
    Raises :class:`BakeError` on any failed step.
    """
    logging.info("bake: preflight")
    if not _buildx_available():
        raise BakeError("docker buildx is not available")
    if not _container_running(container):
        raise BakeError(f"container {container!r} is not running")

    if do_sanitize:
        sanitize(exist, container)

    provenance = capture_provenance(api, base_image)
    manifest = assemble_manifest(
        provenance,
        system_name=system_name,
        system_description=system_description,
        security_notice=security_notice,
        services=services,
    )
    compose_yaml, readme = generate_runtime_files(tag, profile)
    labels = assemble_image_labels(
        manifest,
        base_image=base_image,
        base_image_digest=provenance["base_image_digest"],
        runtime_compose=compose_yaml,
        runtime_readme=readme,
    )
    dockerfile, build_args = render_dockerfile(labels, base_image=base_image)

    with tempfile.TemporaryDirectory(prefix="dracor-snap-bake-") as ctx:
        ctx_path = Path(ctx)
        logging.info("bake: extracting eXist data dir (docker cp)")
        _docker_cp(container, "/opt/exist/data", str(ctx_path / "exist-data"))
        runtime_dir = ctx_path / "runtime"
        runtime_dir.mkdir()
        (runtime_dir / "compose.yaml").write_text(compose_yaml, encoding="utf-8")
        (runtime_dir / "README.md").write_text(readme, encoding="utf-8")
        (ctx_path / "Dockerfile").write_text(dockerfile, encoding="utf-8")
        _buildx_build(ctx_path, tag, build_args, platforms, push)

    return {
        "tag": tag,
        "platforms": list(platforms) if push else ["host"],
        "pushed": push,
        "corpora": list(manifest["corpora"]),
        "manifest_bytes": len(labels["org.dracor.manifest"]),
    }
