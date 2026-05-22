"""Tests for dracor_snap.github (vendored from dracor-corpus-archeology).

HTTP is mocked via `responses`. Only the surface dracor-snap relies on is
covered here — the upstream package has its own fuller suite.
"""

import pytest
import responses

from dracor_snap.github import (
    GitHubClient,
    latest_commit_hash,
    list_plays_in_repo,
    parse_link_headers,
)

API = GitHubClient.DEFAULT_BASE_URL


@responses.activate
def test_get_parses_json() -> None:
    responses.add(
        method="GET",
        url=f"{API}repos/dracor-org/gerdracor/commits",
        json=[{"sha": "abc123"}],
        status=200,
    )
    client = GitHubClient()
    assert client.get(path="repos/dracor-org/gerdracor/commits") == [{"sha": "abc123"}]


@responses.activate
def test_get_returns_none_on_404() -> None:
    responses.add(
        method="GET",
        url=f"{API}repos/dracor-org/nope/commits",
        json={"message": "Not Found"},
        status=404,
    )
    assert GitHubClient().get(path="repos/dracor-org/nope/commits") is None


@responses.activate
def test_token_sets_authorization_header() -> None:
    responses.add(method="GET", url=f"{API}user", json={"login": "ingoboerner"}, status=200)
    GitHubClient(token="ghp_secret").get(path="user")
    assert responses.calls[0].request.headers["Authorization"] == "token ghp_secret"


@responses.activate
def test_latest_commit_hash() -> None:
    responses.add(
        method="GET",
        url=f"{API}repos/dracor-org/gerdracor/commits",
        json=[{"sha": "newest"}, {"sha": "older"}],
        status=200,
    )
    assert latest_commit_hash(GitHubClient(), "gerdracor") == "newest"


def test_list_plays_requires_repository_name() -> None:
    with pytest.raises(AssertionError):
        list_plays_in_repo(GitHubClient(), commit="abc")


def test_parse_link_headers_none_when_absent() -> None:
    assert parse_link_headers({}) is None


def test_parse_link_headers_extracts_next() -> None:
    headers = {
        "Link": '<https://api.github.com/x?page=2>; rel="next", '
        '<https://api.github.com/x?page=9>; rel="last"'
    }
    parsed = parse_link_headers(headers)
    assert parsed["next"] == "https://api.github.com/x?page=2"
    assert parsed["last"] == "https://api.github.com/x?page=9"
