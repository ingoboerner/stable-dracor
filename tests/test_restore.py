"""Tests for the restore pipeline (dracor_snap.restore).

The inverse of bake: a manifest is resolved, the recorded corpus sources are
replayed, and the result is verified. The DraCorSnap loaders are faked, so
these exercise the dispatch + replay logic without a real stack or Docker.
"""

import json

import pytest

from dracor_snap import restore
from dracor_snap.restore import (
    RestoreError,
    _filter_ids,
    _parse_github_url,
    _select_profile_name,
    load_manifest,
    replay_corpora,
    replay_source,
    resolve_compose,
    verify_restored,
)


# --- fakes -----------------------------------------------------------------


class FakeApi:
    """Stand-in for DraCorApi — serves canned metrics + corpus detail."""

    def __init__(self, metrics: list | None = None, details: dict | None = None) -> None:
        self._metrics = metrics or []
        self._details = details or {}

    def get(self, method=None, corpusname=None, **_kw):
        if corpusname is not None:
            return self._details.get(corpusname, {})
        if method and "metrics" in method:
            return self._metrics
        return []


class FakeSnap:
    """Stand-in for DraCorSnap — records loader calls, serves canned reads."""

    def __init__(self, corpora=None, metrics=None, details=None, run_ok=True) -> None:
        self.repo_calls: list = []
        self.api_calls: list = []
        self.run_calls: list = []
        self._run_ok = run_ok
        self._corpora_list = corpora or []
        self._api = FakeApi(metrics, details)

    def run(self, compose_file=None):
        self.run_calls.append(compose_file)
        return self._run_ok

    def load_corpus_from_repo(self, **kwargs):
        self.repo_calls.append(kwargs)
        return True

    def load_corpus_from_api(self, **kwargs):
        self.api_calls.append(kwargs)
        return True

    def list_corpora(self):
        return self._corpora_list


# --- sample manifests ------------------------------------------------------


_REPO_SOURCE = {
    "type": "repository",
    "corpusname": "tat",
    "url": "https://github.com/dracor-org/tatdracor",
    "commit": "abc123def456",
    "branch": "main",
}

_MANIFEST = {
    "version": "v1",
    "system": {"id": "sys-1", "name": "test snap"},
    "services": {"api": {"base-image": "dracor/api:1.3.0"}},
    "corpora": {
        "tat": {"corpusname": "tat", "num-of-plays": 3, "sources": {"tatdracor": _REPO_SOURCE}},
    },
}


# --- load_manifest ---------------------------------------------------------


def test_load_manifest_passes_through_a_dict() -> None:
    assert load_manifest(_MANIFEST) is _MANIFEST


def test_load_manifest_reads_a_json_file(tmp_path) -> None:
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(_MANIFEST), encoding="utf-8")
    assert load_manifest(str(path)) == _MANIFEST


def test_load_manifest_reads_image_labels(monkeypatch) -> None:
    monkeypatch.setattr(
        restore, "get_labels_from_docker_image",
        lambda _img: {"org.dracor.manifest": json.dumps(_MANIFEST)},
    )
    assert load_manifest("me/snap:v1") == _MANIFEST


def test_load_manifest_raises_on_unresolvable_source(monkeypatch) -> None:
    monkeypatch.setattr(restore, "get_labels_from_docker_image", lambda _img: {})
    with pytest.raises(RestoreError, match="neither a manifest file nor a labelled"):
        load_manifest("no/such:image")


def test_load_manifest_raises_on_unlabelled_image(monkeypatch) -> None:
    monkeypatch.setattr(
        restore, "get_labels_from_docker_image", lambda _img: {"some.other.label": "x"}
    )
    with pytest.raises(RestoreError, match="no DraCor manifest labels"):
        load_manifest("bare/image:tag")


# --- small helpers ---------------------------------------------------------


def test_parse_github_url() -> None:
    assert _parse_github_url("https://github.com/dracor-org/gerdracor") == (
        "dracor-org", "gerdracor",
    )
    assert _parse_github_url("https://github.com/dracor-org/gerdracor/") == (
        "dracor-org", "gerdracor",
    )


