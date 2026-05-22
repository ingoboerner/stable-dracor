"""The DraCor corpus registry — which corpora exist, where, and at what status.

------------------------------------------------------------------------
NOTE — vendored copy.

`CorpusRegistryEntry` and `CorpusRegistry` below are copied from
`dracor_corpus_archeology.dracor_org` in the sibling project
`dracor-corpus-archeology` (~/Projekte/dracor-corpus-archeology). They wrap
the curated `dracor-org/dracor-registry/corpora.json` — the canonical list
of which corpora exist, which repository each lives in, and what status
each has (`published` / `draft` / `proposed`), independent of any running
DraCor API or local stack.

Duplicated here (not imported) for the same reason as `github.py`:
`dracor-corpus-archeology` depends on pandas + matplotlib, which dracor-snap
keeps out of its dependency tree. Two upstream members are deliberately
**omitted** from this copy because they would drag those deps (or a heavier
class) in:

  - `CorpusRegistry.as_df()`         — needs pandas
  - `CorpusRegistry.iter_repositories()` — needs upstream `CorpusRepository`

If `dracor-corpus-archeology` later exposes a lean core, import from it
instead and delete this file.
------------------------------------------------------------------------
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterator, List, Optional, Union
from urllib.parse import urlparse

import requests


@dataclass
class CorpusRegistryEntry:
    """One row of the ``dracor-registry/corpora.json`` registry.

    The registry's authoritative fields are ``name`` (short corpusname,
    e.g. ``"als"``), ``title``, ``repository`` (full GitHub URL), and
    ``status``. ``description`` is free text; ``license`` is sometimes
    a dict with ``{"name": ..., "url": ...}``.
    """

    name: str
    title: str
    repository: str
    status: str
    description: str = ""
    license: Optional[dict] = None

    @property
    def owner(self) -> str:
        """GitHub owner parsed from :attr:`repository`."""
        parts = urlparse(self.repository).path.strip("/").split("/")
        if len(parts) < 1 or not parts[0]:
            raise ValueError(f"Cannot parse owner from {self.repository!r}.")
        return parts[0]

    @property
    def repo_name(self) -> str:
        """GitHub repository name parsed from :attr:`repository`."""
        parts = urlparse(self.repository).path.strip("/").split("/")
        if len(parts) < 2 or not parts[1]:
            raise ValueError(f"Cannot parse repo name from {self.repository!r}.")
        return parts[1]

    def to_repository_kwargs(self) -> dict:
        """Return ``{"owner": ..., "name": ...}`` — repo coordinates."""
        return {"owner": self.owner, "name": self.repo_name}


class CorpusRegistry:
    """The DraCor corpus registry (``dracor-registry/corpora.json``).

    Answers the questions: *which corpora exist*, *which repository does each
    live in*, and *what is each one's status* — without having to consult the
    production API, staging API, or any local stack.

    Parameters
    ----------
    entries:
        Optional pre-loaded list of :class:`CorpusRegistryEntry`. Useful for
        tests, or for replaying a saved snapshot. If omitted, the registry
        is empty until :meth:`fetch` is called.
    url:
        URL to GET the registry from. Defaults to the canonical
        ``main`` branch on GitHub.
    """

    DEFAULT_URL = (
        "https://raw.githubusercontent.com/dracor-org/dracor-registry/"
        "refs/heads/main/corpora.json"
    )

    def __init__(
        self,
        entries: Optional[List[CorpusRegistryEntry]] = None,
        url: str = DEFAULT_URL,
    ):
        self.url = url
        self.entries: List[CorpusRegistryEntry] = list(entries) if entries else []

    # ---------------------------------------------------------------- fetch

    def fetch(self) -> List[CorpusRegistryEntry]:
        """GET the registry URL and populate :attr:`entries`."""
        logging.debug("Fetching corpus registry from %s.", self.url)
        response = requests.get(self.url)
        response.raise_for_status()
        raw = response.json()
        self.entries = [self._from_raw(item) for item in raw]
        logging.debug("Loaded %d registry entries.", len(self.entries))
        return self.entries

    @classmethod
    def from_url(cls, url: str = DEFAULT_URL) -> "CorpusRegistry":
        """Convenience: construct + fetch in one call."""
        registry = cls(url=url)
        registry.fetch()
        return registry

    @staticmethod
    def _from_raw(item: dict) -> CorpusRegistryEntry:
        return CorpusRegistryEntry(
            name=item["name"],
            title=item.get("title", ""),
            repository=item["repository"],
            status=item.get("status", ""),
            description=item.get("description", ""),
            license=item.get("license"),
        )

    # --------------------------------------------------------------- access

    def __len__(self) -> int:
        return len(self.entries)

    def __iter__(self) -> Iterator[CorpusRegistryEntry]:
        return iter(self.entries)

    def by_name(self, name: str) -> Optional[CorpusRegistryEntry]:
        """Find a single entry by its short corpus name (e.g. ``"als"``)."""
        for entry in self.entries:
            if entry.name == name:
                return entry
        return None

    def by_status(self, status: str) -> List[CorpusRegistryEntry]:
        """Return all entries with the given status (``published`` etc.)."""
        return [e for e in self.entries if e.status == status]

    def statuses(self) -> List[str]:
        """Distinct statuses present in the current entries, in order of appearance."""
        seen: List[str] = []
        for entry in self.entries:
            if entry.status not in seen:
                seen.append(entry.status)
        return seen

    def _filter(
        self, status: Optional[Union[str, "Iterator[str]"]]
    ) -> List[CorpusRegistryEntry]:
        if status is None:
            return list(self.entries)
        if isinstance(status, str):
            return self.by_status(status)
        allowed = set(status)
        return [e for e in self.entries if e.status in allowed]

    # ------------------------------------------------------- repo bridges

    def repository_specs(
        self, status: Optional[Union[str, "Iterator[str]"]] = None
    ) -> List[dict]:
        """Return ``{"owner": ..., "name": ...}`` dicts — repo coordinates.

        Filter by status with ``status="published"`` or
        ``status=["published", "draft"]``. Default returns every entry.
        """
        return [e.to_repository_kwargs() for e in self._filter(status)]

    # ----------------------------------------------------------- persistence

    def save(self, path) -> None:
        """Save the entries as JSON (same shape as the source ``corpora.json``)."""
        payload = {
            "url": self.url,
            "entries": [asdict(e) for e in self.entries],
        }
        Path(path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        logging.info("Saved CorpusRegistry snapshot to %s.", path)

    @classmethod
    def load(cls, path) -> "CorpusRegistry":
        """Load a previously saved snapshot."""
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        entries = [CorpusRegistryEntry(**item) for item in data.get("entries", [])]
        registry = cls(entries=entries, url=data.get("url", cls.DEFAULT_URL))
        logging.info("Loaded CorpusRegistry snapshot from %s.", path)
        return registry
