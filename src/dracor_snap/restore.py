"""Restoring a DraCor system from a manifest — the inverse of the bake pipeline.

:mod:`dracor_snap.bake` snapshots a populated stack into a self-describing
image; this module runs that backwards. Given a manifest it spins up a fresh
stack and replays every recorded corpus load, reconstructing the system.
MODERNIZATION.md R13 — the long-unimplemented ``manifest=`` constructor.

Two input paths, one code path
------------------------------
- **from a baked image** — ``restore <image-tag>`` reads the manifest from
  the image's ``org.dracor.manifest`` label.
- **from a manifest file** — ``restore manifest.json`` reads a shared manifest
  with no image present at all: send a colleague the JSON file and they
  rebuild the infrastructure. This is the primary use case.

Both resolve to a manifest dict via :func:`load_manifest`. The stack itself is
always reconstructed from *fresh upstream images* through a bundled stack
profile (:mod:`dracor_snap.profiles`), never from the baked image — so the
replay genuinely re-creates the system from its recorded sources rather than
just re-running a pre-populated snapshot.

Source types
------------
A manifest corpus is an accumulation of *sources* (MODERNIZATION.md §4.4).
:func:`replay_source` dispatches each back to the matching :mod:`corpus`
loader: ``repository`` -> :meth:`DraCorSnap.load_corpus_from_repo` (pinned to
the recorded commit), ``api`` -> :meth:`DraCorSnap.load_corpus_from_api`.
A ``files`` source records only a local directory path — it carries no file
contents and so cannot be reconstructed from a manifest alone; replay fails
loudly for it (the same property that makes a manifest shareable).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from dracor_snap.corpus import CorpusRegistrationError
from dracor_snap.images import get_labels_from_docker_image
from dracor_snap.manifest import manifest_from_labels
from dracor_snap.profiles import ProfileRegistry


class RestoreError(RuntimeError):
    """Raised when a manifest cannot be resolved or a system cannot be rebuilt."""


# ---------------------------------------------------------------------------
# Manifest input — resolve a dict / file / image tag to a manifest dict
# ---------------------------------------------------------------------------


def load_manifest(source) -> dict:
    """Resolve ``source`` to a manifest dict.

    Accepts, transparently:

    - a manifest ``dict`` — returned as-is;
    - a path to a manifest ``.json`` file — parsed (the file-only restore path,
      where a colleague has the manifest but no image);
    - a Docker image tag — its ``org.dracor.manifest`` label is read back.

    Raises:
        RestoreError: if ``source`` is neither a manifest file nor a labelled
            image, or the file/labels carry no manifest.
    """
    if isinstance(source, dict):
        return source

    text = str(source)
    path = Path(text)
    if path.is_file():
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RestoreError(f"could not read a manifest from {text!r}: {exc}") from exc
        if not isinstance(manifest, dict):
            raise RestoreError(f"{text!r} does not contain a manifest object")
        return manifest

    # Not a file on disk — treat it as a Docker image tag and read its labels.
    try:
        labels = get_labels_from_docker_image(text)
    except (json.JSONDecodeError, ValueError):
        labels = None
    if not labels:
        raise RestoreError(
            f"{text!r} is neither a manifest file nor a labelled Docker image — "
            "pass a manifest .json path or a baked image tag"
        )
    manifest = manifest_from_labels(labels)
    if not manifest.get("corpora") and not manifest.get("version"):
        raise RestoreError(f"image {text!r} carries no DraCor manifest labels")
    return manifest


# ---------------------------------------------------------------------------
# Compose resolution — pick a fresh upstream stack
# ---------------------------------------------------------------------------


def _select_profile_name(manifest: dict, registry: ProfileRegistry) -> str:
    """Pick the bundled profile whose api image matches the manifest's base image.

    The manifest records the *upstream* image the snapshot was built on
    (``services.api.base-image``); the matching profile reproduces that empty
    stack. Falls back to ``latest`` when nothing matches.
    """
    available = registry.list()
    if not available:
        raise RestoreError("no stack profiles are bundled — pass --compose-file")

    # A baked image's manifest records the upstream image as `base-image`; a
    # live manifest (from get_manifest()) records only `image` — which, before
    # a bake, *is* the upstream image. Either pins the right profile.
    api = manifest.get("services", {}).get("api") or {}
    base_image = api.get("base-image") or api.get("image")
    if base_image:
        for name in available:
            try:
                profile = registry.load(name)
            except Exception:  # noqa: BLE001 — a malformed profile must not abort selection
                continue
            api = profile.get("services", {}).get("api") or {}
            if api.get("image") == base_image:
                logging.info("restore: profile %r matches manifest api image %s", name, base_image)
                return name
        logging.warning(
            "restore: no bundled profile matches the manifest api image %s — falling "
            "back to 'latest' (override with --profile / --compose-file)",
            base_image,
        )
    return "latest" if "latest" in available else available[0]


def resolve_compose(
    manifest: dict,
    *,
    profile_name: str | None = None,
    compose_file: str | None = None,
    registry: ProfileRegistry | None = None,
) -> Path:
    """Resolve which compose file the restored stack should run.

    Precedence: an explicit ``compose_file``; then an explicit ``profile_name``;
    then a profile auto-selected from the manifest's api base-image.
    """
    if compose_file is not None:
        return Path(compose_file)
    registry = registry or ProfileRegistry()
    name = profile_name or _select_profile_name(manifest, registry)
    return registry.resolve_path(name)


# ---------------------------------------------------------------------------
# Source replay
# ---------------------------------------------------------------------------


def _parse_github_url(url: str) -> tuple[str, str]:
    """Extract ``(owner, repo)`` from a ``https://github.com/owner/repo`` URL."""
    parts = url.rstrip("/").split("/")
    if len(parts) < 2 or not parts[-1] or not parts[-2]:
        raise RestoreError(f"cannot parse a GitHub owner/repo from {url!r}")
    return parts[-2], parts[-1]


