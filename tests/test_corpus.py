"""Tests for dracor_snap.corpus — the loading mechanisms + multi-source merge.

Pure functions (`parse_corpus_metadata`, `apply_play_filter`, `merge_source`)
need no mocks. The loaders are exercised with a fake DraCorApi + `responses`-
mocked HTTP; `latest_commit_hash` / `list_plays_in_repo` are monkeypatched.
"""

from xml.etree import ElementTree as ET

import pytest
import responses

from dracor_snap import corpus
from dracor_snap.corpus import (
    apply_play_filter,
    build_corpus_document,
    merge_source,
    parse_corpus_metadata,
)

_TEI = {"tei": "http://www.tei-c.org/ns/1.0"}

SAMPLE_CORPUS_XML = """<?xml version="1.0"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0">
  <teiHeader>
    <fileDesc>
      <titleStmt><title>Test Drama Corpus</title></titleStmt>
      <publicationStmt><idno type="URI">test</idno></publicationStmt>
    </fileDesc>
    <encodingDesc>
      <projectDesc><p>A corpus for tests.</p></projectDesc>
    </encodingDesc>
  </teiHeader>
</TEI>"""


class FakeApi:
    """Minimal stand-in for DraCorApi — records calls, returns canned statuses.

    By default a POST is dispatched by call shape: a trigger-load POST
    (``corpusname`` kwarg set) returns 202, a corpus-registration POST
    returns 200. Pass ``post_status`` to force one status for every POST
    (used to simulate a registration failure).
    """

    def __init__(self, post_status: int | None = None, put_status: int = 200) -> None:
        self.post_status = post_status
        self.put_status = put_status
        self.posts: list = []
        self.puts: list = []

    def post(self, data, **kwargs) -> int:
        self.posts.append((data, kwargs))
        if self.post_status is not None:
            return self.post_status
        return 202 if "corpusname" in kwargs else 200

    def put(self, data, **kwargs) -> int:
        self.puts.append((data, kwargs))
        return self.put_status


# --- parse_corpus_metadata -------------------------------------------------


def test_parse_corpus_metadata_extracts_fields() -> None:
    assert parse_corpus_metadata(SAMPLE_CORPUS_XML) == {
        "title": "Test Drama Corpus",
        "name": "test",
        "description": "A corpus for tests.",
    }


def test_parse_corpus_metadata_tolerates_missing_fields() -> None:
    minimal = '<TEI xmlns="http://www.tei-c.org/ns/1.0"><teiHeader/></TEI>'
    assert parse_corpus_metadata(minimal) == {}


# --- build_corpus_document -------------------------------------------------


def test_build_corpus_document_minimal() -> None:
    root = ET.fromstring(build_corpus_document("mycorpus", "My Corpus"))
    assert root.tag == "{http://www.tei-c.org/ns/1.0}dracorCorpus"
    assert root.find("tei:teiHeader/tei:fileDesc/tei:titleStmt/tei:title", _TEI).text == "My Corpus"
    assert root.find("tei:teiHeader/tei:fileDesc/tei:publicationStmt/tei:idno", _TEI).text == "mycorpus"
    assert root.find("tei:teiHeader/tei:fileDesc/tei:publicationStmt/tei:ref", _TEI) is None


def test_build_corpus_document_with_repository() -> None:
    doc = build_corpus_document(
        "ger", "GerDraCor", repository="https://github.com/dracor-org/gerdracor"
    )
    ref = ET.fromstring(doc).find("tei:teiHeader/tei:fileDesc/tei:publicationStmt/tei:ref", _TEI)
    assert ref.get("type") == "repo"
    assert ref.get("target") == "https://github.com/dracor-org/gerdracor"


def test_build_corpus_document_escapes_special_chars() -> None:
    # Must parse without error and round-trip the literal text.
    doc = build_corpus_document("x", "Tom & Jerry's <Drama>")
    title = ET.fromstring(doc).find("tei:teiHeader/tei:fileDesc/tei:titleStmt/tei:title", _TEI)
    assert title.text == "Tom & Jerry's <Drama>"


