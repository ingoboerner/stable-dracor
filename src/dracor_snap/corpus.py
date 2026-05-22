"""Corpus loading — getting corpora into a running DraCor stack.

Two kinds of loader:

- :func:`load_corpus_native` — the DraCor-native way. Register ``corpus.xml``,
  then let the API's *own* loader fetch and ingest the repository. Whole
  corpus, current ``HEAD``, single source. Backs ``dracor-snap load``.

- :func:`load_corpus_from_repo`, :func:`load_corpus_from_api`,
  :func:`load_corpus_from_files` — **client-side** loaders. They fetch TEI
  files themselves and push them play by play. Slower, but they support
  commit-pinning and play-level filtering, and — crucially — they can add
  plays into an *existing* corpus.

Mix-and-match + provenance
--------------------------
A corpus is an accumulation of *sources*. Each client-side loader call
contributes one source: a repo at a commit (with a filter), a slice of a
live API, or a local directory. Build a mixed corpus by calling the loaders
repeatedly against the same target, and :func:`merge_source` records every
source separately under ``corpora.<name>.sources`` so the manifest is an
honest record of where each play came from (MODERNIZATION.md §4.4).

The functions take their collaborators (a :class:`DraCorApi`, a
:class:`GitHubClient`) as explicit arguments — no hidden state — and return
a result dict; the thin ``DraCorSnap`` methods merge that into the snap's
corpora tracking via :func:`merge_source`.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

import requests

from dracor_snap.api import DraCorApi, api_get
from dracor_snap.github import GitHubClient, latest_commit_hash, list_plays_in_repo

RAW_BASE = "https://raw.githubusercontent.com"
TEI_NS = {"tei": "http://www.tei-c.org/ns/1.0"}
DEFAULT_SOURCE_API = "https://dracor.org/api/v1/"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _raw_url(owner: str, repo: str, ref: str, path: str) -> str:
    """Build a raw.githubusercontent.com URL for a file at a ref (commit/branch)."""
    return f"{RAW_BASE}/{owner}/{repo}/{ref}/{path}"


def _slug(filename: str) -> str:
    """Play slug = filename without the .xml extension."""
    return filename[:-4] if filename.endswith(".xml") else filename


def parse_corpus_metadata(corpus_xml_text: str) -> dict:
    """Extract ``{name, title, description}`` from a ``corpus.xml`` document.

    Returns whatever fields are present; missing fields are simply omitted.
    """
    root = ET.fromstring(corpus_xml_text)
    meta: dict = {}

    title = root.find("tei:teiHeader/tei:fileDesc/tei:titleStmt/tei:title", TEI_NS)
    if title is not None and title.text:
        meta["title"] = title.text

    name = root.find(
        "tei:teiHeader/tei:fileDesc/tei:publicationStmt/tei:idno[@type='URI']", TEI_NS
    )
    if name is not None and name.text:
        meta["name"] = name.text

    desc_parts = root.findall("tei:teiHeader/tei:encodingDesc/tei:projectDesc/tei:p", TEI_NS)
    if desc_parts:
        meta["description"] = "".join(p.text or "" for p in desc_parts)

    return meta


def apply_play_filter(
    plays: list[str],
    exclude: list[str] | None = None,
    include: list[str] | None = None,
) -> list[str]:
    """Filter play identifiers by slug.

    ``include`` wins if given (keep only those slugs); otherwise ``exclude``
    drops the listed slugs. Passing both raises ``ValueError``. Comparison is
    on the slug (identifier without a ``.xml`` extension), so callers may
    pass either filenames or bare play names.
    """
    if include is not None and exclude is not None:
        raise ValueError("Pass either include or exclude, not both.")
    if include is not None:
        keep = {_slug(i) for i in include}
        return [p for p in plays if _slug(p) in keep]
    if exclude is not None:
        drop = {_slug(e) for e in exclude}
        return [p for p in plays if _slug(p) not in drop]
    return list(plays)


def merge_source(corpora: dict, corpusname: str, source_key: str, source: dict) -> str:
    """Record one source under ``corpora[corpusname]["sources"]`` — never overwrite.

    Creates the corpus entry if absent. If ``source_key`` is already taken
    (e.g. the same repo loaded twice), a numeric suffix is appended so both
    sources are kept. Recomputes the corpus-level ``num-of-plays`` total.

    Returns the actual key used.
    """
    entry = corpora.setdefault(
        corpusname,
        {"corpusname": corpusname, "timestamp": datetime.now().isoformat(), "sources": {}},
    )
    entry.setdefault("sources", {})

    key = source_key
    suffix = 2
    while key in entry["sources"]:
        key = f"{source_key}-{suffix}"
        suffix += 1
    entry["sources"][key] = source

    entry["num_of_plays"] = sum(
        s.get("num_of_plays", 0) for s in entry["sources"].values()
    )
    return key


# ---------------------------------------------------------------------------
# Native loader
# ---------------------------------------------------------------------------


def load_corpus_native(
    api: DraCorApi,
    name: str,
    owner: str,
    repo: str,
    branch: str = "main",
) -> dict:
    """Load a corpus the DraCor-native way: register ``corpus.xml`` + trigger.

    The API's own loader fetches the repo tarball, ingests the TEI, computes
    metrics and records the source commit SHA in ``git.xml``. Whole corpus,
    current HEAD — no filtering, no commit pinning, single source.

    Returns a provenance dict; ``loaded`` reports whether the trigger was
    accepted (the load itself runs asynchronously on the API side).
    """
    corpus_xml_url = _raw_url(owner, repo, branch, "corpus.xml")
    logging.info("Fetching corpus.xml from %s", corpus_xml_url)
    resp = requests.get(corpus_xml_url)
    resp.raise_for_status()

    logging.info("Registering corpus %r ...", name)
    api.post(
        resp.text,
        method="corpora",
        headers={"Content-Type": "application/xml"},
        payload_format="xml",
    )

    logging.info("Triggering native load of corpus %r ...", name)
    status = api.post({"load": True}, corpusname=name)
    ok = status in (200, 202)
    if ok:
        logging.info("Load of %r triggered (API status %s).", name, status)
    else:
        logging.warning("Triggering load of %r returned status %s.", name, status)

    return {
        "corpusname": name,
        "source_key": repo,
        "source": {
            "type": "repository",
            "url": f"https://github.com/{owner}/{repo}",
            "branch": branch,
        },
        "loaded": ok,
    }


# ---------------------------------------------------------------------------
# Client-side loaders — each contributes one tracked source
# ---------------------------------------------------------------------------


def _ensure_corpus(api: DraCorApi, metadata: dict, create: bool) -> None:
    """POST corpus metadata to create the corpus, unless appending."""
    if not create:
        return
    status = api.post(metadata, method="corpora")
    if status not in (200, 201):
        logging.warning("Creating corpus %r returned status %s.", metadata.get("name"), status)


def _push_play(api: DraCorApi, corpus_name: str, play: str, tei_text: str) -> bool:
    """PUT one play's TEI into the corpus. Returns True on success."""
    status = api.put(
        tei_text,
        corpusname=corpus_name,
        playname=play,
        method="tei",
        headers={"Content-Type": "application/xml"},
    )
    if status in (200, 201):
        return True
    logging.warning("PUT %s/%s returned status %s.", corpus_name, play, status)
    return False


