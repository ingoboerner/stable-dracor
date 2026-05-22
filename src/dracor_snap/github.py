"""GitHub API client.

A thin wrapper around the GitHub REST API: authentication, rate-limit
handling, Link-header pagination, bounded retries with backoff.

------------------------------------------------------------------------
NOTE — vendored copy.

The `parse_link_headers` function and the `GitHubClient` class below are a
**verbatim copy** of `dracor_corpus_archeology.client` from the sibling
project `dracor-corpus-archeology` (~/Projekte/dracor-corpus-archeology).
That package's `GitHubClient` is the better-engineered version — it waits
on the GitHub rate limit, retries 5xx/timeouts with exponential backoff,
and follows pagination — so dracor-snap uses it rather than maintaining a
weaker home-grown one.

It is duplicated here (not imported) deliberately: `dracor-corpus-archeology`
pulls in pandas + matplotlib, which would bloat the dracor-snap CLI. If that
package later grows a lean, dependency-light core (or splits `GitHubClient`
into its own micro-package), dracor-snap should import it instead of
carrying this copy. Until then, keep this file in sync with the upstream.

The two module-level helpers at the bottom (`latest_commit_hash`,
`list_plays_in_repo`) are dracor-snap's own — corpus-archeology covers the
equivalent ground in its `CorpusRepository` class, which is heavier than
dracor-snap needs.
------------------------------------------------------------------------
"""

from __future__ import annotations

import json
import logging
import random
import time
from datetime import datetime
from typing import Any, Optional

import requests


def parse_link_headers(headers) -> Optional[dict]:
    """Parse the HTTP ``Link`` header into a ``{rel: url}`` mapping.

    Returns ``None`` when no ``Link`` header is present (the last page of a
    paginated response, or an unpaginated endpoint).
    """
    if "Link" not in headers:
        return None

    out: dict = {}
    for link in headers["Link"].split(", "):
        parts = link.split("; ")
        url = parts[0].replace(">", "").replace("<", "")
        rel = parts[1].replace('rel="', "").replace('"', "")
        out[rel] = url
    return out


