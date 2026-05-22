"""Orchestrator class for a local DraCor stack — the public entry point.

:class:`DraCorSnap` ties together the focused sibling modules — `api`,
`compose`, `corpus`, `bake`, `restore`, `manifest`, `github`, `images`,
`_preflight` — keeping only thin delegating methods plus the stack's own
state (services, loaded corpora, identity).
"""

import logging
import os
import time
import uuid
from datetime import datetime

from requests import ConnectionError, RequestException

# Re-export the API helpers so `from dracor_snap.client import api_get`
# (legacy import path) keeps working while consumers migrate to
# `from dracor_snap.api import api_get`.
from dracor_snap.api import (
    DraCorApi,
    api_delete,
    api_get,
    api_post,
    api_put,
    construct_request_url,
)
from dracor_snap._preflight import check_docker_installed, check_operation_system
from dracor_snap.manifest import labels_to_manifest
from dracor_snap.github import GitHubClient
from dracor_snap import corpus as _corpus
from dracor_snap import bake as _bake
from dracor_snap import compose as _compose
from dracor_snap import restore as _restore
from dracor_snap.registry import CorpusRegistry
from dracor_snap._exist import ExistClient
from dracor_snap.profiles import ProfileRegistry
from dracor_snap.images import (
    get_labels_from_docker_image,
    list_docker_images,
)


"""
Some ideas that have not been implemented yet:

- In parallel to corpora in the DB, the class should keep track of the status, e.g. information, if a play has been 
removed, added, ... so that it is always possible to retrieve a manifest file of a given corpus.
- store a corpus that has been compiled to a git repo, e.g. when adding plays from local, ... this is useful, when 
there are changes necessary that can't be included in DraCor but want to be persisted.
- change metadata of a corpus (there is no API function for this)
- lookup function DraCor - ID to corpusname+playname and vice versa
"""


