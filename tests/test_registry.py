"""Tests for dracor_snap.registry (vendored from dracor-corpus-archeology)."""

import pytest
import responses

from dracor_snap.registry import CorpusRegistry, CorpusRegistryEntry


def _entry(name: str, status: str = "published") -> CorpusRegistryEntry:
    return CorpusRegistryEntry(
        name=name,
        title=f"{name} title",
        repository=f"https://github.com/dracor-org/{name}dracor",
        status=status,
    )


def test_entry_parses_owner_and_repo_name() -> None:
    e = _entry("ger")
    assert e.owner == "dracor-org"
    assert e.repo_name == "gerdracor"


def test_entry_to_repository_kwargs() -> None:
    assert _entry("ger").to_repository_kwargs() == {"owner": "dracor-org", "name": "gerdracor"}


def test_registry_by_name() -> None:
    reg = CorpusRegistry(entries=[_entry("ger"), _entry("rus")])
    assert reg.by_name("rus").repo_name == "rusdracor"
    assert reg.by_name("nope") is None


def test_registry_by_status_and_statuses() -> None:
    reg = CorpusRegistry(
        entries=[_entry("ger", "published"), _entry("xyz", "draft"), _entry("rus", "published")]
    )
    assert {e.name for e in reg.by_status("published")} == {"ger", "rus"}
    assert reg.statuses() == ["published", "draft"]


def test_registry_repository_specs_filtered() -> None:
    reg = CorpusRegistry(entries=[_entry("ger", "published"), _entry("xyz", "draft")])
    specs = reg.repository_specs(status="published")
    assert specs == [{"owner": "dracor-org", "name": "gerdracor"}]


def test_registry_len_and_iter() -> None:
    reg = CorpusRegistry(entries=[_entry("ger"), _entry("rus")])
    assert len(reg) == 2
    assert [e.name for e in reg] == ["ger", "rus"]


@responses.activate
def test_registry_fetch() -> None:
    responses.add(
        method="GET",
        url=CorpusRegistry.DEFAULT_URL,
        json=[
            {
                "name": "ger",
                "title": "German Drama Corpus",
                "repository": "https://github.com/dracor-org/gerdracor",
                "status": "published",
            }
        ],
        status=200,
    )
    reg = CorpusRegistry()
    reg.fetch()
    assert len(reg) == 1
    assert reg.by_name("ger").title == "German Drama Corpus"


def test_registry_save_load_roundtrip(tmp_path) -> None:
    reg = CorpusRegistry(entries=[_entry("ger"), _entry("rus")])
    path = tmp_path / "registry.json"
    reg.save(path)
    loaded = CorpusRegistry.load(path)
    assert [e.name for e in loaded] == ["ger", "rus"]