def load_corpus_from_repo(
    api: DraCorApi,
    github: GitHubClient,
    owner: str,
    repo: str,
    *,
    corpus_name: str | None = None,
    create: bool = True,
    commit: str | None = None,
    branch: str = "main",
    exclude: list[str] | None = None,
    include: list[str] | None = None,
    data_folder: str = "tei",
    corpus_metadata: dict | None = None,
) -> dict:
    """Load a corpus by walking a GitHub repo client-side.

    Args:
        api: HTTP client for the local DraCor API.
        github: GitHub client (used to enumerate the repo tree).
        owner: GitHub repository owner.
        repo: GitHub repository name (e.g. ``"gerdracor"``).
        corpus_name: Target corpus. With ``create`` and ``None`` it is taken
            from ``corpus.xml``; when appending it is required.
        create: Create the corpus (True) or append to an existing one (False).
        commit: Commit SHA to pin. Defaults to the repo's latest commit.
        branch: Branch label recorded in provenance. Defaults to ``"main"``.
        exclude / include: Play-slug filters (mutually exclusive).
        data_folder: Repo folder holding the TEI files. Defaults to ``"tei"``.
        corpus_metadata: Metadata overriding fields from ``corpus.xml``.

    Returns:
        ``{corpusname, source_key, source, errors}`` — the caller merges the
        source into its corpora tracking via :func:`merge_source`.
    """
    if include is not None and exclude is not None:
        raise ValueError("Pass either include or exclude, not both.")
    if not create and corpus_name is None:
        raise ValueError("Appending requires an explicit corpus_name.")

    # 1. Resolve the commit.
    if commit is None:
        commit = latest_commit_hash(github, repo, owner)
        logging.info("Using latest commit of %s/%s: %s", owner, repo, commit)

    # 2. Fetch + parse corpus.xml at the commit (best-effort, for metadata + name).
    metadata: dict = {}
    try:
        cx = requests.get(_raw_url(owner, repo, commit, "corpus.xml"))
        if cx.status_code == 200:
            metadata = parse_corpus_metadata(cx.text)
    except (requests.RequestException, ET.ParseError) as exc:
        logging.warning("Could not read corpus.xml: %s", exc)
    if corpus_metadata:
        metadata.update(corpus_metadata)
    if corpus_name:
        metadata["name"] = corpus_name
    metadata.setdefault("name", repo)
    metadata.setdefault("title", f"Corpus from {owner}/{repo}")
    target = metadata["name"]

    # 3. List TEI files at the commit.
    filenames = list_plays_in_repo(
        github,
        commit=commit,
        repository_name=repo,
        repository_owner=owner,
        repository_data_folder=data_folder,
    )
    logging.info("Repo %s/%s has %d TEI files at %s.", owner, repo, len(filenames), commit[:8])

    # 4. Filter.
    selected = apply_play_filter(filenames, exclude=exclude, include=include)
    logging.info("Loading %d of %d plays after filtering.", len(selected), len(filenames))

    # 5. Create the corpus (skipped when appending).
    _ensure_corpus(api, metadata, create)

    # 6. Fetch + push each selected file.
    loaded: list[str] = []
    errors: list[str] = []
    for filename in selected:
        play = _slug(filename)
        try:
            tei = requests.get(_raw_url(owner, repo, commit, f"{data_folder}/{filename}"))
            tei.raise_for_status()
        except requests.RequestException as exc:
            logging.warning("Could not fetch %s: %s", filename, exc)
            errors.append(filename)
            continue
        (loaded if _push_play(api, target, play, tei.text) else errors).append(play)

    # 7. Source provenance.
    source: dict = {
        "type": "repository",
        "url": f"https://github.com/{owner}/{repo}",
        "commit": commit,
        "branch": branch,
        "num_of_plays": len(loaded),
        "timestamp": datetime.now().isoformat(),
    }
    if exclude:
        source["exclude"] = {"type": "slug", "ids": list(exclude)}
    if include:
        source["include"] = {"type": "slug", "ids": list(include)}

    logging.info("Loaded %d plays into %r (%d errors).", len(loaded), target, len(errors))
    return {"corpusname": target, "source_key": repo, "source": source, "errors": errors}


