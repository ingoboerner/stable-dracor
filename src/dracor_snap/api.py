"""HTTP client for a DraCor API.

Two surfaces:

- **Module-level functions** (`construct_request_url`, `api_get`, `api_post`,
  `api_put`, `api_delete`) — stateless; the historic helpers usable
  against any DraCor API by passing `api_base_url` per call.
- **`DraCorApi` class** — stateful convenience wrapper. Bundles base URL
  + auth + major version on construction; `DraCorSnap` uses one
  internally.

Phase 4 will replace the legacy `assert r.status_code == 200` pattern
with `response.raise_for_status()` (see test_api_get.py). Keeping that
behaviour here for now so the existing call sites continue to work.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import requests
from requests.auth import HTTPBasicAuth


def construct_request_url(
    api_base_url: str = "https://dracor.org/api/v1/",
    api_major_version: str = "v1",
    corpusname: str | None = None,
    playname: str | None = None,
    method: str | None = None,
) -> str:
    """Construct a DraCor API request URL.

    Args:
        api_base_url: Base URL of the DraCor API.
        api_major_version: Major version of the DraCor API. Defaults to ``"v1"``.
        corpusname: Identifier of corpus.
        playname: Identifier of play.
        method: API method, e.g. ``"tei"``, ``"cast"``.
    """
    if not api_base_url.endswith("/"):
        api_base_url = api_base_url + "/"

    # v0 had "play" in endpoint URLs; v1 onwards uses "plays"
    plays_placeholder = "play" if api_major_version == "v0" else "plays"

    if corpusname and playname:
        if method:
            return f"{api_base_url}corpora/{corpusname}/{plays_placeholder}/{playname}/{method}"
        return f"{api_base_url}corpora/{corpusname}/{plays_placeholder}/{playname}"
    if corpusname and not playname:
        if method:
            return f"{api_base_url}corpora/{corpusname}/{method}"
        return f"{api_base_url}corpora/{corpusname}"
    if method and not corpusname and not playname:
        return f"{api_base_url}{method}"
    return f"{api_base_url}info"


def api_get(
    api_base_url: str = "https://dracor.org/api/v1/",
    api_major_version: str = "v1",
    corpusname: str | None = None,
    playname: str | None = None,
    method: str | None = None,
    parse_json: bool = True,
):
    """Send a GET request to a DraCor API."""
    request_url = construct_request_url(
        api_base_url=api_base_url,
        api_major_version=api_major_version,
        corpusname=corpusname,
        playname=playname,
        method=method,
    )
    logging.debug(f"Will send GET request to: {request_url}")
    r = requests.get(request_url)
    assert r.status_code == 200, (
        "Request was not successful. Server returned status code: " + str(r.status_code)
    )

    if method == "tei":
        logging.debug("Requested TEI-XML, encoded in UTF-8.")
        return r.text.encode("utf-8")
    if parse_json:
        return json.loads(r.text)
    return r.text


def api_post(
    data: Any,
    api_base_url: str = "https://dracor.org/api/v1/",
    api_major_version: str = "v1",
    corpusname: str | None = None,
    playname: str | None = None,
    method: str | None = None,
    username: str = "admin",
    password: str = "",
    headers: dict | None = None,
    payload_format: str = "json",
) -> int:
    """Send a POST request to a DraCor API."""
    request_url = construct_request_url(
        api_base_url=api_base_url,
        api_major_version=api_major_version,
        corpusname=corpusname,
        playname=playname,
        method=method,
    )
    logging.debug(f"Will send POST request to: {request_url}")

    credentials = (
        HTTPBasicAuth(username, password) if username is not None and password is not None else None
    )

    kwargs: dict[str, Any] = {}
    if headers:
        kwargs["headers"] = headers
    if credentials:
        kwargs["auth"] = credentials
    if data is not None:
        if payload_format == "json":
            kwargs["json"] = data
        else:
            kwargs["data"] = data

    r = requests.post(request_url, **kwargs)
    logging.debug(f"Executed POST request. Server returned status code: {r.status_code}")
    return r.status_code


def api_put(
    data: Any,
    api_base_url: str = "https://dracor.org/api/v1/",
    api_major_version: str = "v1",
    corpusname: str | None = None,
    playname: str | None = None,
    method: str | None = None,
    username: str = "admin",
    password: str = "",
    headers: dict | None = None,
) -> int:
    """Send a PUT request to a DraCor API."""
    request_url = construct_request_url(
        api_base_url=api_base_url,
        api_major_version=api_major_version,
        corpusname=corpusname,
        playname=playname,
        method=method,
    )
    logging.debug(f"Will send PUT request to: {request_url}")

    credentials = (
        HTTPBasicAuth(username, password) if username is not None and password is not None else None
    )

    kwargs: dict[str, Any] = {}
    if data is not None:
        kwargs["data"] = data
    if headers:
        kwargs["headers"] = headers
    if credentials:
        kwargs["auth"] = credentials

    r = requests.put(request_url, **kwargs)
    logging.debug(f"Executed PUT request. Server returned status code: {r.status_code}")
    return r.status_code


def api_delete(
    api_base_url: str = "https://dracor.org/api/v1/",
    api_major_version: str = "v1",
    corpusname: str | None = None,
    playname: str | None = None,
    method: str | None = None,
    username: str = "admin",
    password: str = "",
    headers: dict | None = None,
) -> int:
    """Send a DELETE request to a DraCor API."""
    request_url = construct_request_url(
        api_base_url=api_base_url,
        api_major_version=api_major_version,
        corpusname=corpusname,
        playname=playname,
        method=method,
    )
    logging.debug(f"Will send DELETE request to: {request_url}")

    credentials = (
        HTTPBasicAuth(username, password) if username is not None and password is not None else None
    )

    kwargs: dict[str, Any] = {}
    if headers:
        kwargs["headers"] = headers
    if credentials:
        kwargs["auth"] = credentials

    r = requests.delete(request_url, **kwargs)
    logging.debug(f"Executed DELETE request. Server returned status code: {r.status_code}")
    return r.status_code


class DraCorApi:
    """Stateful wrapper around a DraCor API.

    Bundles base URL, major version, and auth credentials so callers don't
    have to pass them on every call. Owned by `DraCorSnap` and re-used
    across its HTTP-touching methods.
    """

    def __init__(
        self,
        base_url: str,
        major_version: str = "v1",
        username: str = "admin",
        password: str = "",
    ) -> None:
        self.base_url = base_url
        self.major_version = major_version
        self.username = username
        self.password = password

    def get(self, **kwargs):
        return api_get(
            api_base_url=self.base_url,
            api_major_version=self.major_version,
            **kwargs,
        )

    def post(self, data, **kwargs) -> int:
        kwargs.setdefault("username", self.username)
        kwargs.setdefault("password", self.password)
        return api_post(
            data,
            api_base_url=self.base_url,
            api_major_version=self.major_version,
            **kwargs,
        )

    def put(self, data, **kwargs) -> int:
        kwargs.setdefault("username", self.username)
        kwargs.setdefault("password", self.password)
        return api_put(
            data,
            api_base_url=self.base_url,
            api_major_version=self.major_version,
            **kwargs,
        )

    def delete(self, **kwargs) -> int:
        kwargs.setdefault("username", self.username)
        kwargs.setdefault("password", self.password)
        return api_delete(
            api_base_url=self.base_url,
            api_major_version=self.major_version,
            **kwargs,
        )
