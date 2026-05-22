"""Characterize the module-level api_get helper.

A non-2xx GET raises ``requests.HTTPError`` via ``response.raise_for_status()``.
"""

import pytest
import requests
import responses

from dracor_snap.client import api_get


@responses.activate
def test_api_get_returns_parsed_json_by_default() -> None:
    responses.add(
        method="GET",
        url="https://dracor.org/api/v1/info",
        json={"name": "DraCor API", "version": "1.3.0", "existdb": "6.4.0"},
        status=200,
    )
    result = api_get()
    assert result == {"name": "DraCor API", "version": "1.3.0", "existdb": "6.4.0"}


@responses.activate
def test_api_get_returns_tei_as_utf8_bytes() -> None:
    tei = "<TEI xmlns='http://www.tei-c.org/ns/1.0'><text/></TEI>"
    responses.add(
        method="GET",
        url="https://dracor.org/api/v1/corpora/ger/plays/emilia/tei",
        body=tei,
        content_type="application/xml",
        status=200,
    )
    result = api_get(corpusname="ger", playname="emilia", method="tei")
    assert isinstance(result, bytes)
    assert result == tei.encode("utf-8")


@responses.activate
def test_api_get_raises_on_non_200() -> None:
    """A 4xx/5xx response raises requests.HTTPError (via raise_for_status)."""
    responses.add(
        method="GET",
        url="https://dracor.org/api/v1/info",
        json={"error": "boom"},
        status=500,
    )
    with pytest.raises(requests.HTTPError):
        api_get()