def load_corpus_from_api(
    api: DraCorApi,
    source_corpus: str,
    *,
    source_api_url: str | None = None,
    corpus_name: str | None = None,
    create: bool = True,
    exclude: list[str] | None = None,
    include: list[str] | None = None,
) -> dict:
    """Load a corpus by copying plays from another running DraCor API.

    Args:
        api: HTTP client for the *local* DraCor API.
        source_corpus: Corpus name on the source instance.
        source_api_url: Source DraCor API base URL. Defaults to dracor.org.
        corpus_name: Target corpus. With ``create`` and ``None`` it defaults
            to ``source_corpus``; when appending it is required.
        create: Create the corpus (True) or append to an existing one (False).
        exclude / include: Play-slug filters (mutually exclusive).

    Returns:
        ``{corpusname, source_key, source, errors}``.
    """
    if include is not None and exclude is not None:
        raise ValueError("Pass either include or exclude, not both.")
    if not create and corpus_name is None:
        raise ValueError("Appending requires an explicit corpus_name.")

    source_api_url = source_api_url or DEFAULT_SOURCE_API
    target = corpus_name or source_corpus

    # 1. Fetch the source corpus listing.
    listing = api_get(api_base_url=source_api_url, corpusname=source_corpus)
    plays = [p["name"] for p in listing.get("plays", [])]

    # 2. Filter.
    selected = apply_play_filter(plays, exclude=exclude, include=include)
    logging.info("Loading %d of %d plays from %s/%s.", len(selected), len(plays), source_api_url, source_corpus)

    # 3. Create the corpus (skipped when appending).
    metadata = {
        "name": target,
        "title": listing.get("title", target),
        "description": listing.get("description", ""),
    }
    _ensure_corpus(api, metadata, create)

    # 4. Fetch each play's TEI from the source and push it locally.
    loaded: list[str] = []
    errors: list[str] = []
    for play in selected:
        try:
            tei = api_get(
                api_base_url=source_api_url,
                corpusname=source_corpus,
                playname=play,
                method="tei",
            )
            tei_text = tei.decode("utf-8") if isinstance(tei, bytes) else tei
        except Exception as exc:  # noqa: BLE001 — api_get raises AssertionError on non-200
            logging.warning("Could not fetch play %s: %s", play, exc)
            errors.append(play)
            continue
        (loaded if _push_play(api, target, play, tei_text) else errors).append(play)

    source: dict = {
        "type": "api",
        "url": source_api_url,
        "corpusname": source_corpus,
        "num_of_plays": len(loaded),
        "timestamp": datetime.now().isoformat(),
    }
    if exclude:
        source["exclude"] = {"type": "slug", "ids": list(exclude)}
    if include:
        source["include"] = {"type": "slug", "ids": list(include)}

    logging.info("Loaded %d plays into %r (%d errors).", len(loaded), target, len(errors))
    return {
        "corpusname": target,
        "source_key": source_corpus,
        "source": source,
        "errors": errors,
    }


