"""dracor-ops — a FastMCP server wrapping :class:`dracor_snap.DraCorSnap`.

A thin operational layer over the library, symmetric with :mod:`dracor_snap.cli`:
where the CLI wires commands to library methods, this wires MCP tools to the same
methods. It owns only what the DraCor HTTP API itself cannot do — Docker
lifecycle, the client-side corpus loaders, and the bake/restore round-trip.

Run it via the ``dracor-snap-mcp`` console entry point (installed with the
``[mcp]`` extra), or with ``fastmcp run src/dracor_snap/mcp.py``.

The server is stateless underneath: a fresh ``DraCorSnap`` is built per tool
call (construction is pure — see ``DraCorSnap.__init__``). ``start_stack``
returns a stack *handle* ``{name, port_offset, api_url}``; later tools accept
those fields to target the same stack, and fall back to the most-recently
started stack when they are omitted.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime
from typing import Literal, Optional

from fastmcp import FastMCP

from dracor_snap import DraCorSnap, __version__


INSTRUCTIONS = """
dracor-ops — operate local DraCor Docker stacks.

Manages containerised DraCor stacks (DraCor API + frontend + metrics +
triplestore) and the operations the DraCor HTTP API cannot do itself: Docker
lifecycle, client-side corpus loaders, and the bake <-> restore reproducibility
round-trip.

# Prerequisites
Docker must be installed AND running. Every tool except inspect_image and
list_dracor_corpora needs it. If a tool fails with a Docker-ish error, call
diagnose — it checks the host's Docker environment and reports what to fix.