# --- apply_play_filter -----------------------------------------------------


def test_filter_no_filter_returns_all() -> None:
    files = ["a.xml", "b.xml", "c.xml"]
    assert apply_play_filter(files) == files


def test_filter_exclude_drops_listed_slugs() -> None:
    assert apply_play_filter(["a.xml", "b.xml", "c.xml"], exclude=["b"]) == ["a.xml", "c.xml"]


def test_filter_include_keeps_only_listed() -> None:
    assert apply_play_filter(["a.xml", "b.xml", "c.xml"], include=["a", "c"]) == ["a.xml", "c.xml"]


def test_filter_works_on_bare_play_names() -> None:
    assert apply_play_filter(["faust", "hamlet"], include=["faust"]) == ["faust"]


def test_filter_both_raises() -> None:
    with pytest.raises(ValueError):
        apply_play_filter(["a.xml"], exclude=["a"], include=["a"])


# --- merge_source ----------------------------------------------------------


def test_merge_source_accumulates_sources() -> None:
    corpora: dict = {}
    merge_source(corpora, "mixed", "gerdracor", {"type": "repository", "num_of_plays": 3})
    merge_source(corpora, "mixed", "gersh", {"type": "repository", "num_of_plays": 5})
    assert set(corpora["mixed"]["sources"]) == {"gerdracor", "gersh"}
    assert corpora["mixed"]["num_of_plays"] == 8


def test_merge_source_suffixes_on_key_collision() -> None:
    corpora: dict = {}
    k1 = merge_source(corpora, "c", "repo", {"num_of_plays": 1})
    k2 = merge_source(corpora, "c", "repo", {"num_of_plays": 2})
    assert (k1, k2) == ("repo", "repo-2")
    assert corpora["c"]["num_of_plays"] == 3


# --- load_corpus_native ----------------------------------------------------


@responses.activate
def test_load_corpus_native() -> None:
    responses.add(
        method="GET",
        url="https://raw.githubusercontent.com/dracor-org/gerdracor/main/corpus.xml",
        body=SAMPLE_CORPUS_XML,
        status=200,
    )
    api = FakeApi()
    result = corpus.load_corpus_native(api, "ger", "dracor-org", "gerdracor")

    assert result["loaded"] is True
    assert len(api.posts) == 2  # register corpus.xml, then trigger
    assert api.posts[0][1]["payload_format"] == "xml"
    assert api.posts[1][0] == {"load": True}
    assert result["source"]["type"] == "repository"


# --- load_corpus_from_repo -------------------------------------------------