def load_corpus_from_files(
    api: DraCorApi,
    directory: str,
    corpus_name: str,
    *,
    create: bool = True,
    corpus_metadata: dict | None = None,
) -> dict:
    """Load a corpus from a local directory of TEI files.

    Args:
        api: HTTP client for the local DraCor API.
        directory: Path to a directory of ``.xml`` TEI files.
        corpus_name: Target corpus (always required — no metadata to derive from).
        create: Create the corpus (True) or append to an existing one (False).
        corpus_metadata: Optional metadata for the created corpus.

    Returns:
        ``{corpusname, source_key, source, errors}``.
    """
    directory_path = Path(directory)
    if not directory_path.is_dir():
        raise ValueError(f"{directory!r} is not a directory")

    filenames = sorted(f for f in os.listdir(directory_path) if f.endswith(".xml"))

    metadata = {"name": corpus_name, "title": corpus_name}
    if corpus_metadata:
        metadata.update(corpus_metadata)
        metadata["name"] = corpus_name
    _ensure_corpus(api, metadata, create)

    loaded: list[str] = []
    errors: list[str] = []
    for filename in filenames:
        play = _slug(filename)
        tei_text = (directory_path / filename).read_text(encoding="utf-8")
        (loaded if _push_play(api, corpus_name, play, tei_text) else errors).append(play)

    source = {
        "type": "files",
        "path": str(directory_path),
        "num_of_plays": len(loaded),
        "timestamp": datetime.now().isoformat(),
    }
    logging.info("Loaded %d plays into %r (%d errors).", len(loaded), corpus_name, len(errors))
    return {
        "corpusname": corpus_name,
        "source_key": directory_path.name or "files",
        "source": source,
        "errors": errors,
    }