class GitHubClient:
    """Authenticated GitHub REST API client with rate-limit + pagination support.

    Parameters
    ----------
    token:
        GitHub personal access token. Optional; without one, the unauthenticated
        rate limit applies (60 requests/hour at the time of writing).
    base_url:
        Base URL of the GitHub API. Defaults to ``https://api.github.com/``.
    wait_for_rate_limit_reset:
        If ``True`` (the default), block until the rate-limit window resets when
        the remaining quota hits zero. If ``False``, raise instead.
    timeout:
        ``(connect, read)`` timeout in seconds passed to every request.
        ``read`` caps the wait *between bytes received* (not total response
        time). Without this a stalled/dead connection blocks forever — the
        bug that hung an 8 h GerDraCor pull. Default ``(10, 60)``.
    max_retries:
        Bounded retries on ``Timeout`` / ``ConnectionError`` / 5xx /
        secondary rate-limit, with exponential backoff + jitter, before
        raising. Default ``4``. Primary rate-limit handling is separate
        (see :meth:`_handle_rate_limit`).
    backoff_base:
        Base of the exponential backoff (seconds): delay ≈
        ``backoff_base ** attempt + jitter``. Default ``2.0``.
    """

    DEFAULT_BASE_URL = "https://api.github.com/"
    RETRYABLE_STATUS = {500, 502, 503, 504}

    def __init__(
        self,
        token: Optional[str] = None,
        base_url: str = DEFAULT_BASE_URL,
        wait_for_rate_limit_reset: bool = True,
        timeout: tuple = (10, 60),
        max_retries: int = 4,
        backoff_base: float = 2.0,
    ):
        self.token = token
        self.base_url = base_url
        self.wait_for_rate_limit_reset = wait_for_rate_limit_reset
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_base = backoff_base

        if token is None:
            logging.warning(
                "GitHubClient initialised without a token; unauthenticated "
                "requests are subject to a low rate limit."
            )

    def _auth_headers(self, headers: Optional[dict] = None) -> Optional[dict]:
        if self.token is None:
            return headers
        merged = dict(headers) if headers else {}
        merged["Authorization"] = f"token {self.token}"
        return merged

    def _get(self, url: str, headers: Optional[dict]) -> requests.Response:
        """Single GET with a hard timeout and bounded retry.

        The choke point for *every* request (both the normal path and the
        post-rate-limit re-request). Converts a dead/stalled connection
        (no timeout → infinite hang, the original bug) into a ``Timeout``
        that is retried with exponential backoff + jitter, then surfaced.
        Also retries 5xx and secondary-rate-limit (403/429 + ``Retry-After``)
        responses. *Primary* rate-limit handling stays in
        :meth:`_handle_rate_limit`.
        """
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                response = requests.get(url, headers=headers, timeout=self.timeout)
            except (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
            ) as exc:
                last_exc = exc
                if attempt == self.max_retries:
                    break
                delay = self.backoff_base**attempt + random.uniform(0, 1)
                logging.warning(
                    "GitHub request failed (%s); retry %d/%d in %.1f s.",
                    type(exc).__name__,
                    attempt + 1,
                    self.max_retries,
                    delay,
                )
                time.sleep(delay)
                continue

            # Secondary / abuse rate limit: honour Retry-After, then retry.
            if response.status_code in (403, 429) and "Retry-After" in response.headers:
                if attempt == self.max_retries:
                    return response
                delay = float(response.headers["Retry-After"]) + random.uniform(0, 1)
                logging.warning(
                    "Secondary rate limit (status %d); sleeping %.1f s (retry %d/%d).",
                    response.status_code,
                    delay,
                    attempt + 1,
                    self.max_retries,
                )
                time.sleep(delay)
                continue

            if response.status_code in self.RETRYABLE_STATUS:
                if attempt == self.max_retries:
                    return response
                delay = self.backoff_base**attempt + random.uniform(0, 1)
                logging.warning(
                    "GitHub %d; retry %d/%d in %.1f s.",
                    response.status_code,
                    attempt + 1,
                    self.max_retries,
                    delay,
                )
                time.sleep(delay)
                continue

            return response

        raise RuntimeError(
            f"GitHub GET {url} failed after {self.max_retries + 1} attempts: {last_exc}"
        ) from last_exc

    def _request(self, url: str, headers: Optional[dict]) -> requests.Response:
        response = self._get(url, headers)
        return self._handle_rate_limit(response, url, headers)

    def _handle_rate_limit(
        self,
        response: requests.Response,
        url: str,
        headers: Optional[dict],
    ) -> requests.Response:
        remaining_str = response.headers.get("X-RateLimit-Remaining")
        if remaining_str is None:
            return response

        remaining = int(remaining_str)
        limit = response.headers.get("X-RateLimit-Limit", "?")

        if remaining == 0:
            logging.warning("GitHub rate limit exhausted (limit=%s).", limit)
            if not self.wait_for_rate_limit_reset:
                raise RuntimeError(
                    "GitHub API rate limit exhausted and wait_for_rate_limit_reset=False."
                )
            reset_at = int(response.headers["X-RateLimit-Reset"])
            wait_seconds = max(reset_at - int(datetime.now().timestamp()), 0) + 60
            logging.warning("Sleeping %d s until rate limit resets.", wait_seconds)
            time.sleep(wait_seconds)
            response = self._get(url, headers)
        elif 1 < remaining < 5:
            logging.warning("Approaching GitHub rate limit (remaining=%d).", remaining)
        elif remaining == 1 and self.token is None:
            logging.warning(
                "Last call before hitting the GitHub rate limit. "
                "Provide a personal access token to raise the cap."
            )
        return response

    def get(
        self,
        path: Optional[str] = None,
        *,
        url: Optional[str] = None,
        headers: Optional[dict] = None,
        parse_json: bool = True,
        headers_only: bool = False,
        return_response: bool = False,
        paginate: bool = False,
    ) -> Any:
        """Send a GET request to the GitHub API.

        Exactly one of ``path`` (relative to ``base_url``) or ``url`` (absolute)
        must be supplied — except when neither is, in which case the base URL is
        used (rarely useful, kept for symmetry with the original utility).

        With ``paginate=True``, follows ``Link: rel="next"`` headers and returns
        the concatenated list of items. The endpoint must return a JSON array
        (not an object) — for single-resource endpoints, leave ``paginate``
        off.
        """
        if url is not None:
            request_url = url
        elif path is not None:
            request_url = f"{self.base_url}{path}"
        else:
            request_url = self.base_url

        auth_headers = self._auth_headers(headers)
        response = self._request(request_url, auth_headers)

        if headers_only:
            return response.headers
        if return_response:
            return response

        if paginate and response.status_code == 200 and parse_json:
            return self._paginate(response, request_url, auth_headers)

        if response.status_code == 200:
            return json.loads(response.text) if parse_json else response.text

        logging.debug(
            "GET %s returned status %d: %s",
            request_url,
            response.status_code,
            response.text[:200],
        )
        return None

    def _paginate(
        self,
        first_response: requests.Response,
        first_url: str,
        headers: Optional[dict],
    ) -> list:
        """Walk Link headers, collecting items across pages."""
        results: list = []

        def extend(payload):
            if isinstance(payload, list):
                results.extend(payload)
            else:
                # Single-resource response slipped in despite paginate=True.
                results.append(payload)

        extend(json.loads(first_response.text))

        link_headers = parse_link_headers(first_response.headers)
        next_url = link_headers.get("next") if link_headers else None
        while next_url:
            logging.debug("Following pagination next: %s", next_url)
            response = self._request(next_url, headers)
            if response.status_code != 200:
                logging.debug(
                    "Pagination aborted: status %d at %s", response.status_code, next_url
                )
                break
            extend(json.loads(response.text))
            link_headers = parse_link_headers(response.headers)
            next_url = link_headers.get("next") if link_headers else None

        logging.debug("Pagination collected %d items.", len(results))
        return results