def _filter_ids(source: dict, key: str) -> list[str] | None:
    """Unwrap a manifest filter (``{"type": "slug", "ids": [...]}``) to a slug list."""
    flt = source.get(key)
    if isinstance(flt, dict):
        ids = flt.get("ids")
    elif isinstance(flt, list):
        ids = flt
    else:
        return None
    return list(ids) if ids else None


def replay_source(snap, corpus_name: str, source: dict, *, create: bool) -> bool:
    """Replay one manifest source back into the running stack.

    Dispatches on ``source["type"]`` to the matching :class:`DraCorSnap`
    loader. ``create`` is True for a corpus's first source (creates it) and
    False for every later one (appends — the mix-and-match path).

    Returns:
        True if every selected play loaded without error.

    Raises:
        RestoreError: for a ``files`` source (not reconstructible from a
            manifest), an unknown source type, or a missing locator field.
    """
    stype = source.get("type")
    exclude = _filter_ids(source, "exclude")
    include = _filter_ids(source, "include")
    as_name = corpus_name if create else None
    into = None if create else corpus_name

    if stype == "repository":
        url = source.get("url")
        if not url:
            raise RestoreError(
                f"corpus {corpus_name!r}: repository source has no 'url' — cannot locate the repo"
            )
        owner, repo = _parse_github_url(url)
        commit = source.get("commit")
        logging.info(
            "restore: replaying %s from %s/%s%s",
            corpus_name, owner, repo, f" @ {commit[:8]}" if commit else "",
        )
        return snap.load_corpus_from_repo(
            repo=repo,
            owner=owner,
            as_name=as_name,
            into=into,
            commit=commit,
            branch=source.get("branch") or "main",
            exclude=exclude,
            include=include,
        )

    if stype == "api":
        src_corpus = source.get("corpusname")
        if not src_corpus:
            raise RestoreError(
                f"corpus {corpus_name!r}: api source has no 'corpusname' — "
                "cannot locate the source corpus"
            )
        logging.info(
            "restore: replaying %s from API %s/%s",
            corpus_name, source.get("url") or "dracor.org", src_corpus,
        )
        return snap.load_corpus_from_api(
            source_corpus=src_corpus,
            source_api_url=source.get("url"),
            as_name=as_name,
            into=into,
            exclude=exclude,
            include=include,
        )

    if stype == "files":
        path = source.get("path", "?")
        raise RestoreError(
            f"corpus {corpus_name!r}: source at {path!r} is a local directory "
            "('files' type) — file-sourced corpora cannot be reconstructed from a "
            "manifest alone (it carries no file contents). Re-run 'load-from-dir' "
            "against the original files."
        )

    raise RestoreError(f"corpus {corpus_name!r}: unknown source type {stype!r}")