# Scope — NOT this server's job
It does not read play/corpus content or resolve human play titles. Use a
DraCor API MCP (pointed at a stack's api_url) or dracor-kg for that. Resolve
titles to play *slugs* there first — a play's DraCor `name` IS its slug, and
that is what load_corpus's include/exclude expect.

# Typical workflows
- Discover what corpora exist:  list_dracor_corpora
- Running DraCor with a corpus: start_stack -> load_corpus -> stack_status
- Freeze a stack:               bake -> poll bake_status -> inspect_image
- Reproduce a snapshot:         restore (from an image tag or a manifest
  .json) — it returns a verification report, no separate verify step
- Inspect an image cold:        inspect_image (no stack needed)
- Check the host is ready:      diagnose

# Order of operations
load_corpus, bake, stack_status and get_manifest need a stack already up —
call start_stack (or restore) first. diagnose, list_dracor_corpora and
inspect_image need no stack.

# Stack handle
start_stack returns {name, port_offset, api_url}. Pass those fields to later
tools to target that stack; omit them and the most-recently-started stack is
used. To run several stacks at once, give each a distinct name AND port_offset
(every host port shifts by port_offset). If the default ports (frontend 8088,
api 8080, ...) are taken, start with a port_offset (e.g. 100).

# Corpus name != repo name
load_corpus method "native" takes a DraCor *registry* name (e.g. "bash").
method "repo" takes a *GitHub repository* name (e.g. "bashdracor") — often
different. list_dracor_corpora shows both for every corpus; consult it rather
than guessing.

# Trust outcomes, not `ok`
`ok` in a result means the call completed, not that the result is correct — a
"native" load can report ok over an EMPTY corpus (its in-container GitHub
fetch does not retry). Confirm every load with stack_status. Prefer the
client-side loaders (repo/api/dir) whenever a load must be reliable or
reproducible.

# Provenance
A baked image is authoritative — bake captures corpus sources from the live
stack, so inspect_image on a baked image is trustworthy. get_manifest reflects
only the current call's client instance and is normally empty; use
stack_status to see what is actually loaded.

# Long-running & destructive work
bake runs a multi-arch `docker buildx` (minutes): it returns a job_id
immediately — poll bake_status until status is "done" or "error". start_stack
and restore block and can take 1-2 min (cold eXist boot). stop_stack with
remove_volumes=true DELETES the stack's loaded data irrecoverably — bake it
into an image first if you need it back.
"""

mcp = FastMCP(name="dracor-ops", instructions=INSTRUCTIONS)


# --------------------------------------------------------------------------
# Stack-handle resolution — stateless tools + a "most recent stack" default.
# --------------------------------------------------------------------------

#: The most recently started/restored stack, used when a tool is called
#: without an explicit handle.
_LAST_STACK: Optional[dict] = None

#: In-memory registry of background bake jobs, keyed by job id.
_BAKE_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()


def _resolve_stack(name: Optional[str], port_offset: int,
                   api_url: Optional[str]) -> dict:
    """Resolve a stack handle from explicit args, or the most-recent stack.

    When no handle field is given (no name, zero offset, no url) and a stack
    has been started this session, that stack is reused.
    """
    if name is None and not port_offset and api_url is None and _LAST_STACK:
        return dict(_LAST_STACK)
    return {"name": name, "port_offset": port_offset or 0, "api_url": api_url}


def _snap(stack: dict) -> DraCorSnap:
    """Build a DraCorSnap for the given stack handle."""
    return DraCorSnap(
        name=stack["name"],
        port_offset=stack["port_offset"],
        api_base_url=stack["api_url"],
    )


def _remember(stack: dict, snap: DraCorSnap) -> dict:
    """Record `stack` as the most-recent one and return its handle."""
    global _LAST_STACK
    handle = {
        "name": stack["name"],
        "port_offset": stack["port_offset"],
        "api_url": snap.api_base_url,
    }
    _LAST_STACK = dict(handle)
    return handle


def _services_view(snap: DraCorSnap) -> dict:
    """The detected services, dropping the empty (undetected) slots."""
    return {name: svc for name, svc in snap.services.items() if svc}


# --------------------------------------------------------------------------
# Stack lifecycle
# --------------------------------------------------------------------------


@mcp.tool
def start_stack(profile: str = "latest",
                name: Optional[str] = None,
                port_offset: int = 0,
                compose_file: Optional[str] = None) -> dict:
    """Spin up a local DraCor stack from published Docker images.

    Blocks until the DraCor API becomes reachable (a cold eXist boot can take
    a minute or two). Returns the stack handle to pass to later tools.

    Args:
        profile: Bundled stack profile to use (e.g. "latest"). Ignored when
            compose_file is given.
        name: Stack name = docker compose project. Set it (together with a
            distinct port_offset) to run this stack alongside another.
        port_offset: Shift every host port by this amount (frontend 8088+N,
            api 8080+N, ...), so the stack does not collide with another.
        compose_file: Path to a user-supplied compose file. Overrides profile.

    Returns:
        {ok, handle, services, frontend_url, api_url} — or {ok: False, error}.
    """
    stack = {"name": name, "port_offset": port_offset or 0, "api_url": None}
    snap = _snap(stack)

    if compose_file is None:
        from dracor_snap.profiles import ProfileNotFoundError, ProfileRegistry

        try:
            compose_file = str(ProfileRegistry().resolve_path(profile))
        except ProfileNotFoundError as err:
            return {"ok": False, "error": str(err)}

    try:
        reachable = snap.run(compose_file=compose_file)
    except Exception as err:  # noqa: BLE001 — surface any Docker/compose failure
        return {"ok": False, "error": f"{type(err).__name__}: {err}"}

    handle = _remember(stack, snap)
    return {
        "ok": reachable,
        "handle": handle,
        "services": _services_view(snap),
        "frontend_url": snap.frontend_url,
        "api_url": snap.api_base_url,
        "note": None if reachable else
        "stack started but the API did not become reachable in time — "
        "check `docker ps` and retry stack_status",
    }


@mcp.tool
def stop_stack(name: Optional[str] = None,
               port_offset: int = 0,
               api_url: Optional[str] = None,
               remove_volumes: bool = False) -> dict:
    """Stop a running DraCor stack.

    Args:
        name, port_offset, api_url: Stack handle. Omit to use the most recent.
        remove_volumes: Also remove the data volumes (a full reset). Without
            it the containers are only stopped and can be restarted.

    Returns:
        {ok, stopped, removed_volumes} — or {ok: False, error}.
    """
    stack = _resolve_stack(name, port_offset, api_url)
    try:
        stopped = _snap(stack).down(volumes=remove_volumes)
    except Exception as err:  # noqa: BLE001
        return {"ok": False, "error": f"{type(err).__name__}: {err}"}
    return {"ok": True, "stopped": stopped, "removed_volumes": remove_volumes}


@mcp.tool
def stack_status(name: Optional[str] = None,
                 port_offset: int = 0,
                 api_url: Optional[str] = None) -> dict:
    """Report a stack's URLs, running services and loaded corpora.

    Args:
        name, port_offset, api_url: Stack handle. Omit to use the most recent.

    Returns:
        {reachable, handle, frontend_url, api_url, services, corpora}.
        `corpora` is the API's /corpora listing, or None if unreachable.
    """
    stack = _resolve_stack(name, port_offset, api_url)
    snap = _snap(stack)
    services = _services_view(snap)

    corpora = None
    reachable = False
    try:
        corpora = snap.list_corpora()
        reachable = True
    except Exception:  # noqa: BLE001 — stack may simply be down
        pass

    return {
        "reachable": reachable,
        "handle": {"name": stack["name"], "port_offset": stack["port_offset"],
                   "api_url": snap.api_base_url},
        "frontend_url": snap.frontend_url,
        "api_url": snap.api_base_url,
        "services": services,
        "corpora": corpora,
    }


# --------------------------------------------------------------------------
# Corpus loading — one tool, four mechanisms.
# --------------------------------------------------------------------------


@mcp.tool
def load_corpus(method: Literal["native", "repo", "api", "dir"],
                corpus: Optional[str] = None,
                repo: Optional[str] = None,
                path: Optional[str] = None,
                owner: str = "dracor-org",
                source_url: Optional[str] = None,
                as_name: Optional[str] = None,
                into: Optional[str] = None,
                include: Optional[list[str]] = None,
                exclude: Optional[list[str]] = None,
                commit: Optional[str] = None,
                branch: str = "main",
                name: Optional[str] = None,
                port_offset: int = 0,
                api_url: Optional[str] = None) -> dict:
    """Load a corpus into a running stack — pick one of four mechanisms.

    Methods:
      - "native": DraCor-native register+trigger of a known corpus. Whole
        corpus, current HEAD. Needs `corpus` (registry name, e.g. "ger").
      - "repo": walk a GitHub repo client-side. Needs `repo`. Supports
        `commit` pinning and `include`/`exclude` play filtering.
      - "api": copy plays from another running DraCor API. Needs `corpus`
        (the source corpus name); `source_url` defaults to dracor.org.
        Supports `include`/`exclude`.
      - "dir": load TEI files from a local directory. Needs `path`.

    `include`/`exclude` are lists of play *slugs* (a play's DraCor `name`);
    resolve human titles to slugs via the DraCor API / dracor-kg MCP first.
    Pass `as_name` to create a NEW corpus, or `into` to append the loaded
    plays as another source of an EXISTING corpus (mutually exclusive).

    Reliability — pick the method deliberately. "native" is a fire-and-forget
    trigger: the API loads the corpus from GitHub *inside the container* with
    no retry, so a transient network error there leaves the corpus registered
    but empty (the call still reports ok). The client-side methods
    (repo/api/dir) fetch host-side, in-process, and report per-play errors —
    prefer them whenever the load must be reliable or reproducible. Whichever
    you use, confirm the outcome with stack_status afterwards.

    Args:
        method: One of native | repo | api | dir.
        corpus: Corpus name (native, api).
        repo: GitHub repository name (repo).
        path: Local directory of TEI files (dir).
        owner: GitHub repository owner (repo). Default "dracor-org".
        source_url: Source DraCor API base URL (api). Default dracor.org.
        as_name: Create a new corpus with this name.
        into: Append into this existing corpus instead.
        include: Keep only these play slugs (repo, api).
        exclude: Skip these play slugs (repo, api).
        commit: Pin to this commit SHA (repo).
        branch: Branch to read from (native, repo). Default "main".
        name, port_offset, api_url: Stack handle. Omit to use the most recent.

    Returns:
        {ok, method, corpora} — or {ok: False, error}.
    """
    if include and exclude:
        return {"ok": False, "error": "include and exclude are mutually exclusive"}
    if as_name and into:
        return {"ok": False, "error": "as_name and into are mutually exclusive"}

    stack = _resolve_stack(name, port_offset, api_url)
    snap = _snap(stack)

    try:
        if method == "native":
            if not corpus:
                return {"ok": False, "error": "method 'native' needs `corpus`"}
            ok = snap.load_corpus(corpus, branch=branch)
        elif method == "repo":
            if not repo:
                return {"ok": False, "error": "method 'repo' needs `repo`"}
            ok = snap.load_corpus_from_repo(
                repo=repo, owner=owner, as_name=as_name, into=into,
                commit=commit, branch=branch,
                include=include or None, exclude=exclude or None,
            )
        elif method == "api":
            if not corpus:
                return {"ok": False, "error": "method 'api' needs `corpus`"}
            ok = snap.load_corpus_from_api(
                source_corpus=corpus, source_api_url=source_url,
                as_name=as_name, into=into,
                include=include or None, exclude=exclude or None,
            )
        else:  # "dir"
            if not path:
                return {"ok": False, "error": "method 'dir' needs `path`"}
            if not as_name and not into:
                return {"ok": False, "error": "method 'dir' needs `as_name` or `into`"}
            ok = snap.load_corpus_from_files(directory=path, as_name=as_name, into=into)
    except Exception as err:  # noqa: BLE001
        return {"ok": False, "error": f"{type(err).__name__}: {err}"}

    try:
        corpora = snap.list_corpora()
    except Exception:  # noqa: BLE001
        corpora = None

    return {"ok": bool(ok), "method": method, "corpora": corpora}


# --------------------------------------------------------------------------
# Bake — long-running, run as a background job.
# --------------------------------------------------------------------------


def _run_bake_job(job_id: str, snap: DraCorSnap, tag: str,
                  profile: str, platforms: tuple, push: bool,
                  sanitize: bool) -> None:
    """Thread body: run the bake and record its outcome in the job registry."""
    try:
        result = snap.bake(
            tag, profile_name=profile, platforms=platforms,
            push=push, sanitize=sanitize,
        )
        outcome = {"status": "done", "result": result, "error": None}
    except Exception as err:  # noqa: BLE001
        outcome = {"status": "error", "result": None,
                   "error": f"{type(err).__name__}: {err}"}
    with _JOBS_LOCK:
        _BAKE_JOBS[job_id].update(outcome,
                                  finished=datetime.now().isoformat())


@mcp.tool
def bake(tag: str,
         profile: str = "latest",
         push: bool = False,
         platforms: Optional[list[str]] = None,
         sanitize: bool = True,
         name: Optional[str] = None,
         port_offset: int = 0,
         api_url: Optional[str] = None) -> dict:
    """Bake a running stack into a self-describing, reproducible image.

    Long-running (`docker buildx`, minutes): this returns immediately with a
    job_id — poll bake_status(job_id) until it reports "done" or "error".

    Tag convention: prefix a local, non-pushed image with "local/" (e.g.
    "local/my-dracor:2026-05-22") to mark that it is not registry-bound; use
    your registry namespace only together with push=True.

    Args:
        tag: Image tag to build (e.g. "me/my-dracor:v1").
        profile: Stack profile for the image's bundled runtime compose.
        push: Push a multi-arch image, or build a local single-arch one.
        platforms: Target platforms for a push build. Default amd64 + arm64.
        sanitize: Run the pre-bake sanitisation pass (recommended).
        name, port_offset, api_url: Stack handle. Omit to use the most recent.

    Returns:
        {ok, job_id, status: "running", tag} — or {ok: False, error}.
    """
    stack = _resolve_stack(name, port_offset, api_url)
    snap = _snap(stack)
    plats = tuple(platforms) if platforms else ("linux/amd64", "linux/arm64")

    job_id = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        _BAKE_JOBS[job_id] = {
            "job_id": job_id, "tag": tag, "status": "running",
            "started": datetime.now().isoformat(), "finished": None,
            "result": None, "error": None,
        }

    thread = threading.Thread(
        target=_run_bake_job, daemon=True,
        args=(job_id, snap, tag, profile, plats, push, sanitize),
    )
    thread.start()
    return {"ok": True, "job_id": job_id, "status": "running", "tag": tag}


@mcp.tool
def bake_status(job_id: str) -> dict:
    """Poll a background bake job started by the bake tool.

    Args:
        job_id: The job id returned by bake.

    Returns:
        The job record: {job_id, tag, status, started, finished, result,
        error}. status is "running", "done" or "error".
    """
    with _JOBS_LOCK:
        job = _BAKE_JOBS.get(job_id)
        return dict(job) if job else {"error": f"no such bake job: {job_id!r}"}


# --------------------------------------------------------------------------
# Restore — the inverse of bake.
# --------------------------------------------------------------------------


@mcp.tool
def restore(source: str,
            profile: Optional[str] = None,
            compose_file: Optional[str] = None,
            verify: bool = True,
            name: Optional[str] = None,
            port_offset: int = 0) -> dict:
    """Rebuild a DraCor system from a manifest — the inverse of bake.

    Spins up a fresh stack from upstream images and replays every recorded
    corpus load. Blocks until done. The restored stack becomes the most-recent
    stack handle.

    Args:
        source: A baked image tag OR a path to a manifest .json file.
        profile: Stack profile for the fresh stack. Default: auto-select from
            the manifest's api base-image.
        compose_file: A compose file to use instead of a bundled profile.
        verify: Run the post-restore verification pass.
        name, port_offset: Run the restored stack under this name / port
            offset (so it can sit alongside an already-running stack).

    Returns:
        {ok, handle, frontend_url, api_url, sources, verification} — or
        {ok: False, error}.
    """
    from dracor_snap.restore import RestoreError, system_from_manifest

    try:
        result = system_from_manifest(
            source, profile_name=profile, compose_file=compose_file,
            verify=verify, name=name, port_offset=port_offset or 0,
        )
    except RestoreError as err:
        return {"ok": False, "error": str(err)}
    except Exception as err:  # noqa: BLE001
        return {"ok": False, "error": f"{type(err).__name__}: {err}"}

    snap = result["snap"]
    handle = _remember(
        {"name": name, "port_offset": port_offset or 0, "api_url": None}, snap
    )
    replay = result["replay"]
    return {
        "ok": replay["ok"],
        "handle": handle,
        "frontend_url": snap.frontend_url,
        "api_url": snap.api_base_url,
        "sources": replay["sources"],
        "verification": result.get("verification"),
    }


# --------------------------------------------------------------------------
# Static image / manifest reads.
# --------------------------------------------------------------------------


@mcp.tool
def inspect_image(image: str) -> dict:
    """Read the DraCor manifest from a baked image's Docker labels.

    A pure metadata read — no running stack required. The image must exist
    locally.

    Args:
        image: Image ID or tag.

    Returns:
        {ok, manifest} — or {ok: False, error}.
    """
    from dracor_snap.images import get_labels_from_docker_image
    from dracor_snap.manifest import manifest_from_labels

    try:
        labels = get_labels_from_docker_image(image)
    except Exception as err:  # noqa: BLE001
        return {"ok": False, "error": f"{type(err).__name__}: {err}"}
    if not labels:
        return {"ok": False,
                "error": f"no labels found on image {image!r} (does it exist locally?)"}
    return {"ok": True, "manifest": manifest_from_labels(labels)}


@mcp.tool
def get_manifest(name: Optional[str] = None,
                 port_offset: int = 0,
                 api_url: Optional[str] = None) -> dict:
    """Get the provenance manifest of a running stack.

    Describes the live system — services, versions and the corpora tracked by
    the client instance, with their sources.

    Caveat: this server is stateless — a fresh client is built per call — so
    `manifest["corpora"]` reflects only loads done within THIS call and is
    normally empty. To see what is actually loaded, use stack_status. For an
    authoritative, source-complete manifest, bake the stack (bake captures
    provenance from live state) and read it back with inspect_image.

    Args:
        name, port_offset, api_url: Stack handle. Omit to use the most recent.

    Returns:
        {ok, manifest} — or {ok: False, error}.
    """
    stack = _resolve_stack(name, port_offset, api_url)
    try:
        manifest = _snap(stack).get_manifest()
    except Exception as err:  # noqa: BLE001
        return {"ok": False, "error": f"{type(err).__name__}: {err}"}
    return {"ok": True, "manifest": manifest}


# --------------------------------------------------------------------------
# Environment & discovery — no stack required.
# --------------------------------------------------------------------------


@mcp.tool
def diagnose() -> dict:
    """Check the host's Docker environment — run this when a tool fails.

    A read-only health check of the Docker toolchain (CLI, daemon, compose,
    buildx) plus the OS. Needs no running stack. Use it to confirm the host
    is ready before start_stack, or to explain a Docker-ish failure.

    Returns:
        {ok, summary, checks}. Each check is {name, ok, severity, detail,
        hint}; severity is "critical" (a stack cannot run) or "advisory" (only
        degraded — e.g. no buildx means no bake). `ok` is True iff every
        critical check passes.
    """
    from dracor_snap.doctor import diagnose as _diagnose

    return _diagnose()


@mcp.tool
def list_dracor_corpora(status: Optional[str] = None) -> dict:
    """List the corpora in the public DraCor corpus registry.

    The registry is the canonical catalogue of which DraCor corpora exist —
    independent of any running stack. Use it to discover corpus identifiers
    before load_corpus. Each corpus has TWO names: a registry `name` (for
    load_corpus method "native", e.g. "bash") and a GitHub `repo` (for method
    "repo", e.g. "bashdracor") — they often differ, so consult this rather
    than guessing.

    Args:
        status: Optional filter — typically "published", "draft" or
            "proposed". Omit for every registered corpus.

    Returns:
        {ok, count, statuses, corpora} where each corpus is {name, title,
        repo, owner, status, description} — or {ok: False, error}.
    """
    from dracor_snap.registry import CorpusRegistry

    try:
        registry = CorpusRegistry()
        registry.fetch()
    except Exception as err:  # noqa: BLE001
        return {"ok": False, "error": f"{type(err).__name__}: {err}"}

    entries = registry.by_status(status) if status else list(registry)
    corpora = []
    for entry in entries:
        try:
            owner, repo = entry.owner, entry.repo_name
        except ValueError:  # repository URL not parseable
            owner, repo = None, None
        corpora.append({
            "name": entry.name,
            "title": entry.title,
            "repo": repo,
            "owner": owner,
            "status": entry.status,
            "description": entry.description,
        })
    return {
        "ok": True,
        "count": len(corpora),
        "statuses": registry.statuses(),
        "corpora": corpora,
    }


def main() -> None:
    """Console entry point — run the dracor-ops MCP server (stdio transport)."""
    mcp.run()


if __name__ == "__main__":  # pragma: no cover
    main()