def test_parse_github_url_rejects_garbage() -> None:
    with pytest.raises(RestoreError, match="cannot parse"):
        _parse_github_url("nonsense")


def test_filter_ids_unwraps_a_manifest_filter() -> None:
    assert _filter_ids({"include": {"type": "slug", "ids": ["a", "b"]}}, "include") == ["a", "b"]
    assert _filter_ids({"exclude": ["x"]}, "exclude") == ["x"]
    assert _filter_ids({}, "include") is None
    assert _filter_ids({"include": {"type": "slug"}}, "include") is None


# --- replay_source ---------------------------------------------------------


def test_replay_source_repository_pins_the_commit() -> None:
    snap = FakeSnap()
    ok = replay_source(snap, "tat", _REPO_SOURCE, create=True)
    assert ok is True
    call = snap.repo_calls[0]
    assert call["repo"] == "tatdracor"
    assert call["owner"] == "dracor-org"
    assert call["commit"] == "abc123def456"
    assert call["as_name"] == "tat"  # create -> as_name
    assert call["into"] is None


def test_replay_source_repository_appends_when_not_creating() -> None:
    snap = FakeSnap()
    replay_source(snap, "tat", _REPO_SOURCE, create=False)
    call = snap.repo_calls[0]
    assert call["as_name"] is None  # append -> into
    assert call["into"] == "tat"


def test_replay_source_repository_passes_filters() -> None:
    snap = FakeSnap()
    source = {**_REPO_SOURCE, "include": {"type": "slug", "ids": ["faust", "emilia-galotti"]}}
    replay_source(snap, "tat", source, create=True)
    assert snap.repo_calls[0]["include"] == ["faust", "emilia-galotti"]


def test_replay_source_api() -> None:
    snap = FakeSnap()
    source = {"type": "api", "corpusname": "rus", "url": "https://dracor.org/api/v1/"}
    replay_source(snap, "rus-copy", source, create=True)
    call = snap.api_calls[0]
    assert call["source_corpus"] == "rus"
    assert call["source_api_url"] == "https://dracor.org/api/v1/"
    assert call["as_name"] == "rus-copy"


def test_replay_source_files_fails_loudly() -> None:
    snap = FakeSnap()
    source = {"type": "files", "path": "/home/me/plays"}
    with pytest.raises(RestoreError, match="cannot be reconstructed from a manifest"):
        replay_source(snap, "mine", source, create=True)


def test_replay_source_rejects_unknown_type() -> None:
    with pytest.raises(RestoreError, match="unknown source type"):
        replay_source(FakeSnap(), "x", {"type": "magic"}, create=True)


def test_replay_source_repository_without_url_raises() -> None:
    with pytest.raises(RestoreError, match="has no 'url'"):
        replay_source(FakeSnap(), "x", {"type": "repository"}, create=True)


# --- replay_corpora --------------------------------------------------------


def test_replay_corpora_first_source_creates_rest_append() -> None:
    """A multi-source corpus: source #1 creates it, source #2 appends."""
    manifest = {
        "corpora": {
            "mixed": {
                "sources": {
                    "gerdracor": {"type": "repository", "url": "https://github.com/dracor-org/gerdracor"},
                    "gershdracor": {"type": "repository", "url": "https://github.com/dracor-org/gershdracor"},
                }
            }
        }
    }
    snap = FakeSnap()
    report = replay_corpora(snap, manifest)
    assert report["ok"] is True
    assert len(snap.repo_calls) == 2
    assert snap.repo_calls[0]["as_name"] == "mixed" and snap.repo_calls[0]["into"] is None
    assert snap.repo_calls[1]["as_name"] is None and snap.repo_calls[1]["into"] == "mixed"


def test_replay_corpora_records_a_sourceless_corpus_as_an_error() -> None:
    report = replay_corpora(FakeSnap(), {"corpora": {"empty": {"corpusname": "empty"}}})
    assert report["ok"] is False
    assert any("no sources" in e for e in report["errors"])


def test_replay_corpora_captures_a_files_source_error() -> None:
    manifest = {"corpora": {"mine": {"sources": {"d": {"type": "files", "path": "/x"}}}}}
    report = replay_corpora(FakeSnap(), manifest)
    assert report["ok"] is False
    assert report["sources"][0]["ok"] is False
    assert "files" in report["sources"][0]["error"]


