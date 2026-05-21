"""Characterize the module-level api_get helper.

The current implementation uses ``assert r.status_code == 200`` which means
non-200 responses raise AssertionError. This test captures that behaviour as
``xfail(strict=False)`` so a future fix to ``raise_for_status`` simply makes
the test pass without churning the suite.
"""

import pytest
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
    """Current behaviour: assert-based, raises AssertionError on 4xx/5xx.

    Phase 4 will replace this with response.raise_for_status() yielding
    requests.HTTPError. At that point this test should be updated to expect
    HTTPError instead — keeping it as AssertionError to lock current behaviour.
    """
    responses.add(
        method="GET",
        url="https://dracor.org/api/v1/info",
        json={"error": "boom"},
        status=500,
    )
    with pytest.raises(AssertionError):
        api_get()
