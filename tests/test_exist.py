"""Tests for dracor_snap._exist.ExistClient (HTTP mocked via `responses`)."""

import responses

from dracor_snap._exist import DEFAULT_EXIST_URL, ExistClient


def test_base_url_trailing_slash_stripped() -> None:
    assert ExistClient("http://h:8080/exist/").base_url == "http://h:8080/exist"


@responses.activate
def test_ping_true_on_2xx() -> None:
    responses.add("GET", f"{DEFAULT_EXIST_URL}/restxq/v1/info", status=200)
    assert ExistClient().ping() is True


@responses.activate
def test_ping_false_on_error_status() -> None:
    responses.add("GET", f"{DEFAULT_EXIST_URL}/restxq/v1/info", status=503)
    assert ExistClient().ping() is False


@responses.activate
def test_ping_false_on_connection_error() -> None:
    # No response registered -> responses raises ConnectionError -> ping catches it.
    assert ExistClient().ping() is False


@responses.activate
def test_run_query_posts_query_param_and_returns_body() -> None:
    responses.add("POST", f"{DEFAULT_EXIST_URL}/rest/db/", body="<result/>", status=200)
    assert ExistClient().run_query("xmldb:sync()") == "<result/>"
    assert "_query" in responses.calls[0].request.body


@responses.activate
def test_put_returns_status() -> None:
    responses.add(
        "PUT", f"{DEFAULT_EXIST_URL}/rest/db/data/dracor/secrets.xml", status=201
    )
    assert ExistClient().put("data/dracor/secrets.xml", "<secrets/>") == 201


@responses.activate
def test_get_with_auth_override() -> None:
    responses.add(
        "GET", f"{DEFAULT_EXIST_URL}/rest/db/data/dracor/secrets.xml", status=200
    )
    r = ExistClient().get("data/dracor/secrets.xml", auth=("admin", ""))
    assert r.ok