# --- verify_restored -------------------------------------------------------


def test_verify_restored_all_good() -> None:
    snap = FakeSnap(
        corpora=[{"name": "tat"}],
        metrics=[{"name": "tat", "metrics": {"plays": 3}}],
        details={"tat": {"commit": "abc123def456"}},
    )
    report = verify_restored(snap, _MANIFEST)
    assert report["ok"] is True
    assert report["missing"] == []
    assert report["play_counts"]["tat"]["match"] is True
    assert report["commit_checks"][0]["match"] is True


def test_verify_restored_flags_a_missing_corpus() -> None:
    snap = FakeSnap(corpora=[], metrics=[])
    report = verify_restored(snap, _MANIFEST)
    assert report["ok"] is False
    assert report["missing"] == ["tat"]


def test_verify_restored_flags_a_play_count_mismatch() -> None:
    snap = FakeSnap(
        corpora=[{"name": "tat"}],
        metrics=[{"name": "tat", "metrics": {"plays": 2}}],  # manifest says 3
    )
    report = verify_restored(snap, _MANIFEST)
    assert report["ok"] is False
    assert report["play_counts"]["tat"]["match"] is False


def test_verify_restored_commit_drift_is_informational() -> None:
    """A commit mismatch is reported but does not flip ok=False."""
    snap = FakeSnap(
        corpora=[{"name": "tat"}],
        metrics=[{"name": "tat", "metrics": {"plays": 3}}],
        details={"tat": {"commit": "deadbeef"}},  # != manifest abc123def456
    )
    report = verify_restored(snap, _MANIFEST)
    assert report["ok"] is True  # counts match -> still ok
    assert report["commit_checks"][0]["match"] is False


# --- compose resolution ----------------------------------------------------


def test_select_profile_name_matches_the_api_base_image() -> None:
    # The api-1.3 profile ships dracor/api:1.3.0 — the manifest's base image.
    name = _select_profile_name(_MANIFEST, restore.ProfileRegistry())
    assert restore.ProfileRegistry().load(name)["services"]["api"]["image"] == "dracor/api:1.3.0"


def test_select_profile_name_falls_back_to_latest() -> None:
    manifest = {"services": {"api": {"base-image": "dracor/api:99.0"}}}
    assert _select_profile_name(manifest, restore.ProfileRegistry()) == "latest"


def test_select_profile_name_uses_image_when_no_base_image() -> None:
    # A live (un-baked) manifest records only `image` — it is the upstream image.
    manifest = {"services": {"api": {"image": "dracor/api:1.3.0"}}}
    name = _select_profile_name(manifest, restore.ProfileRegistry())
    assert restore.ProfileRegistry().load(name)["services"]["api"]["image"] == "dracor/api:1.3.0"


def test_resolve_compose_honours_an_explicit_file(tmp_path) -> None:
    compose = tmp_path / "my-compose.yml"
    compose.write_text("services: {}\n", encoding="utf-8")
    assert resolve_compose(_MANIFEST, compose_file=str(compose)) == compose


def test_resolve_compose_resolves_a_named_profile() -> None:
    path = resolve_compose(_MANIFEST, profile_name="api-1.0")
    assert path.name == "api-1.0.yaml"


# --- restore_system orchestration ------------------------------------------


def test_restore_system_runs_replays_and_verifies(monkeypatch) -> None:
    snap = FakeSnap(
        corpora=[{"name": "tat"}],
        metrics=[{"name": "tat", "metrics": {"plays": 3}}],
        details={"tat": {"commit": "abc123def456"}},
    )
    report = restore.restore_system(snap, _MANIFEST, profile_name="api-1.3")
    assert snap.run_calls  # the stack was spun up
    assert report["replay"]["ok"] is True
    assert report["verification"]["ok"] is True
    assert report["snap"] is snap


def test_restore_system_raises_when_the_stack_does_not_come_up() -> None:
    snap = FakeSnap(run_ok=False)
    with pytest.raises(RestoreError, match="did not become reachable"):
        restore.restore_system(snap, _MANIFEST, profile_name="api-1.3")