class DraCorSnap:
    """A local DraCor stack — a snapshottable instance.

    Manage a containerised DraCor stack (api + frontend + metrics + fuseki),
    load corpora into it, and bake the result into a published Docker image
    that can be restored elsewhere.
    """

    # URLs of external DraCor APIs
    __dracor_api_urls = dict(
        production="https://dracor.org/api/v1/",
        staging="https://staging.dracor.org/api/v1/",
    )

    def __init__(self,
                 api_base_url: str = None,
                 api_major_version: str = "v1",
                 username: str = None,
                 password: str = None,
                 name: str = None,
                 description: str = None,
                 github_access_token: str = None,
                 manifest: dict = None,
                 port_offset: int = 0):
        """

        Args:
             api_base_url (str, optional): URL of the local DraCor API. Default is set to http://localhost:8088/api/v1/
             api_major_version (str, optional): Major version number of the DraCor API. Default is set to "v1".
             username (str, optional): Username of the local instance. Default is set to "admin"
             password (str, optional): Password of the admin user of the local instance. Default is set to ""
             name (str, optional): Name of the local instance
             description (str, optional): Description of the local instance
             github_access_token (str, optional): Github Personal Access token used to indentify
                when sending API requests to the GitHub API. Allows for higher rate limit then anonymous requests.
            manifest (dict, optional): Manifest describing a system with pre-loaded corpora
            port_offset (int, optional): Shift every host port of the stack by this
                amount, so it can run alongside another stack (frontend 8088+N,
                api 8080+N, …). Default 0. Ignored when api_base_url is set explicitly.
        """

        # Set a uuid
        self._id = uuid.uuid4()
        logging.debug(f"Generated ID: {self._id}.")

        # A manifest can be supplied to rebuild a whole system later. It is
        # stored, not acted on: constructing a client should not spin up
        # Docker. Call restore_from_manifest() to actually build the system.
        self._pending_manifest = manifest
        if manifest is not None:
            logging.info(
                "Manifest supplied — call .restore_from_manifest() to spin up "
                "the stack and replay its corpora."
            )

        if name is not None:
            logging.debug(f"Set name to: {name}")
            self._name = name
        else:
            self._name = None

        if description is not None:
            logging.debug(f"Set description to: {name}")
            self._description = description
        else:
            self._description = None

        if api_major_version is not None:
            self._api_major_version = api_major_version
        else:
            self._api_major_version = "v1"

        # Port offset — lets a stack run alongside another (see run()).
        self._port_offset = port_offset

        if api_base_url is not None:
            logging.debug(f"Update api_base_url with: {api_base_url}")
            self._api_base_url = api_base_url
        else:
            port = 8088 + port_offset
            if self._api_major_version == "v1":
                self._api_base_url = f"http://localhost:{port}/api/v1/"
            elif self._api_major_version == "v0":
                # this currently works as fallback. Might have to change that here if the default behaviour changes
                self._api_base_url = f"http://localhost:{port}/api/"
            else:
                # this fallback is experimental
                self._api_base_url = f"http://localhost:{port}/{self._api_major_version}/"

        if username is not None:
            logging.debug(f"Update username with: {username}")
            self._username = username
        else:
            logging.debug("Using default username 'admin'.")
            self._username = "admin"

        if password is not None:
            logging.debug(f"Update password with ****")
            self._password = password
        else:
            logging.debug("Using default password: ''.")
            self._password = ""

        # HTTP client bundling base URL + auth + major version. Internal
        # methods (_api_get/post/put/delete) delegate to this; external
        # callers that want raw access can use `snap._api.get(...)` etc.
        self._api = DraCorApi(
            base_url=self._api_base_url,
            major_version=self._api_major_version,
            username=self._username,
            password=self._password,
        )

        logging.info(f"Initialized new DraCorSnap instance: '{self._name}' (ID: {self._id}).")

        # GitHub access token: explicit argument wins; otherwise fall back
        # to the GITHUB_TOKEN environment variable.
        if github_access_token is not None:
            self._github_access_token = github_access_token
            logging.info("Using the supplied GitHub access token.")
        elif os.environ.get("GITHUB_TOKEN"):
            self._github_access_token = os.environ["GITHUB_TOKEN"]
            logging.info("Using GitHub access token from $GITHUB_TOKEN.")
        else:
            self._github_access_token = None
            logging.info("No GitHub access token — set $GITHUB_TOKEN to raise the API rate limit.")

        # GitHub client is built lazily (see the _github property) so commands
        # that never touch GitHub stay quiet.
        self._github_client = None

        # Docker services and the OS / Docker-installed preflight checks are
        # resolved lazily — see _ensure_services(). Constructing a DraCorSnap
        # touches neither Docker nor the network, so a client can be built
        # offline and is cheap to instantiate.
        self._services = None
        self._preflight_done = False

        # docker-compose file
        self._docker_compose_file = None

        # Metadata on loaded corpora
        self._corpora = {}

    # -- public accessors --------------------------------------------------

    @property
    def api_base_url(self) -> str:
        """Base URL of the local DraCor API (no trailing slash)."""
        return self._api_base_url.rstrip("/")

    @property
    def frontend_url(self) -> str:
        """URL of the DraCor frontend (the API is proxied beneath it)."""
        return self._api_base_url.split("/api")[0].rstrip("/")

    @property
    def services(self) -> dict:
        """The detected stack services (api/frontend/metrics/triplestore).

        Detection runs lazily on first access (``docker ps``, scoped to this
        instance's compose project); values are ``None`` for services not
        currently detected.
        """
        return self._ensure_services()

    @property
    def _github(self) -> GitHubClient:
        """Lazily-constructed GitHub client.

        Built on first use so commands that never touch GitHub (``load``,
        ``list-corpora``, ``status`` …) don't emit GitHub-related logging.
        """
        if self._github_client is None:
            self._github_client = GitHubClient(self._github_access_token)
        return self._github_client

    def _prepare_system_metadata(self) -> dict:
        """Helper funtion to prepare metadata on running system"""

        metadata = dict(
            id=str(self._id)
        )

        if self._name:
            metadata["name"] = self._name

        if self._description:
            metadata["description"] = self._description

        now = datetime.now()
        metadata["timestamp"] = now.isoformat()

        return metadata

    def get_manifest(self):
        """Get manifest of the running system"""

        manifest = dict(
            version="v1",
            system=self._prepare_system_metadata(),
            services=self.services,
            corpora=self._corpora
            )

        # Add additional information to the api service
        api_info = self.get_api_info()
        if "version" in api_info:
            if "api" in self._services:
                manifest["services"]["api"]["version"] = api_info["version"]

        if "existdb" in api_info:
            if "api" in self._services:
                manifest["services"]["api"]["existdb"] = api_info["existdb"]

        # add number of plays to corpora
        try:
            corpora_metrics = self._get_corpora_metrics_for_manifest()
        except:
            logging.debug("Retrieving metrics of corpora failed.")
            corpora_metrics = dict()

        #logging.debug(corpora_metrics)

        for corpus_metrics_key in corpora_metrics.keys():
            if corpus_metrics_key in manifest["corpora"]:
                corpus_metrics = corpora_metrics[corpus_metrics_key]
                if "num_of_plays" in corpus_metrics:
                    manifest["corpora"][corpus_metrics_key]["num_of_plays"] = int(corpus_metrics["num_of_plays"])

        return manifest

    def _api_get(self, **kwargs):
        """GET against the local instance.

        A non-2xx response or an unreachable host (both raised by ``api_get``
        as a ``requests.RequestException``) is surfaced as a ``ConnectionError``
        — that is what ``_wait_for_api_connection`` retries on, since the
        eXist DB may still be booting.
        """
        try:
            return self._api.get(**kwargs)
        except RequestException as err:
            logging.debug(f"API GET failed: {err}")
            raise ConnectionError("Can not establish connection.") from err

    def _wait_for_api_connection(self, max_retries: int = 36) -> bool:
        """Helper function to periodically check connection to DraCor API"""
        connection = False
        attempts = max_retries

        while connection is False:
            try:
                self.get_api_info()
                connection = True
            except ConnectionError:
                attempts = attempts - 1
                logging.debug(f"Connection not successful. Will retry in 5 seconds. {str(attempts)} attempts left.")
                time.sleep(5)
            if attempts <= 0:
                logging.debug(f"Can not connect to API after {max_retries}. Giving up.")
                return False

        return True

    def _api_post(self, data, **kwargs):
        """POST against the local instance."""
        logging.debug(kwargs)
        return self._api.post(data, **kwargs)

    def _api_put(self, data, **kwargs):
        """PUT against the local instance."""
        logging.debug(kwargs)
        return self._api.put(data, **kwargs)

    def _api_delete(self, **kwargs):
        """DELETE against the local instance."""
        logging.debug(kwargs)
        return self._api.delete(**kwargs)

    def _github_api_get(self, api_call: str = None, url: str = None,
                         headers: dict = None, parse_json: bool = True, **kwargs):
        """GET against the GitHub API. Delegates to dracor_snap.github.GitHubClient."""
        return self._github.get(path=api_call, url=url, headers=headers, parse_json=parse_json)

    def _check_docker_installed(self) -> bool:
        """Thin instance-method shim; delegates to dracor_snap._preflight."""
        return check_docker_installed()

    def _check_operation_system(self) -> str:
        """Thin instance-method shim; delegates to dracor_snap._preflight."""
        return check_operation_system()

    def list_docker_images(self):
        """List local Docker images. Delegates to dracor_snap.images."""
        return list_docker_images()

    def get_labels_from_docker_image(self, id: str) -> dict:
        """Extract labels from a docker image. Delegates to dracor_snap.images.

        Args:
            id (str): ID or tag of the image.
        """
        return get_labels_from_docker_image(id)

    def _docker_labels_to_manifest(self, labels: dict):
        """Convert image labels back to a manifest. Delegates to dracor_snap.manifest."""
        return labels_to_manifest(labels)

    def create_manifest(self, image: str = None) -> dict:
        """

        Args:
            image: ID of a DraCorSnap docker image

        Returns:
            dict: Manifest describing DraCor system

        """
        if image is not None:
            logging.debug(f"Generating manifest from docker labels of image {image}.")
            image_labels = self.get_labels_from_docker_image(id=image)
            return self._docker_labels_to_manifest(image_labels)

    def list_docker_containers(self, only_running: bool = False) -> list:
        """List Docker containers. Delegates to dracor_snap.compose."""
        return _compose.list_containers(only_running=only_running)

    #: Canonical service slots of a DraCor stack.
    _SERVICE_SLOTS = ("api", "frontend", "metrics", "triplestore")

    def _run_preflight_once(self) -> None:
        """Run the OS + Docker-installed checks once, before the first Docker op.

        Moved out of ``__init__`` so constructing a client is side-effect free;
        the checks fire on the first operation that actually needs Docker.
        """
        if not self._preflight_done:
            self._check_operation_system()
            self._check_docker_installed()
            self._preflight_done = True

    def _ensure_services(self) -> dict:
        """Return the service map, detecting running containers on first access.

        Construction touches no Docker; the first read of :attr:`services`
        (or any Docker operation) triggers detection.
        """
        if self._services is None:
            self._detect_docker_services()
        return self._services

    def _detect_docker_services(self) -> None:
        """Detect running stack services by image. Delegates to dracor_snap.compose.

        Scoped to this instance's compose project (``self._name``) so two
        stacks running side by side stay distinct. Merges newly-detected
        services into ``self._services`` without clobbering any registered
        manually via :meth:`set_service`.
        """
        self._run_preflight_once()
        if self._services is None:
            self._services = {name: None for name in self._SERVICE_SLOTS}
        detected = _compose.detect_services(
            self._api_major_version, project=_compose.project_name(self._name)
        )
        for name, svc in detected.items():
            if svc is not None:
                self._services[name] = svc

    def run(self, compose_file: str = None, url: str = None) -> bool:
        """Run a stack of DraCor services.

        If neither ``compose_file`` nor ``url`` is given, a bundled default
        compose file is fetched. Returns True once the API becomes reachable.

        Args:
            compose_file (str, optional): Path to a docker compose file.
            url (str, optional): URL of a compose file.
        """
        stack = _compose.project_name(self._name)
        _compose.compose_up(
            stack, compose_file=compose_file, url=url, port_offset=self._port_offset
        )
        if compose_file is not None:
            self._docker_compose_file = compose_file

        self._detect_docker_services()

        logging.info("Trying to connect to the local DraCor API. This can take some time ...")
        if self._wait_for_api_connection() is False:
            logging.warning(f"Can not establish API connection. Tested with '{self._api_base_url}info'.")
            return False
        logging.info(f"DraCor API can be reached at '{self._api_base_url}'.")
        return True

    def stop(self, container: str = None, service: str = None) -> bool:
        """Stop the whole stack, or a single container/service.

        Stops containers (they can be restarted); use :meth:`down` to also
        remove them and the data volumes. Returns True if anything stopped.
        """
        if container is not None and service is None:
            _compose.stop_container(container)
            logging.debug(f"Stopping container {container}.")
            return True
        if service is not None and container is None:
            svc = self.services.get(service)
            if not svc:
                logging.warning(f"Service '{service}' is not running.")
                return False
            _compose.stop_container(svc["container"])
            logging.info(f"Stopping service '{service}' running as container {svc['container']}.")
            return True
        stopped = _compose.stop_services(self.services)
        if stopped == 0:
            logging.warning("No running DraCor services detected — nothing to stop.")
        return stopped > 0

    def down(self, volumes: bool = False) -> bool:
        """Tear the stack down.

        Without ``volumes``, stops the detected service containers (works by
        image — robust). With ``volumes``, runs ``docker compose down -v`` to
        remove the containers *and* the data volumes (a full reset; the stack
        must have been started under this instance's compose project name).
        """
        if volumes:
            return _compose.compose_down(_compose.project_name(self._name), volumes=True)
        return self.stop()

    def set_service(self,
                    name: str,
                    container: str,
                    image: str = None) -> dict:
        """Register a service (docker container) with the client

        Args:
            name (str): Name of the service (one of "api","frontend","metrics","triplestore")
            container (str): ID of the docker container running the service
            image (str, optional): Name/Tag of the image the container is based on

        Returns:
            dict: data on the service
        """
        if name not in ["api", "frontend", "metrics", "triplestore"]:
            logging.warning(f"Registering a non-canonical service: {name}")

        if self._services is None:
            self._services = {slot: None for slot in self._SERVICE_SLOTS}

        if self._services[name] is None:
            self._services[name] = dict(container=container)
        else:
            self._services[name]["container"] = container

        if image is not None:
            self._services[name]["image"] = image

        return self._services[name]

    def _get_corpora_metrics_for_manifest(self) -> dict:
        """Helper Function to extract some data from the corpus metrics to be included in the manifest
        Currently, only the number of plays "num_of_plays" is included
        """
        corpora = self._api_get(method="corpora?include=metrics")
        logging.debug("Retrieved corpus metrics")
        # logging.debug(corpora)

        metrics = dict()

        for item in corpora:
            corpus = dict()
            if "metrics" in item:
                if "plays" in item["metrics"]:
                    corpus["num_of_plays"] = item["metrics"]["plays"]
                # only if it has metrics
                metrics[item["name"]] = corpus

        return metrics

    def create_compose_file(self, file_name: str = None) -> str:
        """Write the current service configuration as a compose file.

        Delegates to dracor_snap.compose. Returns the path written.
        """
        return _compose.write_compose_file(
            self.services,
            name=self._name,
            instance_id=str(self._id),
            file_name=file_name,
        )

    def get_api_info(self):
        """Should be able to load the info from the /info endpoint and store eXist-DB Version and API version.
        """
        return self._api_get()

    def list_corpora(self) -> list:
        """List corpora currently loaded in the local instance.

        Returns the ``/corpora`` API listing — a list of dicts, each with
        at least a ``name`` field (and ``title``, ``metrics`` if available).
        """
        return self._api_get(method="corpora")

    def _exist_client(self) -> ExistClient:
        """Build an :class:`~dracor_snap._exist.ExistClient` for this stack's
        eXist-db server (port 8080) — used by the bake-time sanitisation pass."""
        from urllib.parse import urlparse

        host = urlparse(self._api_base_url).hostname or "localhost"
        return ExistClient(f"http://{host}:8080/exist", self._username, self._password)

    def bake(self,
             tag: str,
             *,
             profile_name: str = "latest",
             platforms=("linux/amd64", "linux/arm64"),
             push: bool = False,
             sanitize: bool = True) -> dict:
        """Bake the running stack into a self-describing, reproducible image.

        Sanitises the eXist data dir, captures per-corpus provenance,
        assembles the manifest, and builds the image with ``docker buildx``.
        The provenance manifest is embedded in the image's Docker labels.
        See :mod:`dracor_snap.bake`.

        Args:
            tag: Image tag to build (e.g. ``me/my-dracor:v1``).
            profile_name: Stack profile for the image's bundled runtime compose.
            platforms: Target platforms for a ``push`` build.
            push: Push a multi-arch image, or build a local single-arch one.
            sanitize: Run the pre-bake sanitisation pass (recommended).

        Returns:
            Build metadata (tag, platforms, corpora, manifest size).
        """
        services_map = self.services
        api_svc = services_map.get("api") or {}
        container = api_svc.get("container")
        if not container:
            raise _bake.BakeError("no running api container detected — is the stack up?")
        base_image = api_svc.get("image") or "dracor/api:1.3.0"

        api_info = self.get_api_info()
        services = {
            "api": {
                "image": tag,
                "base-image": base_image,
                "version": api_info.get("version", ""),
                "existdb": api_info.get("existdb", ""),
            }
        }
        for name in ("frontend", "metrics", "triplestore"):
            svc = services_map.get(name)
            if svc and svc.get("image"):
                services[name] = {"image": svc["image"]}

        return _bake.bake_image(
            tag=tag,
            api=self._api,
            exist=self._exist_client(),
            container=container,
            base_image=base_image,
            services=services,
            profile=ProfileRegistry().load(profile_name),
            system_name=self._name or "dracor-snap snapshot",
            system_description=self._description
            or "A DraCor snapshot baked with dracor-snap.",
            platforms=tuple(platforms),
            push=push,
            do_sanitize=sanitize,
        )

    def restore_from_manifest(self,
                              manifest_source=None,
                              *,
                              profile_name: str = None,
                              compose_file: str = None,
                              verify: bool = True) -> dict:
        """Rebuild this system from a manifest — the inverse of :meth:`bake`.

        Spins up a fresh DraCor stack and replays every corpus load recorded
        in the manifest, reconstructing the system. The manifest may be a
        dict, a path to a manifest JSON file, or a baked image tag (its
        ``org.dracor.manifest`` label is read). With no argument the manifest
        passed to the constructor is used. See :mod:`dracor_snap.restore`.

        Args:
            manifest_source: A manifest dict, a manifest ``.json`` path, or a
                baked image tag. Defaults to the constructor's ``manifest``.
            profile_name: Stack profile for the fresh stack. Default: auto-
                select the profile matching the manifest's api base-image.
            compose_file: A compose file to use instead of a bundled profile.
            verify: Verify the restored stack against the manifest afterwards.

        Returns:
            A report dict: ``manifest``, ``compose``, ``replay``, ``snap`` and
            (when ``verify``) ``verification``.

        Raises:
            RestoreError: if no manifest is available, or the stack fails to
                come up.
        """
        if manifest_source is None:
            manifest_source = self._pending_manifest
        if manifest_source is None:
            raise _restore.RestoreError(
                "no manifest given — pass one to restore_from_manifest() or to "
                "the DraCorSnap(manifest=...) constructor"
            )
        return _restore.restore_system(
            self,
            manifest_source,
            profile_name=profile_name,
            compose_file=compose_file,
            verify=verify,
        )

    def remove_corpus(self, corpusname: str = None):
        """Remove a corpus from the local instance"""

        assert corpusname, "Providing a corpusname is mandatory."

        logging.debug(f"Removing corpus {corpusname}")

        delete_status = self._api_delete(corpusname=corpusname,
                                          username=self._username,
                                          password=self._password)
        if delete_status == 200:
            logging.info(f"Removed corpus {corpusname}.")
            # TODO: this should be reflected in self._corpora
            return True

        if delete_status == 404:
            logging.warning(f"Could not remove corpus {corpusname}. No such corpus.")
            return False
        else:
            logging.debug(f"Server returned status code: {str(delete_status)}.")
            logging.info(f"Could not remove corpus {corpusname}.")
            False

    def remove_play_from_corpus(self,
                                corpusname: str = None,
                                playname: str = None):
        """Remove a play from a corpus

        Args:
            corpusname (str): Identifier "corpusname" the play is contained in.
            playname (str): Identifier "playname" of a play.
            TODO: could add check to see if play is removed?
        """
        assert corpusname is not None, "Providing a corpusname is mandatory."
        assert playname is not None, "Providing a playname is mandatory."

        remove_status = self._api_delete(corpusname=corpusname, playname=playname)
        if remove_status == 200:
            logging.info(f"Removed play {playname} from corpus {corpusname}.")
            # TODO: this should be reflected in self._corpora
            return True
        if remove_status == 404:
            logging.warning(f"No such play {playname} in {corpusname}.")
            return False
        else:
            logging.debug(f"Unknown error code returned by delete operation: {str(remove_status)}")
            return False

    def load_corpus(self, name: str, branch: str = "main") -> bool:
        """Load a known DraCor corpus the native way.

        Resolves ``name`` to a GitHub repository via the DraCor corpus
        registry, then registers its ``corpus.xml`` and triggers the API's
        own loader (whole corpus, current HEAD). For commit-pinning,
        play-level filtering, or assembling a corpus from several sources,
        use :meth:`load_corpus_from_repo` / :meth:`load_corpus_from_api` /
        :meth:`load_corpus_from_files` instead.

        Args:
            name: Corpus name, e.g. ``"ger"``.
            branch: Branch to read ``corpus.xml`` from. Defaults to ``"main"``.

        Returns:
            True if the load was triggered successfully.
        """
        registry = CorpusRegistry()
        registry.fetch()
        entry = registry.by_name(name)
        if entry is None:
            raise ValueError(f"corpus {name!r} not found in the DraCor registry")

        result = _corpus.load_corpus_native(
            self._api, name, entry.owner, entry.repo_name, branch
        )
        _corpus.merge_source(self._corpora, name, result["source_key"], result["source"])
        return result["loaded"]

    @staticmethod
    def _resolve_target(as_name, into):
        """Map the (as_name, into) CLI pair to a (corpus_name, create) tuple."""
        if as_name and into:
            raise ValueError("pass either as_name (create) or into (append), not both")
        if into:
            return into, False
        return as_name, True

    def load_corpus_from_repo(self,
                              repo: str,
                              owner: str = "dracor-org",
                              as_name: str = None,
                              into: str = None,
                              commit: str = None,
                              branch: str = "main",
                              exclude: list = None,
                              include: list = None,
                              data_folder: str = "tei",
                              corpus_metadata: dict = None) -> bool:
        """Load a corpus by walking a GitHub repo client-side.

        Unlike :meth:`load_corpus`, this fetches and pushes the TEI files
        itself — which is what makes ``commit`` pinning and ``include`` /
        ``exclude`` filtering possible. Pass ``as_name`` to create a new
        corpus, or ``into`` to append this repo as another source of an
        existing one. See :mod:`dracor_snap.corpus`.

        Returns:
            True if every selected play loaded without error.
        """
        corpus_name, create = self._resolve_target(as_name, into)
        result = _corpus.load_corpus_from_repo(
            self._api,
            self._github,
            owner=owner,
            repo=repo,
            corpus_name=corpus_name,
            create=create,
            commit=commit,
            branch=branch,
            exclude=exclude,
            include=include,
            data_folder=data_folder,
            corpus_metadata=corpus_metadata,
        )
        _corpus.merge_source(
            self._corpora, result["corpusname"], result["source_key"], result["source"]
        )
        return len(result["errors"]) == 0

    def load_corpus_from_api(self,
                             source_corpus: str,
                             source_api_url: str = None,
                             as_name: str = None,
                             into: str = None,
                             exclude: list = None,
                             include: list = None) -> bool:
        """Load a corpus by copying plays from another running DraCor API.

        Pass ``as_name`` to create a new corpus, or ``into`` to append this
        API slice as another source of an existing one.

        Returns:
            True if every selected play loaded without error.
        """
        corpus_name, create = self._resolve_target(as_name, into)
        result = _corpus.load_corpus_from_api(
            self._api,
            source_corpus,
            source_api_url=source_api_url,
            corpus_name=corpus_name,
            create=create,
            exclude=exclude,
            include=include,
        )
        _corpus.merge_source(
            self._corpora, result["corpusname"], result["source_key"], result["source"]
        )
        return len(result["errors"]) == 0

    def load_corpus_from_files(self,
                               directory: str,
                               as_name: str = None,
                               into: str = None,
                               corpus_metadata: dict = None) -> bool:
        """Load a corpus from a local directory of TEI files.

        Pass ``as_name`` to create a new corpus, or ``into`` to append the
        directory as another source of an existing one. One of the two is
        required (there is no metadata to derive a name from).

        Returns:
            True if every play loaded without error.
        """
        corpus_name, create = self._resolve_target(as_name, into)
        if corpus_name is None:
            raise ValueError("load_corpus_from_files needs as_name or into")
        result = _corpus.load_corpus_from_files(
            self._api,
            directory,
            corpus_name,
            create=create,
            corpus_metadata=corpus_metadata,
        )
        _corpus.merge_source(
            self._corpora, result["corpusname"], result["source_key"], result["source"]
        )
        return len(result["errors"]) == 0

