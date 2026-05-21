"""Characterize the URL builder at dracor_snap.client.construct_request_url.

Pure function — no mocks needed. Locks in current behaviour for Phase 2.
"""

import pytest

from dracor_snap.client import construct_request_url


def test_corpus_play_method() -> None:
    url = construct_request_url(corpusname="ger", playname="lessing-emilia-galotti", method="tei")
    assert url == "https://dracor.org/api/v1/corpora/ger/plays/lessing-emilia-galotti/tei"


def test_corpus_play_no_method() -> None:
    url = construct_request_url(corpusname="ger", playname="lessing-emilia-galotti")
    assert url == "https://dracor.org/api/v1/corpora/ger/plays/lessing-emilia-galotti"


def test_corpus_method() -> None:
    url = construct_request_url(corpusname="ger", method="metrics")
    assert url == "https://dracor.org/api/v1/corpora/ger/metrics"


def test_corpus_only() -> None:
    url = construct_request_url(corpusname="ger")
    assert url == "https://dracor.org/api/v1/corpora/ger"


def test_method_only() -> None:
    url = construct_request_url(method="corpora")
    assert url == "https://dracor.org/api/v1/corpora"


def test_default_is_info() -> None:
    url = construct_request_url()
    assert url == "https://dracor.org/api/v1/info"


def test_trailing_slash_normalised() -> None:
    url = construct_request_url(api_base_url="https://dracor.org/api/v1", method="corpora")
    assert url == "https://dracor.org/api/v1/corpora"


def test_v0_uses_singular_play() -> None:
    url = construct_request_url(
        api_base_url="https://dracor.org/api/",
        api_major_version="v0",
        corpusname="ger",
        playname="emilia",
        method="tei",
    )
    assert url == "https://dracor.org/api/corpora/ger/play/emilia/tei"


@pytest.mark.parametrize("major", ["v1", "v2", "vX"])
def test_unknown_version_falls_back_to_plays(major: str) -> None:
    url = construct_request_url(
        api_major_version=major,
        corpusname="ger",
        playname="emilia",
    )
    assert "/plays/" in url