@responses.activate
def test_load_corpus_from_repo_create_with_exclude(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(corpus, "latest_commit_hash", lambda *a, **k: "abc123")
    monkeypatch.setattr(
        corpus, "list_plays_in_repo", lambda *a, **k: ["play-a.xml", "play-b.xml", "play-c.xml"]
    )
    responses.add(
        method="GET",
        url="https://raw.githubusercontent.com/dracor-org/testdracor/abc123/corpus.xml",
        body=SAMPLE_CORPUS_XML,
        status=200,
    )
    for play in ("play-a", "play-c"):  # play-b excluded -> never fetched
        responses.add(
            method="GET",
            url=f"https://raw.githubusercontent.com/dracor-org/testdracor/abc123/tei/{play}.xml",
            body="<TEI/>",
            status=200,
        )
    api = FakeApi()
    result = corpus.load_corpus_from_repo(
        api, github=object(), owner="dracor-org", repo="testdracor", exclude=["play-b"]
    )

    assert result["corpusname"] == "test"  # from corpus.xml idno
    assert result["source_key"] == "testdracor"
    assert result["source"]["num_of_plays"] == 2
    assert result["source"]["commit"] == "abc123"
    assert result["source"]["exclude"] == {"type": "slug", "ids": ["play-b"]}
    assert result["errors"] == []
    assert {kw["playname"] for _, kw in api.puts} == {"play-a", "play-c"}


@responses.activate
def test_load_corpus_from_repo_append_skips_corpus_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(corpus, "latest_commit_hash", lambda *a, **k: "c0ffee")
    monkeypatch.setattr(corpus, "list_plays_in_repo", lambda *a, **k: ["x.xml"])
    responses.add(
        method="GET",
        url="https://raw.githubusercontent.com/dracor-org/gersh/c0ffee/corpus.xml",
        body=SAMPLE_CORPUS_XML,
        status=200,
    )
    responses.add(
        method="GET",
        url="https://raw.githubusercontent.com/dracor-org/gersh/c0ffee/tei/x.xml",
        body="<TEI/>",
        status=200,
    )
    api = FakeApi()
    result = corpus.load_corpus_from_repo(
        api, github=object(), owner="dracor-org", repo="gersh",
        corpus_name="mixed", create=False,
    )
    assert result["corpusname"] == "mixed"
    assert api.posts == []          # append mode: no corpus-creation POST
    assert len(api.puts) == 1       # the one play


def test_load_corpus_from_repo_append_requires_name() -> None:
    with pytest.raises(ValueError):
        corpus.load_corpus_from_repo(
            FakeApi(), github=object(), owner="o", repo="r", create=False
        )


# --- registration error handling ------------------------------------------


def test_ensure_corpus_raises_meaningful_error_on_failure() -> None:
    api = FakeApi(post_status=500)
    with pytest.raises(corpus.CorpusRegistrationError, match="XML POST /corpora"):
        corpus._ensure_corpus(api, {"name": "x", "title": "X"}, create=True)


def test_register_corpus_json_failure_points_to_xml() -> None:
    api = FakeApi(post_status=500)
    with pytest.raises(corpus.CorpusRegistrationError, match="XML"):
        corpus.register_corpus_json(api, {"name": "x", "title": "X"})


# --- load_corpus_from_api --------------------------------------------------


@responses.activate
def test_load_corpus_from_api() -> None:
    base = "https://dracor.org/api/v1"
    responses.add(
        method="GET",
        url=f"{base}/corpora/tat",
        json={"name": "tat", "title": "Tatar", "plays": [{"name": "p1"}, {"name": "p2"}]},
        status=200,
    )
    for play in ("p1", "p2"):
        responses.add(
            method="GET", url=f"{base}/corpora/tat/plays/{play}/tei", body="<TEI/>", status=200
        )
    api = FakeApi()
    result = corpus.load_corpus_from_api(api, "tat")

    assert result["corpusname"] == "tat"
    assert result["source"]["type"] == "api"
    assert result["source"]["num_of_plays"] == 2
    assert {kw["playname"] for _, kw in api.puts} == {"p1", "p2"}


# --- load_corpus_from_files ------------------------------------------------


def test_load_corpus_from_files(tmp_path) -> None:
    (tmp_path / "a.xml").write_text("<TEI/>", encoding="utf-8")
    (tmp_path / "b.xml").write_text("<TEI/>", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("ignore me", encoding="utf-8")
    api = FakeApi()
    result = corpus.load_corpus_from_files(api, str(tmp_path), "local")

    assert result["corpusname"] == "local"
    assert result["source"]["type"] == "files"
    assert result["source"]["num_of_plays"] == 2  # .txt ignored
    assert {kw["playname"] for _, kw in api.puts} == {"a", "b"}


def test_load_corpus_from_files_rejects_non_directory(tmp_path) -> None:
    f = tmp_path / "afile.xml"
    f.write_text("<TEI/>", encoding="utf-8")
    with pytest.raises(ValueError):
        corpus.load_corpus_from_files(FakeApi(), str(f), "local")