# ---------------------------------------------------------------------------
# dracor-snap's own thin helpers on top of GitHubClient.
#
# corpus-archeology covers the equivalent ground in its `CorpusRepository`
# class (commit history + per-commit tree objects). dracor-snap only needs
# "latest commit SHA" and "TEI files at a commit", so these two small
# functions suffice — no need to vendor the heavier class.
# ---------------------------------------------------------------------------


def latest_commit_hash(
    client: GitHubClient,
    repository_name: str,
    repository_owner: str = "dracor-org",
) -> Optional[str]:
    """Return the SHA of the latest commit on a repository's default branch."""
    data = client.get(path=f"repos/{repository_owner}/{repository_name}/commits")
    if data:
        commit_hash = data[0]["sha"]
        logging.debug(
            "Retrieved latest commit of repo '%s/%s': %s",
            repository_owner,
            repository_name,
            commit_hash,
        )
        return commit_hash
    return None


def list_plays_in_repo(
    client: GitHubClient,
    commit: Optional[str] = None,
    repository_name: Optional[str] = None,
    repository_owner: str = "dracor-org",
    repository_base_url: str = "github.com",
    repository_data_folder: str = "tei",
) -> list[str]:
    """List TEI-XML play filenames in a repository at a given commit.

    Args:
        client: A configured :class:`GitHubClient`.
        commit: Commit SHA pinning the repo state. Defaults to latest.
        repository_name: Name of the repository (required).
        repository_owner: Repo owner. Defaults to "dracor-org".
        repository_base_url: Only "github.com" is supported.
        repository_data_folder: Folder holding the TEI files. Defaults to "tei".
    """
    assert repository_name is not None, "Providing a repository name is mandatory!"

    if commit is None:
        logging.debug("No commit set. Getting latest commit.")
        commit = latest_commit_hash(client, repository_name, repository_owner)
    if repository_base_url != "github.com":
        logging.critical("Not using Github. This is only implemented for the Github API. Will probably fail.")

    logging.debug("Using Github to get the commit %s and its tree object.", commit)
    commit_data = client.get(path=f"repos/{repository_owner}/{repository_name}/commits/{commit}")
    tree = commit_data["commit"]["tree"]
    logging.debug("Got the Github tree of commit '%s': %s at url %s.", commit, tree["sha"], tree["url"])

    if "/" in repository_data_folder:
        logging.critical(
            "Getting data in nested directories is not implemented. Can only get the "
            "contents of a single data folder contained in the repository root."
        )

    repository_root_folder = client.get(url=tree["url"])
    data_folder_object = None
    if isinstance(repository_root_folder, dict):
        if repository_root_folder["truncated"] is True:
            logging.warning("Not all items in the root folder of the repository are included in the response.")
        data_folder_object = next(
            (item for item in repository_root_folder["tree"] if item["path"] == repository_data_folder),
            None,
        )
    else:
        logging.warning("GET request to get the data '%s' folder failed!", repository_data_folder)

    if data_folder_object is None:
        return []

    logging.debug("Getting files in the data folder.")
    parsed_data_folder_tree_object = client.get(url=data_folder_object["url"])
    if not isinstance(parsed_data_folder_tree_object, dict):
        logging.warning("GET request to retrieve the contents of the data folder failed.")
        return []

    if parsed_data_folder_tree_object["truncated"] is True:
        logging.warning("The contents of the TEI folder are paged! Need to implement!")

    file_objects = parsed_data_folder_tree_object["tree"]
    logging.debug("Found %d items in the data folder tree.", len(file_objects))
    return [item["path"] for item in file_objects if item["type"] == "blob"]
