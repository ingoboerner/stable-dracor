"""Tests for the manifest <-> Docker-label round-trip (dracor_snap.manifest).

Pure functions — no mocks. The sample labels mirror a real baked image's
`org.dracor.manifest.*` label set (a `multi` corpus with three
repository sources, one carrying an `exclude` filter).
"""

import json

import pytest

from dracor_snap.manifest import (
    format_labels_for_docker_commit,
    labels_to_manifest,
    manifest_from_labels,
    manifest_to_labels,
)


SAMPLE_LABELS = {
    "org.dracor.manifest.version": "v1",
    "org.dracor.manifest.system.id": "2e14f86b-bd8a-4d00-afe4-081b41fdabd1",
    "org.dracor.manifest.system.name": "my-stable-dracor",
    "org.dracor.manifest.corpora": "multi",
    "org.dracor.manifest.corpora.multi.corpusname": "multi",
    "org.dracor.manifest.corpora.multi.num-of-plays": "29",
    "org.dracor.manifest.corpora.multi.sources": "tatdracor,bashdracor",
    "org.dracor.manifest.corpora.multi.sources.tatdracor.type": "repository",
    "org.dracor.manifest.corpora.multi.sources.tatdracor.commit": "5c71364f",
    "org.dracor.manifest.corpora.multi.sources.tatdracor.url": "https://github.com/dracor-org/tatdracor",
    "org.dracor.manifest.corpora.multi.sources.bashdracor.type": "repository",
    "org.dracor.manifest.corpora.multi.sources.bashdracor.commit": "c16b58ef",
    "org.dracor.manifest.corpora.multi.sources.bashdracor.exclude.type": "slug",
    "org.dracor.manifest.corpora.multi.sources.bashdracor.exclude.ids": "karim-tashlama-utty,khudayberdin-aq-bilettar",
    "org.dracor.manifest.services": "api,frontend",
    "org.dracor.manifest.services.api.base-image": "dracor/dracor-api:v0.90.1-local",
    "org.dracor.manifest.services.api.image": "dracor/stable-dracor:test",
    "org.dracor.manifest.services.frontend.image": "dracor/dracor-frontend:v1.6.0",
}


def test_labels_to_manifest_top_level() -> None:
    m = labels_to_manifest(SAMPLE_LABELS)
    assert m["version"] == "v1"
    assert m["system"]["id"] == "2e14f86b-bd8a-4d00-afe4-081b41fdabd1"
    assert m["system"]["name"] == "my-stable-dracor"


def test_labels_to_manifest_corpora_and_sources() -> None:
    m = labels_to_manifest(SAMPLE_LABELS)
    multi = m["corpora"]["multi"]
    assert multi["corpusname"] == "multi"
    assert multi["num_of_plays"] == "29"
    assert set(multi["sources"]) == {"tatdracor", "bashdracor"}
    assert multi["sources"]["tatdracor"]["commit"] == "5c71364f"


def test_labels_to_manifest_parses_exclude_ids_as_list() -> None:
    m = labels_to_manifest(SAMPLE_LABELS)
    exclude = m["corpora"]["multi"]["sources"]["bashdracor"]["exclude"]
    assert exclude["type"] == "slug"
    assert exclude["ids"] == ["karim-tashlama-utty", "khudayberdin-aq-bilettar"]


def test_labels_to_manifest_services() -> None:
    m = labels_to_manifest(SAMPLE_LABELS)
    assert set(m["services"]) == {"api", "frontend"}
    assert m["services"]["api"]["base-image"] == "dracor/dracor-api:v0.90.1-local"


def test_manifest_to_labels_basic() -> None:
    manifest = {
        "version": "v1",
        "system": {"id": "abc-123", "name": "snap-x"},
        "services": {"api": {"image": "dracor/api:1.3.0", "version": "1.3.0"}},
        "corpora": {
            "ger": {
                "corpusname": "ger",
                "num_of_plays": 12,
                "sources": {
                    "gerdracor": {
                        "type": "repository",
                        "url": "https://github.com/dracor-org/gerdracor",
                        "commit": "deadbeef",
                    }
                },
            }
        },
    }
    labels = manifest_to_labels(manifest, service="api")
    assert labels["org.dracor.manifest.version"] == "v1"
    assert labels["org.dracor.manifest.system.id"] == "abc-123"
    assert labels["org.dracor.manifest.corpora"] == "ger"
    assert labels["org.dracor.manifest.corpora.ger.num-of-plays"] == "12"
    assert labels["org.dracor.manifest.corpora.ger.sources.gerdracor.commit"] == "deadbeef"


def test_manifest_to_labels_records_base_image() -> None:
    manifest = {
        "version": "v1",
        "system": {"id": "abc"},
        "services": {"api": {}},
        "corpora": {},
    }
    labels = manifest_to_labels(
        manifest, service="api", this_image="me/snap:v1", base_image="dracor/api:1.3.0"
    )
    assert labels["org.dracor.manifest.services.api.base-image"] == "dracor/api:1.3.0"
    assert labels["org.dracor.manifest.services.api.image"] == "me/snap:v1"


def test_manifest_to_labels_exclude_filter_roundtrips() -> None:
    """An exclude filter survives labels_to_manifest(manifest_to_labels(...))."""
    manifest = {
        "version": "v1",
        "system": {"id": "abc"},
        "services": {"api": {}},
        "corpora": {
            "multi": {
                "corpusname": "multi",
                "sources": {
                    "bashdracor": {
                        "type": "repository",
                        "exclude": {"type": "slug", "ids": ["play-a", "play-b"]},
                    }
                },
            }
        },
    }
    labels = manifest_to_labels(manifest, service="api")
    back = labels_to_manifest(labels)
    exclude = back["corpora"]["multi"]["sources"]["bashdracor"]["exclude"]
    assert exclude == {"type": "slug", "ids": ["play-a", "play-b"]}


def test_format_labels_for_docker_commit() -> None:
    s = format_labels_for_docker_commit({"a": "1", "b": "two words"})
    assert s == 'LABEL a="1" b="two words"'


# --- manifest_from_labels (the read-back entry point) ----------------------


def test_manifest_from_labels_prefers_json_label() -> None:
    """A modern bake carries the whole manifest as one JSON label."""
    full = {"version": "v1", "system": {"id": "abc"}, "services": {}, "corpora": {}}
    labels = {
        "org.dracor.manifest": json.dumps(full),
        # indexed labels also present — the JSON label must win
        "org.dracor.manifest.version": "SHOULD-BE-IGNORED",
    }
    assert manifest_from_labels(labels) == full


def test_manifest_from_labels_falls_back_to_indexed() -> None:
    """No JSON label -> parse the indexed org.dracor.manifest.* labels."""
    manifest = manifest_from_labels(SAMPLE_LABELS)
    assert manifest["version"] == "v1"
    assert manifest["corpora"]["multi"]["corpusname"] == "multi"