def replay_corpora(snap, manifest: dict) -> dict:
    """Replay every corpus source in ``manifest`` into the running stack.

    For each corpus the first source creates it and the rest append, so a
    multi-source corpus is reassembled the way it was originally built. One
    source failing is recorded, not fatal.

    Returns:
        A report dict: ``sources`` (per-source outcomes), ``errors``, ``ok``.
    """
    report: dict = {"sources": [], "errors": [], "ok": True}
    for cname, corpus in manifest.get("corpora", {}).items():
        sources = corpus.get("sources", {})
        if not sources:
            msg = f"corpus {cname!r}: manifest records no sources — cannot replay"
            logging.warning("restore: %s", msg)
            report["errors"].append(msg)
            report["ok"] = False
            continue
        for index, (skey, source) in enumerate(sources.items()):
            entry: dict = {"corpus": cname, "source": skey, "type": source.get("type")}
            try:
                entry["ok"] = replay_source(snap, cname, source, create=index == 0)
            except (RestoreError, CorpusRegistrationError) as exc:
                entry["ok"] = False
                entry["error"] = str(exc)
                report["errors"].append(f"{cname}/{skey}: {exc}")
            if not entry["ok"]:
                report["ok"] = False
            report["sources"].append(entry)
    return report


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def verify_restored(snap, manifest: dict) -> dict:
    """Check the restored stack against the manifest it was rebuilt from.

    Compares the corpus set and per-corpus play counts (a hard check), and the
    recorded repository commit SHAs (informational — the client-side loaders
    push plays one by one and may not repopulate ``git.xml``).

    Returns:
        A report dict: ``missing`` / ``extra`` corpora, ``play_counts``,
        ``commit_checks``, and ``ok`` (False on a missing corpus or count
        mismatch; commit drift does not flip it).
    """
    expected = manifest.get("corpora", {})
    report: dict = {"missing": [], "extra": [], "play_counts": {}, "commit_checks": [], "ok": True}

    try:
        live = {c.get("name"): c for c in snap.list_corpora()}
    except Exception as exc:  # noqa: BLE001 — verification must not crash a restore
        return {"error": f"could not list corpora: {exc}", "ok": False}

    expected_names = set(expected)
    live_names = set(live)
    report["missing"] = sorted(expected_names - live_names)
    report["extra"] = sorted(live_names - expected_names)
    if report["missing"]:
        report["ok"] = False

    # Play counts — from the metrics-augmented corpora listing (best-effort).
    metrics: dict = {}
    try:
        for item in snap._api.get(method="corpora?include=metrics"):
            corpus_metrics = item.get("metrics") or {}
            if "plays" in corpus_metrics:
                metrics[item["name"]] = corpus_metrics["plays"]
    except Exception as exc:  # noqa: BLE001
        logging.debug("restore verify: corpus metrics unavailable — %s", exc)

    for cname, corpus in expected.items():
        want = corpus.get("num-of-plays", corpus.get("num_of_plays"))
        if want is None or cname not in metrics:
            continue
        got = metrics[cname]
        match = int(want) == int(got)
        report["play_counts"][cname] = {"expected": int(want), "actual": int(got), "match": match}
        if not match:
            report["ok"] = False

    # Commit SHAs — repository sources only, informational.
    for cname, corpus in expected.items():
        repo_commits = [
            (skey, src.get("commit"))
            for skey, src in corpus.get("sources", {}).items()
            if src.get("type") == "repository" and src.get("commit")
        ]
        if not repo_commits or cname not in live_names:
            continue
        try:
            actual = snap._api.get(corpusname=cname).get("commit")
        except Exception:  # noqa: BLE001
            actual = None
        for skey, expected_commit in repo_commits:
            report["commit_checks"].append({
                "corpus": cname,
                "source": skey,
                "expected": expected_commit,
                "actual": actual,
                "match": actual == expected_commit,
            })

    return report


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def restore_system(
    snap,
    manifest_source,
    *,
    profile_name: str | None = None,
    compose_file: str | None = None,
    verify: bool = True,
) -> dict:
    """Rebuild a system onto an existing :class:`DraCorSnap` instance.

    Resolves the manifest, spins up a fresh stack, replays every corpus
    source, and (optionally) verifies the result. The caller-supplied ``snap``
    is the one driven — :func:`system_from_manifest` is the convenience
    wrapper that constructs one for you.

    Returns:
        A report dict: ``manifest``, ``compose``, ``replay``, ``snap`` and —
        when ``verify`` — ``verification``.
    """
    manifest = load_manifest(manifest_source)
    compose = resolve_compose(manifest, profile_name=profile_name, compose_file=compose_file)

    logging.info("restore: spinning up a fresh stack from %s", compose)
    if not snap.run(compose_file=str(compose)):
        raise RestoreError(
            f"the stack started from {compose} did not become reachable — "
            "check `docker ps`, then `dracor-snap status`"
        )

    replay = replay_corpora(snap, manifest)
    report: dict = {"manifest": manifest, "compose": str(compose), "replay": replay, "snap": snap}
    if verify:
        report["verification"] = verify_restored(snap, manifest)
    return report


def system_from_manifest(
    manifest_source,
    *,
    profile_name: str | None = None,
    compose_file: str | None = None,
    verify: bool = True,
    name: str | None = None,
    port_offset: int = 0,
) -> dict:
    """Rebuild a DraCor system from a manifest — the public R13 entry point.

    Constructs a :class:`DraCorSnap`, then delegates to :func:`restore_system`.
    ``manifest_source`` may be a manifest dict, a manifest ``.json`` path, or a
    baked image tag (see :func:`load_manifest`).

    Args:
        name: docker-compose project name for the restored stack. Defaults to
            the manifest's system name. Set it — together with ``port_offset``
            — to restore alongside an already-running stack.
        port_offset: shift every host port of the restored stack by this much.
    """
    from dracor_snap import DraCorSnap  # lazy — avoids an import cycle

    manifest = load_manifest(manifest_source)
    system = manifest.get("system", {})
    snap = DraCorSnap(
        name=name or system.get("name"),
        description=system.get("description"),
        port_offset=port_offset,
    )
    return restore_system(
        snap,
        manifest,
        profile_name=profile_name,
        compose_file=compose_file,
        verify=verify,
    )
