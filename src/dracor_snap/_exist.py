"""eXist-db REST client — used by the bake-time sanitisation pass.

There are two HTTP surfaces on a DraCor stack:

- the DraCor **API**, frontend-proxied at ``:8088/api/v1`` — what
  :class:`~dracor_snap.api.DraCorApi` talks to;
- the **eXist-db** server underneath, at ``:8080/exist`` — its own REST
  interface, where you can run XQuery and PUT documents straight into the
  database.

Sanitisation (see :func:`dracor_snap.bake.sanitize`) operates on eXist
directly — running ``xmldb:sync()``, overwriting ``secrets.xml`` — so it
needs this small separate client. It mirrors the ``xq()`` curl helper from
``bake/sanitize.sh``.
"""

from __future__ import annotations

import requests
from requests.auth import HTTPBasicAuth

DEFAULT_EXIST_URL = "http://localhost:8080/exist"


class ExistClient:
    """Minimal client for an eXist-db REST endpoint."""

    def __init__(
        self,
        base_url: str = DEFAULT_EXIST_URL,
        username: str = "admin",
        password: str = "",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password

    @property
    def _auth(self) -> HTTPBasicAuth:
        return HTTPBasicAuth(self.username, self.password)

    def ping(self, path: str = "/restxq/v1/info") -> bool:
        """GET ``base_url + path``; return True on a 2xx response.

        Used for preflight — confirming the eXist API answers before a bake.
        Never raises.
        """
        try:
            r = requests.get(f"{self.base_url}{path}", timeout=5)
        except requests.RequestException:
            return False
        return r.ok

    def run_query(self, query: str) -> str:
        """Run an XQuery via the REST interface and return the response body.

        Equivalent to ``curl --data-urlencode "_query=$query" $EXIST/rest/db/``.
        """
        r = requests.post(
            f"{self.base_url}/rest/db/",
            data={"_query": query},
            auth=self._auth,
        )
        r.raise_for_status()
        return r.text

    def put(self, db_path: str, body: str, content_type: str = "application/xml") -> int:
        """PUT a document into the database.

        Args:
            db_path: Path relative to ``/db`` (e.g. ``data/dracor/secrets.xml``).
            body: Document body.
            content_type: ``Content-Type`` header. Defaults to XML.
        """
        url = f"{self.base_url}/rest/db/{db_path.lstrip('/')}"
        data = body.encode("utf-8") if isinstance(body, str) else body
        r = requests.put(url, data=data, headers={"Content-Type": content_type}, auth=self._auth)
        r.raise_for_status()
        return r.status_code

    def get(self, db_path: str, *, auth: tuple[str, str] | None = None) -> requests.Response:
        """GET a document from the database.

        Args:
            db_path: Path relative to ``/db``.
            auth: Optional ``(username, password)`` overriding the configured
                credentials — used to probe whether the admin password is empty.
        """
        url = f"{self.base_url}/rest/db/{db_path.lstrip('/')}"
        credentials = HTTPBasicAuth(*auth) if auth is not None else self._auth
        return requests.get(url, auth=credentials)
