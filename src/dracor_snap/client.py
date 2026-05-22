"""Orchestrator class for a local DraCor stack — the public entry point.

Phase 2 (in progress): pieces are being extracted into focused sibling
modules (`api.py`, `_preflight.py`, `manifest.py`, `github.py`, `images.py`).
This file is shrinking accordingly.
"""

import requests, json
from requests.auth import HTTPBasicAuth
from requests import ConnectionError
import logging
import uuid
import os
from xml.etree.ElementTree import ParseError
from xml.etree import ElementTree as ET
import base64
import subprocess
import yaml
from datetime import datetime
import time
import hashlib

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
from dracor_snap.manifest import (
    format_labels_for_docker_commit,
    labels_to_manifest,
    manifest_to_labels,
)
from dracor_snap.github import GitHubClient
from dracor_snap.github import latest_commit_hash as _gh_latest_commit_hash
from dracor_snap.github import list_plays_in_repo as _gh_list_plays_in_repo
from dracor_snap import corpus as _corpus
from dracor_snap import bake as _bake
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
                 manifest: dict = None):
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

        if api_base_url is not None:
            logging.debug(f"Update api_base_url with: {api_base_url}")
            self._api_base_url = api_base_url
        else:
            if self._api_major_version == "v1":
                self._api_base_url = "http://localhost:8088/api/v1/"
            elif self._api_major_version == "v0":
                # this currently works as fallback. Might have to change that here if the default behaviour changes
                self._api_base_url = "http://localhost:8088/api/"
            else:
                # this fallback is experimental
                self._api_base_url = f"http://localhost:8088/{self._api_major_version}/"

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

        if self._test_api_connection() is True:
            logging.info(f"Local DraCor API is available at {self._api_base_url}.")
        else:
            logging.warning(f"Local DraCor API is not available at {self._api_base_url}.")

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

        # Check for the Operation System. Will output a Warning if working on Windows ;)
        self._check_operation_system()

        # Check if Docker is installed. Will issue a warning if not
        self._check_docker_installed()

        # Docker services
        # Initially assume, that there are no services running, but try to locate them in the next step
        self._services = dict(
            api=None,
            frontend=None,
            metrics=None,
            triplestore=None
        )

        # Try to detect running docker services
        self._detect_docker_services()

        # List of images to push to dockerhub when calling the method
        self._images_to_be_pushed = []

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

        Values are ``None`` for services not currently detected.
        """
        return self._services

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
            services=self._services,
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
        """GET against the local instance. Translates the legacy AssertionError
        (raised by api_get on non-200) into ConnectionError, since that's what
        _test_api_connection and _wait_for_api_connection catch.
        Phase 4 will replace with HTTPError from response.raise_for_status."""
        try:
            return self._api.get(**kwargs)
        except AssertionError as err:
            # eXist-DB might not be ready yet (502).
            logging.debug(f"Caught exception: {str(err)}.")
            raise ConnectionError("Can not establish connection.")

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

    def _test_api_connection(self):
        """Test if local DraCor API is available."""
        try:
            self._api_get()
            return True
        except ConnectionError:
            logging.debug("No API connection.")
            return False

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

    def list_docker_containers(self,
                               only_running: bool = False) -> list:
        """

        Args:
            only_running (bool): Filter on running containers. Defaults to False

        Returns:
            list: Containers
        """
        if only_running is True:
            operation = subprocess.run(["docker", "ps", "--format", '{{json . }}'], capture_output=True)
        else:
            operation = subprocess.run(["docker", "ps", "-a", "--format", '{{json . }}'], capture_output=True)

        items = operation.stdout.decode("utf-8").split("\n")

        containers = []
        for item in items:
            if item != "":
                container = json.loads(item)
                containers.append(container)

        return containers

    def _detect_single_docker_service(self,
                                       name: str,
                                       expected_image: str,
                                       containers: list = None
                                       ):
        """Detect a single running Docker service based on the image used. We assume, that
        the containers are build with the standard images, e.g. dracor/dracor-api, ... and that we can filter
        for that.

        Args:
            name (str): Common name of the service, e.g. "api", "frontend", "tiplestore", "metrics"
            expected_image (str): Filter the containers by image. We look for the standard images, e.g.
                "dracor/dracor-api"
            containers (list, optional): A list of containers that will be filtered based on the expected_image
        """

        if containers is None:
            # if not set, get the running containers
            containers = self.list_docker_containers(only_running=True)

        container = list(filter(lambda item: f"{expected_image}" in item["Image"], containers))

        if len(container) == 0:
            logging.warning(f"Could not detect a running Docker container derived from a {expected_image} image.")
        elif len(container) == 1:
            container_id = container[0]["ID"]
            image = container[0]["Image"]
            logging.info(f"Found {expected_image} container with ID {container_id}. Image is: {image}")

            if self._services[name] is None:
                self.set_service(name=name, container=container_id, image=image)
            else:
                if "container" in self._services[name]:
                    if self._services[name]["container"] == container_id:
                        logging.debug(f"Container {name} already registered.")
                    else:
                        logging.warning(f"A different Docker container (ID: {self._services[name]['container']}) is"
                                        f" already registered as service {name}.")
                        logging.debug(f"Already registered container: {self._services[name]['container']}.")
                        logging.debug(f"Container that should be registered now: {container_id}.")

        else:
            logging.warning(f"Found {len(container)} running Docker containers derived from a '{expected_image}' "
                            f"image. Can not automatically detect if it is the database that shall be used. "
                            f"Set the container manually!")

    def _detect_docker_services(self):
        """Helper function to detect running services.

        can do this based on the image or the port?
         e.g. 'Ports': '0.0.0.0:8080->8080/tcp', (Port would probably be the better option for API/frontend)
        Ideally only one container would be running. This would be the container to work with."""

        running_containers = self.list_docker_containers(only_running=True)
        if len(running_containers) == 0:
            logging.debug("No running Docker containers found.")
        else:
            logging.debug(f"Detected {len(running_containers)} running Docker containers.")
            # logging.debug(running_containers)

        # Changed this here for the new repositories on DockerHub (used to be dracor/dracor-api, ...)
        expected_service_images = dict(
            api="dracor/api",
            frontend="dracor/frontend",
            metrics="dracor/metrics",
            triplestore="dracor/fuseki"
        )

        expected_service_images_legacy = dict(
            api="dracor/dracor-api",
            frontend="dracor/dracor-frontend",
            metrics="dracor/dracor-metrics",
            triplestore="dracor/dracor-fuseki"
        )

        if self._api_major_version == "v0":
            for service_name in expected_service_images_legacy.keys():
                self._detect_single_docker_service(name=service_name,
                                                    expected_image=expected_service_images[service_name],
                                                    containers=running_containers)
        else:
            for service_name in expected_service_images.keys():
                self._detect_single_docker_service(name=service_name,
                                                    expected_image=expected_service_images[service_name],
                                                    containers=running_containers)

        # API/eXist could also be derived from dracor/stable-dracor:{tag} this should be also checked
        if self._services["api"] is None:
            self._detect_single_docker_service(name="api",
                                                expected_image="dracor/stable-dracor",
                                                containers=running_containers)

    def _run_services_with_docker_compose(self,
                                           compose_file: str = None,
                                           url: str = None,
                                           fetch_default_compose: bool = False):
        """Run services with a docker compose file. Can use either a local compose file or use one that is
        downloaded from a URL.

        Args:
            compose_file (str, optional): Path to a compose file.
            url (str, optional): URL to a compose file.
            fetch_default_compose (bool, optional): Flag to trigger fetching default docker compose file from GitHub.
                Defaults to False
        """
        if self._name:
            stack_name = self._name
        else:
            stack_name = "dracor-snap"

        if compose_file is None:

            if url is not None:
                r = requests.get(url=url)
                if r.status_code == 200:
                    logging.debug(f"Downloaded file from {url}. Will try stating services based on this file.")
                    compose_file_raw = r.text
                else:
                    logging.warning(f"Can not download file from {url}. Check provided URL or internet connection.")

            elif fetch_default_compose is True:
                # This happens if nothing is specified!
                compose_file_raw = self._get_default_docker_compose()

            else:
                logging.warning(f"No compose file specified. Can not run services.")

            compose_file_bytes = bytes(compose_file_raw, "utf-8")

            operation = subprocess.run(["docker",
                                        "compose",
                                        "-p",
                                        f"{stack_name}",
                                        "-f",
                                        "-",
                                        "up",
                                        "-d"], input=compose_file_bytes)

            logging.info(f"Started with downloaded docker compose file.")

        elif compose_file is not None:

            operation = subprocess.run(["docker",
                                        "compose",
                                        "-p",
                                        f"{stack_name}",
                                        "-f",
                                        compose_file,
                                        "up",
                                        "-d"])
            logging.debug(f"Started with docker compose file {compose_file}")
            self._docker_compose_file = compose_file

            return True

        else:
            logging.warning("Can not start containers. Compose file not specified.")

    def _get_default_docker_compose(self):
        """Helper function to get a docker compose file to run an empty stack with. This is a fallback
        to make running a local instance easy.
        TODO: rework this method
        """
        # The default URL of the compose file is hardcoded. It might be necessary to use different configurations
        # depending on the operation-system.
        # For testing purposes added a URL to my development-fork, will shift this back to the DraCor GitHub later
        url = "https://raw.githubusercontent.com/ingoboerner/stable-dracor/api_v1/configurations/compose.fullstack.v1.empty.yml"

        r = requests.get(url=url)
        if r.status_code == 200:
            compose_file = r.text
            logging.info(f"Fetched default compose file (configuration) from {url}.")
            return compose_file
        else:
            logging.warning(f"Could not retrieve compose file. Server returned status code {str(r.status_code)}.")

    def run(self,
            compose_file: str = None,
            url: str = None) -> bool:
        """Run a stack of DraCor Services.
            If no compose file is provided, a compose file will be fetched from the project repository on Github.

        Args:
            compose_file (str, optional): Path to a docker compose file that defines the services
            url (str, optional): URL of a compose file

        Returns:
            bool: True if successful.
        """
        if compose_file is None and url is None:
            self._run_services_with_docker_compose(fetch_default_compose=True)
        elif url is not None:
            self._run_services_with_docker_compose(url=url)
        elif compose_file is not None:
            self._run_services_with_docker_compose(compose_file=compose_file)

        # Try to detect running docker services
        self._detect_docker_services()

        # this will try to get the API info, try 10 times, wait 5 seconds between the attempts; if
        # a connection can be established it will return true
        logging.info("Trying to connect to the local DraCor API. This can take some time ...")
        api_connection_status = self._wait_for_api_connection()

        if api_connection_status is False:
            logging.warning(f"Can not establish API connection. Tested with '{self._api_base_url}info'.")
            return False
        else:
            logging.info(f"DraCor API can be reached at '{self._api_base_url}'.")
            return True

    def _stop_docker_container_by_id(self, container_id:str):
        """Helper Function to stop a single Docker container identified by its ID"""
        stop_operation = subprocess.run(["docker", "stop", f"{container_id}"])

    def _stop_docker_stack(self) -> int:
        """Stop every detected service container. Returns the number stopped.

        Works off the services detected in ``__init__`` (``_detect_docker_services``),
        so it does not need a compose file — a freshly constructed instance
        (as the CLI builds for ``down``) can still stop a running stack.
        """
        stopped = 0
        for name, svc in self._services.items():
            if not svc or "container" not in svc:
                continue
            self._stop_docker_container_by_id(svc["container"])
            logging.info(f"Stopped {name} container '{svc['container']}'.")
            stopped += 1
        return stopped

    def stop(self,
             container: str = None,
             service: str = None
             ) -> bool:
        """Stop the whole stack, or a single container/service.

        Returns True if anything was stopped.
        """
        if container is not None and service is None:
            self._stop_docker_container_by_id(container)
            logging.debug(f"Stopping container {container}.")
            return True
        if service is not None and container is None:
            svc = self._services.get(service)
            if not svc:
                logging.warning(f"Service '{service}' is not running.")
                return False
            self._stop_docker_container_by_id(svc["container"])
            logging.info(f"Stopping service '{service}' running as container {svc['container']}.")
            return True
        stopped = self._stop_docker_stack()
        if stopped == 0:
            logging.warning("No running DraCor services detected — nothing to stop.")
        return stopped > 0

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

    def _create_docker_image_labels(self,
                                     service: str = "api",
                                     this_image: str = None,
                                     base_image: str = None):
        """Build the ``LABEL key="value" ...`` string for ``docker commit -c``.

        Delegates the flattening to dracor_snap.manifest.

        Args:
            service: Service the image is created for. Defaults to "api".
            this_image: Tag of the new image.
            base_image: Tag of the canonical image the new one is based on.
        """
        label_data = manifest_to_labels(
            self.get_manifest(),
            service=service,
            this_image=this_image,
            base_image=base_image,
        )
        return format_labels_for_docker_commit(label_data)

    def create_docker_image_of_service(self,
                                       service: str = "api",
                                       image_namespace: str = "dracor",
                                       image_name: str = "stable-dracor",
                                       image_tag: str = None,
                                       commit_message: str = None,
                                       update_services: bool = True):
        """Create a Docker image of one of the services, normally the dracor-api container.

        Args:
            service (str, optional): Name of the service to create an image of. Defaults to "api", but could be
                any of self._services.
            image_namespace (str, optional): Namespace the docker image will be added to. Defaults to "dracor".
            image_name (str, optional): Name of the image. Defaults to "stable-dracor"
            image_tag (str, optional): Tag of the image. This must be supplied if using dracor/stable-dracor.
                Defaults to id of the running system (not recommended to use).
            commit_message (str, optional): Commit message that will be used in the docker commit command.
            update_services (bool, optional): Replace the image in services with the newly created image.
                Defaults to True.
        """
        service_info = self._services[service]
        logging.debug(f"Creating image of service '{service}'.")

        container_id = service_info["container"]
        containers = self.list_docker_containers()

        container_data = list(filter(lambda item: item["ID"] == container_id, containers))[0]
        # logging.debug(container_data)
        container_state = container_data["State"]
        logging.debug(f"Container {container_id} is in state: {container_state}.")

        if container_state == "running" and service == "api":
            logging.warning("The dracor-api container is running. There might be issues with the image, if it is"
                            " create from a running container. Consider stopping it before creating the image.")

        """
        # make a clean shutdown of the eXist-DB container
        # on shutting down the database with xmlrpc see https://exist-db.org/exist/apps/doc/devguide_xmlrpc
        import xmlrpc.client
        s = xmlrpc.client.ServerProxy('http://localhost:8080/exist/xmlrpc')
        s.shutdown()
        """

        # TODO: Must test with Capek thing if it causes problems when committing a running container

        if "image" in self._services[service]:
            old_image = self._services[service]["image"]
        else:
            old_image = None

        if image_tag is None:
            image_tag = self._id

        new_image = f"{image_namespace}/{image_name}:{image_tag}"

        if commit_message is None:
            commit_message = "Create image with StableDraCor client"

        labels = self._create_docker_image_labels(service=service,
                                                   base_image=old_image,
                                                   this_image=new_image)

        commit_operation = subprocess.run([
            "docker",
            "commit",
            "-m",
            f'"{commit_message}"',
            "-c",
            f"{labels}",
            container_id,
            new_image],
            capture_output=True)

        new_image_sha = commit_operation.stdout.decode("utf-8")

        self._images_to_be_pushed.append(new_image)

        logging.info(f"Committed container {container_id} as {new_image}. Image identifier {new_image_sha}.")

        if update_services is True:
            self._services[service]["image"] = new_image
            logging.debug(f"Updated services. Image {new_image} is set as service '{service}'.")

    def publish_docker_image(self,
                             user: str = None,
                             password: str = None,
                             logout: bool = True):
        """Push an image e.g. to Dockerhub
        Args:
            user (str, optional): Username on Dockerhub
            password (str, optional): Password on Dockerhub
            logout (bool, optional): Logout from docker after pushing the image
        """
        # docker login --username foo --password-stdin

        if user is not None and password is not None:
            password_bytes = bytes(password, "utf-8")
            login_operation = subprocess.run(
                ["docker", "login", "--username", f"{user}", "--password-stdin"], input=password_bytes, capture_output=True)
            logging.debug("Tried logging in to DockerHub: ")
            logging.debug(login_operation.stdout.decode("utf-8"))

        logging.debug(f"Following images will be pushed: {', '.join(self._images_to_be_pushed)}.")

        for image in self._images_to_be_pushed:
            push_operation = subprocess.run(["docker", "push", f"{image}"])

        logging.debug("Pushed images to DockerHub.")
        # reset
        self._images_to_be_pushed = []

        if logout is True:
            logout_operation = subprocess.run(["docker", "logout"])
            logging.debug("Logged user out of Dockerhub.")

    def create_compose_file(self,
                            file_name: str = None):
        """Write the current configuration as a compose file

        Args:
            filename (str, optional): Overwrite the filename. Default will include self._name if available, else
                self._id.

        TODO: There is a lot of things hardcoded.. Better integrate self._services and the compose file
        """
        compose_file = dict(
            services={}
        )

        for key in self._services.keys():
            compose_file["services"][key] = {}
            compose_file["services"][key]["image"] = self._services[key]["image"]

            # This is currently hardcoded, maybe this should fetch these parts from the running system?

            if key == "api":

                compose_file["services"][key]["environment"] = [
                    "DRACOR_API_BASE=http://localhost:8088/api",
                    "EXIST_PASSWORD ="
                ]

                compose_file["services"][key]["ports"] = [
                    "8080:8080"
                ]

                compose_file["services"][key]["depends_on"] = [
                    "triplestore",
                    "metrics"
                ]

            elif key == "metrics":

                compose_file["services"][key]["ports"] = [
                    "8030:8030"
                ]

            elif key == "frontend":

                compose_file["services"][key]["environment"] = [
                    "DRACOR_API=http://api:8080/exist/restxq"
                ]

                compose_file["services"][key]["ports"] = [
                    "8088:80"
                ]

                compose_file["services"][key]["depends_on"] = [
                    "api"
                ]

            elif key == "triplestore":
                compose_file["services"][key]["environment"] = [
                    "ADMIN_PASSWORD=qwerty"
                ]

                compose_file["services"][key]["ports"] = [
                    "3030:3030"
                ]

        if self._name is not None:
            title = f"# Stable DraCor System '{self._name}'"
        else:
            title = "# Stable DraCor System"

        if file_name is None:
            if self._name is not None:
                file_name = f"compose.{self._name}.yml"
            else:
                file_name = f"compose.{self._id}.yml"

        with open(file_name, "w") as f:
            f.write(title)
            f.write("\n")
            yaml.dump(compose_file, f)
            logging.info(f"Stored configuration (docker-compose file) as {file_name}.")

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
        api_svc = self._services.get("api") or {}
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
            svc = self._services.get(name)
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

    def _corpus_exists(self, corpusname: str) -> bool:
        """Helper function to check if a corpus exists.
        The method checks if the provided identifier corpusname is in one of the fields "name" returned
        by the /corpora endpoint
        """
        logging.debug(f"Invoked __corpus_exists. Checking for corpora with name '{corpusname}'.")
        corpora = self._api_get(method="corpora")
        result = list(filter(lambda corpus: corpusname in corpus["name"], corpora))
        if len(result) == 1:
            logging.debug(f"Corpus '{corpusname}' exists.")
            return True
        else:
            logging.debug(f"Corpus '{corpusname}' does not exist.")
            return False

    def add_corpus(self,
                   corpus_metadata: dict,
                   check: bool = True,
                   register: bool = False) -> bool:
        """Adds a corpus to the local instance.

            Documentation see https://dracor.org/doc/api#/admin/post-corpora

            Example of Corpus Metadata:
                {
                    "name": "rus",
                    "title": "Russian Drama Corpus",
                    "repository": "https://github.com/dracor-org/rusdracor"
                }

            This method does not register a corpus in self._corpora. This needs to be done in the method calling this.

        Args:
            corpus_metadata (dict): Metadata of corpus to add.
            check (bool, optional): Check if corpus exists after adding it. Defaults to True.
            register (bool, optional): Register a corpus in __corpora (a source for the manifest).
                Defaults to False.

        Returns:
            bool: True if successful.
        """
        logging.debug(f"Adding corpus {corpus_metadata['name']}.")

        response = self._api_post(
            corpus_metadata,
            method="corpora",
            username=self._username,
            password=self._password)

        if response == 200:
            logging.debug(f"Request to add corpus was successful.")

            # Register the corpus in self._corpora Per default this is not done. This is because most of the
            # methods that add data register the corpus.
            if register is True:
                self._register_corpus(corpusname=corpus_metadata['name'])

            if check is True:
                logging.debug("Running check for metadata of local corpus.")
                local_corpus_meta = self._api_get(corpusname=corpus_metadata['name'])

                errors = []
                for field in corpus_metadata.keys():
                    if field in local_corpus_meta:
                        if local_corpus_meta[field] != corpus_metadata[field]:
                            errors.append(field)
                    else:
                        logging.debug(f"Field {field} not in metadata of created corpus.")
                        errors.append(field)
                logging.debug(f"Checked fields of metadata: {str(len(errors))} values did not match.")
                if len(errors) == 0:
                    logging.info(f"Successfully created corpus {local_corpus_meta['name']}. All metadata is available "
                                 f"and plays are available.")
                    return True
                elif len(errors) == 1 and errors[0] == "dramas":
                    logging.info(f"Successfully created corpus {local_corpus_meta['name']}. All metadata is available. "
                                 f"Plays have not been added yet.")
                    return True
                else:
                    logging.warning(f"Created corpus, but metadata {str(len(errors))} fields do not match: "
                                    f"Fields {','.join(errors)} are different.")
                    return True

            else:
                logging.debug("Did not check if local corpus exists.")
                logging.info(f"Successfully created corpus {corpus_metadata['name']}.")
                return True

        elif response == 409:
            logging.warning(f"Did not add corpus {corpus_metadata['name']}. Corpus already exists.")
            return False

    def copy_corpus_contents(self,
                             source_api_url: str = None,
                             source_api_major_version: str = "v1",
                             source_corpusname: str = None,
                             target_corpusname: str = None,
                             exclude: list = None):
        """Copy the contents of a corpus identified by source_corpusname into the local DraCor instance.
        It is expected that the corpus exists in the local instance. Corpus metadata is not copied from the source.

        Args:
            source_api_url (str, optional): Url of the API to copy from. Default is https://dracor.org
            source_api_major_version (str, optional): Major Version of the API running on the source system. Default is "v1"
            source_corpusname (str): Identifier "corpusname" in the source system
            target_corpusname (str, optional): Identifier "corpusname" in the local system.
                Default will take the name of the source corpus.
            exclude (list, optional): List of playnames to ignore. Per default all plays will be included.
        """

        if source_api_url is None:
            # use default production
            source_api_url = self._dracor_api_urls["production"]

        logging.debug(f"Copying corpus contents of {source_corpusname} from {source_api_url}.")

        # If not explicitly set, use the corpus name of the source
        if target_corpusname is None:
            logging.debug(f"Target corpus name not set explicitly, will use source name: {source_corpusname}.")
            target_corpusname = source_corpusname

        if source_api_major_version == "v0":
            source_plays = api_get(api_base_url=source_api_url, corpusname=source_corpusname)["dramas"]
        elif source_api_major_version == "v1":
            source_plays = api_get(api_base_url=source_api_url, corpusname=source_corpusname)["plays"]
        else:
            # fallback; expect that it is something v1-ish
            logging.debug("Source API major version is unknown. Expect that the plays can be retrieved using field 'plays'.")
            source_plays = api_get(api_base_url=source_api_url, corpusname=source_corpusname)["plays"]

        logging.debug(f"Retrieved metadata of {str(len(source_plays))} plays from source.")

        errors = []
        success = []

        # Plays to exclude
        if exclude is not None:
            exclude = exclude
        else:
            exclude = []
            # there are plays excluded, need to record that in the self._corpora

        for play in source_plays:
            if play["name"] in exclude:
                logging.debug(f"Play {play['name']} is excluded.")

                # register this in self._corpora in the source
                self._exclude_play_from_corpus_source(corpusname=target_corpusname,
                                                       source_name=source_corpusname,
                                                       id_type="slug",
                                                       id=play["name"])
            else:

                try:
                    logging.debug(f"Retrieving TEI of {play['name']}.")
                    tei = api_get(
                            api_base_url=source_api_url,
                            corpusname=source_corpusname,
                            playname=play["name"],
                            method="tei")

                    logging.debug(f"Storing TEI of {play['name']}.")

                    self._api_put(
                            tei,
                            method="tei",
                            corpusname=target_corpusname,
                            playname=play["name"],
                            username=self._username,
                            password=self._password,
                            headers={"Content-Type": "application/xml"})

                    success.append(play['name'])

                except:
                    logging.warning(f"Could not add  {play['name']} to corpus f{target_corpusname}.")
                    errors.append(play["name"])

        logging.info(f"Added contents of corpus {source_corpusname} from {source_api_url}. "
                     f"{len(success)} plays were added.")

        # log the number of plays successfully added to the source
        self._register_added_play_number_in_corpus_source(corpusname=target_corpusname,
                                                           source_name=source_corpusname,
                                                           num_of_plays=len(success))

        if exclude:
            logging.debug(f"Number of plays excluded: {len(exclude)}.")

        logging.debug(f"There were {len(errors)} Errors.")

    def _register_corpus(self,
                                corpusname: str = None,
                                source_name: str = None,
                                source_corpusname: str = None,
                                source_commit: str = None,
                                source_type: str = None,
                                source_url: str = None):
        """Helper Function to register a(n) (added) corpus in self._corpora

        Args:
            corpusname (str): Identifier "corpusname" of the new corpus
            source_name (str, optional): Name of the source. Defaults to the value of source_corpusname.
            source_corpusname: (str, optional): Identifier "corpusname" of the source corpus
            source_commit (str, optional): Commit representing the state of a corpus added from GitHub
            source_type (str, optional): Type of the source.
                Typical values "api", "repository", "files" (from a local folder on hard disk)
            source_url (str, optional): URL of the source
        """

        if corpusname in self._corpora:
            logging.debug(f"Corpus {corpusname} already registered in self._corpora. "
                          f"No additional source has been added.")
            # TODO: decide if source will be added
        else:
            logging.debug(f"Registering corpus {corpusname} in self._corpora.")
            self._corpora[corpusname] = dict(
                corpusname=corpusname,
                timestamp=datetime.now().isoformat()
            )
            if source_name is not None or source_corpusname is not None:

                self._corpora[corpusname]["sources"] = dict()

                source = dict()

                if source_type is not None:
                    source["type"] = source_type
                if source_corpusname is not None:
                    source["corpusname"] = source_corpusname
                if source_url is not None:
                    source["url"] = source_url
                if source_commit is not None:
                    source["commit"] = source_commit
                source["timestamp"] = datetime.now().isoformat()

                # is a source name is provided use this to identify the source,
                # otherwise use the source corpus name
                if source_name is not None:
                    self._corpora[corpusname]["sources"][source_name] = source
                else:
                    self._corpora[corpusname]["sources"][source_corpusname] = source
            else:
                logging.debug(f"No source provided for corpus {corpusname}.")

    def _register_added_play_number_in_corpus_source(self,
                                                      corpusname:str = None,
                                                      source_name: str = None,
                                                      num_of_plays: int = None):
        """Helper function to add a play count to a source of a corpus in self._corpora

        Returns:

        """
        """
        __register_added_play_number_in_corpus_source(corpusname=target_corpusname,
                                                   source_name=source_corpusname,
                                                  num_of_plays=len(success))
        """
        assert corpusname in self._corpora, f"No such corpus '{corpusname}' registered in self._corpora."
        assert source_name in self._corpora[corpusname]["sources"], f"Source {source_name} is not registered with " \
                                                                     f" corpus {corpusname} in self._corpora."

        self._corpora[corpusname]["sources"][source_name]["num_of_plays"] = num_of_plays

    def copy_corpus(self,
                    source_api_url: str = None,
                    source_api_major_version: str = "v1",
                    source_corpusname: str = None,
                    metadata: dict = None,
                    copy_contents: bool = True,
                    exclude: list = None,
                    check: bool = True):
        """Copy a corpus identified by source_corpusname into the local DraCor instance. This method creates the local
        corpus and copies the metadata from the source. Metadata can be overwritten by metadata. This will selectively
        overwrite the fields, data is provided for. If a corpus shall be renamed, pass {"name": "xyz"},...

        Args:
            source_api_url (str, optional): URL of the API to copy the data from. If not set will use DraCor production
            source_api_major_version (str, optional): Major version of the DraCor API of the source system. Defaults to "v1"
            source_corpusname (str): Identifier "corpusname" of the corpus to copy from source
            metadata (dict, optional): Metadata fields to overwrite. Can be used to change the name of a corpus.
            copy_contents (bool, optional): Add the contents of the source corpus. Defaults to True.
            exclude (list, optional): List of identifiers of plays in the source corpus to ignore.
            check (bool, optional): Check if corpus is available after trying to copy. Defaults to True.
        """

        if source_api_url is None:
            # use default production
            source_api_url = self._dracor_api_urls["production"]

        assert source_corpusname is not None, "Providing a corpusname from the source corpus is mandatory."

        logging.debug(f"Copying corpus {source_corpusname} from {source_api_url}.")

        # retrieve the metadata from the source corpus, default is https://dracor.org
        logging.debug("Retrieving corpus metadata.")
        original_corpus_metadata = api_get(api_base_url=source_api_url, api_major_version=source_api_major_version, corpusname=source_corpusname)

        new_corpus_metadata = original_corpus_metadata
        if metadata:
            logging.debug(f"Partially overwrite metadata:")
            for field in metadata.keys():
                new_corpus_metadata[field] = metadata[field]
                logging.debug(f"Overwritten metadata field {field} of new corpus.")

        # add the corpus, if returned True, everything went well
        corpus_add_status = self.add_corpus(corpus_metadata=new_corpus_metadata)

        if corpus_add_status is False:
            logging.warning(f"Copying corpus {source_corpusname} failed.")
            return False
        else:
            # This registers an added corpus in self._corpora (only the metadata and the source, not it's contents)
            self._register_corpus(corpusname=new_corpus_metadata['name'],
                                   source_name=source_corpusname,
                                   source_corpusname=source_corpusname,
                                   source_type="api",
                                   source_url=f"{source_api_url}corpora/{source_corpusname}")

        if copy_contents:
            self.copy_corpus_contents(
                source_api_url=source_api_url,
                source_api_major_version=source_api_major_version,
                source_corpusname=source_corpusname,
                target_corpusname=new_corpus_metadata["name"],
                exclude=exclude)
                # Handling the excludes will be done with the copy_corpus_contents method

        if check is True:
            logging.debug(f"Checking if corpus {new_corpus_metadata['name']} is available.")
            try:
                local_corpus_data = self._api_get(corpusname=new_corpus_metadata['name'])
                logging.debug(f"Retrieving corpus {new_corpus_metadata['name']} works.")
            except:
                return False
                logging.warning(f"Corpus {new_corpus_metadata['name']} is not available locally.")

            if copy_contents is True:
                logging.debug("Check if the number of plays are as expected:")
                if source_api_major_version == "v0":
                    original_play_count = len(original_corpus_metadata["dramas"])
                elif source_api_major_version == "v1":
                    original_play_count = len(original_corpus_metadata["plays"])
                else:
                    logging.debug("Unknown source API major version, expect plays by using key 'plays'.")
                    original_play_count = len(original_corpus_metadata["plays"])
                
                if self._api_major_version == "v0":
                    local_play_count = len(local_corpus_data["dramas"])
                elif self._api_major_version == "v1":
                    local_play_count = len(local_corpus_data["plays"])
                else:
                    logging.debug("Using 'plays' as fallback for unknown api major version.")
                    local_play_count = len(local_corpus_data["plays"])
                        
                
                if exclude is None:
                    expected_play_count = original_play_count
                else:
                    expected_play_count = original_play_count - len(exclude)
                logging.debug(f"Original play count: {str(original_play_count)}; "
                              f"Local play count: {str(local_play_count)}; "
                              f"Expected play count: {str(expected_play_count)}")

                if local_play_count == expected_play_count:
                    logging.info(f"Copying {original_corpus_metadata['name']} (as {new_corpus_metadata['name']}) was "
                                 f"successful. Plays (that were not excluded) were also copied entirely.")
                    return True
                else:
                    logging.warning("Corpus is available locally, but numbers of included plays are not as expected."
                                    "Not all requested plays could be copied. Check the logfile.")
                    return False
            else:
                logging.info(f"Copying {original_corpus_metadata['name']} metadata (as "
                             f"corpus {new_corpus_metadata['name']}) was successful. Plays were not copied.")
                return True

        else:
            logging.info(f"Copied corpus {source_corpusname} from {source_api_url}. Did not run a check.")
            return True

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

    def add_plays_from_directory(self,
                                 corpusname: str,
                                 directory: str,
                                 corpus_metadata: dict = None
                                 ):
        """Load local data and add it to a corpus identified by corpusnam.
        If the corpus does not exist, it will be created with minimal metadata.

        Args:
            corpusname (str): Identifier 'corpusname' of the corpus to add the plays to
            directory (str): Path to the local directory
            corpus_metadata (dict, optional): Metadata of the corpus to create
        """

        assert os.path.exists(directory), f"The directory {directory} does not exist."

        files = os.listdir(directory)
        logging.debug(files)

        logging.debug(f"Checking if corpus '{corpusname}' already exists.")
        corpus_exist = self._corpus_exists(corpusname)

        if corpus_exist is False:
            logging.debug(f"Corpus '{corpusname}' does not exist. Need to create it.")

            if corpus_metadata:
                logging.debug("Corpus metadata is provided. Try to create the corpus with this metadata.")
                # if the method add_corpus returns True, the corpus has been created
                create_corpus_status = self.add_corpus(corpus_metadata)

                assert create_corpus_status is True, f"Could not create '{corpusname}' with provided metadata. " \
                                                     f"Plays can not be be loaded."

            else:
                logging.debug(f"No metadata provided for corpus."
                              f" Will create a corpus with the name '{corpusname}'")
                new_corpus_metadata = {"name": corpusname, "title": "No title provided."}
                self.add_corpus(corpus_metadata=new_corpus_metadata)

            # TODO: check if self.add_corpus registers a corpus
            # This registers an added corpus in self._corpora (only the metadata and the source, not it's contents)
            # self.add_corpus doesn't do the registering; therefore we do it here
            # TODO: "folder" in "source_name" should be a save name of the directory path or something like that;
            # maybe a truncated hash of the path?
            # another (better) option would be to hash the files

            folder_content_string = ",".join(files)
            #logging.debug(folder_content_string)
            files_hashed = hashlib.sha1(folder_content_string.encode("UTF-8")).hexdigest()[:8]
            logging.debug(f"Registering corpus {corpusname}. Truncated hash of filenames in folder {directory} "
                          f"is: {files_hashed}")
            self._register_corpus(corpusname=corpusname,
                                   source_name=files_hashed,
                                   source_type="files")

            assert self._corpus_exists(corpusname) is True, f"Failed to create corpus {corpusname}."

        success = []
        errors = []

        for file in files:
            logging.debug(f"Importing {file} from directory {directory}.")
            import_flag = True

            filepath = directory + "/" + file
            if ".xml" in file:
                playname = file.split(".xml")[0]
            else:
                logging.debug("Maybe not an xml file according to the file extension.")
                import_flag = False

            # parsing the xml would not be necessary for import but this checks if the file is wellformed
            # otherwise the API would reject it but I am not sure, what the API would return as error code
            if import_flag is True:
                try:
                    xml = ET.parse(filepath)
                except ParseError:
                    logging.warning(f"File at '{filepath}' is not well-formed XML. Can not add '{file}'."
                                    f"Should also check if file extension is '.xml'!")
                    import_flag = False

            if import_flag is True:

                with open(filepath, "r") as f:
                    tei = f.read().encode("utf-8")
                    self._api_put(
                        tei,
                        method="tei",
                        corpusname=corpusname,
                        playname=playname,
                        username=self._username,
                        password=self._password,
                        headers={"Content-Type": "application/xml"})

                success.append(file)
                logging.info(f"Added TEI data from file '{file}' to corpus '{corpusname}'.")

        if len(errors) == 0:
            logging.info(f"Imported {str(len(success))} files from {directory} as corpus '{corpusname}'.")
            return True
        else:
            logging.debug(f"Number of successful imports: {str(len(success))}.")
            logging.debug(f"Number of errors: {str(len(errors))}.")
            logging.debug(errors)
            return False

    def _get_unsafe_characters(self, check: str = None) -> list:
        """Helper Function to check for problematic characters

        If no text is passed, the method returns a list of all unsafe characters.

        Args:
            check (str, optional): Text/String to test

        Returns:
            list: unsafe characters

        """
        unsafe_characters = [
            "<",
            ">",
            "#",
            "%",
            "+",
            "{",
            "}",
            "|",
            "\\",
            "^",
            "~",
            "[",
            "]",
            "´",
            ";",
            "/",
            "?",
            ":",
            "@",
            "=",
            "&",
            "$"
        ]

        if check is None:
            return unsafe_characters

        else:
            hits = []
            for character in unsafe_characters:
                if character in check:
                    hits.append(character)

            return hits

    def add_play_version_to_corpus(self,
                                   corpusname: str = None,
                                   playname: str = None,
                                   commit: str = None,
                                   filename: str = None,
                                   repository_name: str = None,
                                   repository_owner: str = "dracor-org",
                                   repository_data_folder: str = "tei",
                                   repository_blob_base_url: str = "raw.githubusercontent.com",
                                   protocol: str = "https",
                                   check: bool = True,
                                   verbose: bool = True) -> bool:
        """Add a play in a certain version from a git repository defined by a git commit to a corpus.

        Args:
            corpusname (str, optional): Identifier 'corpusname' of the local target corpus. 
                If not set the mandatory repository_name will be used.
            playname (str, optional): Identifier 'playname' in the target corpus. This is the name, the play will get.
                If not set the mandatory filename will be used.
            commit (str, optional): Commit-ID identifying a Version of the data in the repository.
                If not set it will use the most recent data from the "main" branch.
            filename (str): File name of the file containing the play data. The file extension ".xml" will be added.
            repository_name (str): Name of the repository. This must not match the corpusname, e.g. "gerdracor".
            repository_owner (str): Username of the user owning the repository. Defaults to "dracor-org"
            repository_data_folder (str, optional): Path from the root folder of the repository to the folder containing 
                the files. Defaults to "tei"
            repository_blob_base_url (str): Base url to retrieve a blob/raw data from the repository. 
                Defaults to "raw.githubusercontent.com"
            protocol (str, optional): Protocol used in the request url. Defaults to "https"
            check (bool, optional): Additional check if the play has been successfully added. Defaults to True.
            verbose (bool, optional): Log verbose info messages. Defaults to True.

        TODO: This kind of addition is not reflected in self._corpora. Register that. Or: Maybe not, don't know.
        TODO: this is not using GitHub API but constructing the URL to retrieve the data. This might be not the best option.
        """

        assert repository_name is not None, "Providing the name of a repository (repository_name) is required."
        assert filename is not None, "Providing a file name (filename) is required."

        if commit is None:
            logging.debug(f"Commit not set, will try to use latest version of {filename} from main branch.")
            commit = "main"

        if filename.endswith(".xml"):
            checked_filename = filename
        else:
            checked_filename = f"{filename}.xml"

        source_url = f"{protocol}://{repository_blob_base_url}/{repository_owner}/{repository_name}/{commit}/" \
                     f"{repository_data_folder}/{checked_filename}"

        logging.debug(f"Fetching github data from source url: {source_url}")

        r = requests.get(url=source_url)
        if r.status_code == 200:
            import_flag = True
            tei = r.text.encode("utf-8")
            logging.debug(f"Could retrieve data from '{source_url}'.")
        else:
            import_flag = False
            logging.debug(f"Retrieving data from '{source_url}' failed. Server returned: {str(r.status_code)}.")

        # try to parse xml
        if import_flag is True:
            try:
                xml = ET.fromstring(tei)
                logging.debug("Could parse returned data. XML is well-formed.")
            except ParseError:
                logging.warning(f"File at url '{source_url}' is not well-formed XML. Can not add it to the database.")
                import_flag = False

        if corpusname is None:
            logging.debug(f"Name of the target corpus is not provided. "
                          f" Using the name of the repository '{repository_name}' as name of the corpus.")
            corpusname = repository_name

        if self._corpus_exists(corpusname) is False:
            logging.debug(f"Must create corpus '{corpusname}'.")
            new_corpus_metadata = {"name": corpusname,
                                   "title": "Automatically generated corpus",
                                   "description": "This corpus has been created automatically "
                                                  "because it did not exist during an import operation."}
            self.add_corpus(corpus_metadata=new_corpus_metadata, check=False)

        if playname is None:
            playname = filename.replace(".xml", "")
            logging.debug(f"Identifier 'playname' of the play is not set. Will use filename '{filename}' as "
                          f" the identifier of the play: ('{playname}').")
            # this fixes a problem in Capek-DraCor: '+' is used in  the filename, which results in an invalid url for
            # the put request
            unsafe_characters_in_playname = self._get_unsafe_characters(check=playname)
            if len(unsafe_characters_in_playname) > 0:
                logging.warning(f"There are invalid character(s) {', '.join(unsafe_characters_in_playname)} "
                                f"in the generated identifier 'playname' Will replace it with '-'.")

                for item in unsafe_characters_in_playname:
                    playname = playname.replace(item, "-")

                logging.debug(f"Will use '{playname}' as identifier 'playname'.")

        if import_flag is True:
            add_status = self._api_put(
                tei,
                method="tei",
                corpusname=corpusname,
                playname=playname,
                username=self._username,
                password=self._password,
                headers={"Content-Type": "application/xml"})

            if add_status == 200:
                logging.debug("PUT request to add data was successful.")
            elif add_status == 404:
                logging.debug(f"PUT request not successful. Corpus {corpusname} probably "
                              f" does not exist. Can not add the data.")
                import_flag = False
            else:
                logging.debug(f"PUT request to add data was not successful. Status code. {add_status}.")
                import_flag = False

        if check is True and import_flag is True:
            logging.debug(f"Checking if play '{playname}' has been added to corpus '{corpusname}'.")
            added_play = self._api_get(corpusname=corpusname, playname=playname)
            if type(added_play) == dict:
                # This is the common message, if verbose is set to false, there will be no logging
                if verbose is True:
                    logging.info(f"Play '{playname}' retrieved from '{source_url}' has been successfully added "
                                 f"to corpus '{corpusname}'. Checked and found local play data.")
                return True
            else:
                logging.warning(f"Play from '{source_url}' has not been added.")
                return False
        elif import_flag is True and check is False:
            logging.info(f"Data of play '{playname}' retrieved from '{source_url}' most likely has been"
                         f" added to corpus '{corpusname}'. Did not run additional check.")
            return True
        elif import_flag is False:
            logging.warning(f"Could not add play from source '{source_url}'.")
            return False
        else:
            logging.debug("This else statement should not be reachable.")
            return False

    def _get_latest_commit_hash_in_github_repo(self, repository_name: str,
                                               repository_owner: str = "dracor-org") -> str:
        """SHA of the latest commit on a repo. Delegates to dracor_snap.github."""
        return _gh_latest_commit_hash(
            self._github, repository_name=repository_name, repository_owner=repository_owner
        )

    def list_plays_in_repo(self,
                           commit: str = None,
                           repository_name: str = None,
                           repository_owner: str = "dracor-org",
                           repository_base_url: str = "github.com",
                           repository_data_folder: str = "tei"):
        """List TEI-XML play files in a repo. Delegates to dracor_snap.github."""
        return _gh_list_plays_in_repo(
            self._github,
            commit=commit,
            repository_name=repository_name,
            repository_owner=repository_owner,
            repository_base_url=repository_base_url,
            repository_data_folder=repository_data_folder,
        )

    def _exclude_play_from_corpus_source(self,
                                          id: str = None,
                                          corpusname: str = None,
                                          source_name: str = None,
                                          id_type: str = "slug",
                                          ):
        """Helper function to exclude a play from a source of a corpus in self._corpora

        Args:
            id (str): Identifier of the play, normally a slug. But type is set with "id_type".
            corpusname (str): Identifier "corpusname" that has a source of which the play was excluded
            source_name (str): Name of the source of the corpus ins self._corpora
            id_type (str): Type of ID. Defaults to "slug", but can be "id" if it is a DraCor ID, e.g. "ger12345"
                Using anything else than slug is currently not recommended.
        TODO: this would need to be refactored. There is a really deeply nested if/else structure.
        """

        assert corpusname in self._corpora, f"Identifier corpusname {corpusname} is not registered in self._corpora"

        if "sources" in self._corpora[corpusname]:
            if source_name in self._corpora[corpusname]["sources"]:
                if "exclude" in self._corpora[corpusname]["sources"][source_name]:
                    # check if excluding of same ID type
                    if "type" in self._corpora[corpusname]["sources"][source_name]["exclude"]:
                        # check if excluding the same type
                        if self._corpora[corpusname]["sources"][source_name]["exclude"]["type"] != id_type:
                            # TODO: decide if raise Exception here because this is bad.
                            logging.warning("Using different ID types to identify plays to exclude. This will "
                                            "cause problems!")
                        else:
                            # all fine, check if IDs already have been excluded
                            if "ids" in self._corpora[corpusname]["sources"][source_name]["exclude"]:
                                self._corpora[corpusname]["sources"][source_name]["exclude"]["ids"].append(id)
                            else:
                                logging.debug("Strangely everything is set, but no IDs are listed to be excluded.")
                                self._corpora[corpusname]["sources"][source_name]["exclude"]["ids"] = [id]
                    else:
                        logging.warning("There might be something excluded before but the type of ID has not been set.")
                        self._corpora[corpusname]["sources"][source_name]["exclude"]["type"] = id_type
                else:
                    # need to add exclude dictionary and the substructures because it is the first time a play
                    # is excluded from this source
                    self._corpora[corpusname]["sources"][source_name]["exclude"] = dict()
                    self._corpora[corpusname]["sources"][source_name]["exclude"]["type"] = id_type
                    self._corpora[corpusname]["sources"][source_name]["exclude"]["ids"] = [id]
            else:
                logging.warning(f"Source with name '{source_name}' is not registered with the sources of the corpus "
                                f"{corpusname}.")

        else:
            logging.warning("Strangely there are not sources registered in the corpus.")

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

    def add_corpus_from_repo(self,
                             commit: str = None,
                             repository_name: str = None,
                             repository_owner: str = "dracor-org",
                             repository_base_url: str = "github.com",
                             repository_data_folder: str = "tei",
                             use_metadata_of_corpus_xml: bool = True,
                             corpus_metadata: dict = None,
                             exclude: list = None) -> bool:
        """Add a corpus from a repository

        .. deprecated::
            Superseded by :meth:`load_corpus_from_repo` (cleaner, supports
            an ``include`` filter, uses the vendored GitHubClient). Kept
            because existing notebooks call it.


        Args:
            commit (str, optional): Commit-ID representing the state of the repository at a given point in time.
                If it is not set, the (probably) latest commit will be used.
            repository_name (str): Name of the repository
            repository_owner: Username of the user owning the repository. Defaults to "dracor-org"
            repository_base_url: Base of the repository. If it is the default "github.com", the Github API will be used.
            repository_data_folder (str, optional): Path to the folder containing the files. Defaults to "tei"
            use_metadata_of_corpus_xml (bool, optional): Use the file "corpus.xml" in the root folder for metadata.
            corpus_metadata (dict, optional): Metadata to overwrite corpus metadata with.
            exclude (list, optional): File names (without file extension .xml) of plays to exclude from new corpus.

        Returns:
            bool: True if successful
        TODO: There seems to be some issues when trying to add CzeDracor
        """
        assert repository_name is not None, "Providing a repository name is required!"

        if commit is None:
            logging.debug("No commit set. Getting latest commit.")
            commit = self._get_latest_commit_hash_in_github_repo(repository_name=repository_name,
                                                                  repository_owner=repository_owner)

        if use_metadata_of_corpus_xml is True:
            logging.debug(f"Get the repository root folder tree at commit '{commit}'.")

            get_commit_api_call = f"repos/{repository_owner}/{repository_name}/commits/{commit}"
            commit_data = self._github_api_get(api_call=get_commit_api_call)

            if type(commit_data) == dict:
                tree = commit_data["commit"]["tree"]
                logging.debug(f"Got the Github tree of commit '{commit}': {tree['sha']} at url {tree['url']}.")
            else:
                logging.debug(f"Getting the tree from GitHub was not successful.")
                tree = None

            if tree is not None:
                root_folder_tree_data = self._github_api_get(url=tree["url"])

                if type(root_folder_tree_data) == dict:
                    items = root_folder_tree_data["tree"]
                    corpus_xml_object = list(filter(lambda item: item["path"] == "corpus.xml",
                                             items))[0]
                    # logging.debug(corpus_xml_object)

                    if corpus_xml_object["type"] == "blob":
                        corpus_xml_blob_url = corpus_xml_object["url"]
                        logging.debug(f"Found corpus.xml blob at {corpus_xml_blob_url}.")
                    else:
                        logging.debug(f"Could not find url of corpus.xml blob.")
                        corpus_xml_blob_url = None
                else:
                    logging.debug(f"Requesting the tree of the root folder was not successful.")
                    corpus_xml_blob_url = None

            if corpus_xml_blob_url is not None:
                # TODO: Continue here. Need to change to get_github_api stuff
                blob_data = self._github_api_get(url=corpus_xml_blob_url)
                if "content" in blob_data:
                    corpus_xml_string = base64.b64decode(blob_data["content"])
                    corpus_xml = ET.fromstring(corpus_xml_string)
                else:
                    logging.warning(f"Could not decode and parse corpus.xml. Operation might fail.")
                    corpus_xml = None

            if corpus_xml is not None:
                ns = {"tei": "http://www.tei-c.org/ns/1.0"}
                logging.debug("Extracting corpus metadata from corpus.xml.")

                existing_corpus_metadata = {}

                corpus_title_e = corpus_xml.find("tei:teiHeader/tei:fileDesc/tei:titleStmt/tei:title", ns)
                if corpus_title_e is not None:
                    corpus_title = corpus_title_e.text
                    existing_corpus_metadata["title"] = corpus_title
                    logging.debug(f"Title: {corpus_title}")

                corpus_name_e = corpus_xml.find("tei:teiHeader/tei:fileDesc/tei:publicationStmt/tei:idno[@type='URI']",
                                                ns)
                if corpus_name_e is not None:
                    corpus_name = corpus_name_e.text
                    existing_corpus_metadata["name"] = corpus_name
                    logging.debug(f"Corpusname: {corpus_name}")

                corpus_desc_elems = corpus_xml.findall("tei:teiHeader/tei:encodingDesc/tei:projectDesc/tei:p", ns)
                if len(corpus_desc_elems) != 0:
                    corpus_desc_texts = []
                    for elem in corpus_desc_elems:
                        corpus_desc_texts.append(elem.text)
                    corpus_desc_text = "".join(corpus_desc_texts)
                    existing_corpus_metadata["description"] = corpus_desc_text
                    logging.debug(f"Description: {corpus_desc_text}")
                    # TODO: this ignores included sub-elements, e.g. links

                # TODO: Extract other metadata, e.g. licence, licenceUrl, and whatnot
        else:
            logging.debug("Should not use metadata in corpus.xml.")
            existing_corpus_metadata = None


        if corpus_metadata is not None and existing_corpus_metadata is not None:
            # Need to consolidate new and existing metadata
            logging.debug("Overwriting corpus.xml extracted data with the provided corpus metadata.")

            new_corpusmetadata = existing_corpus_metadata

            for key in corpus_metadata.keys():
                new_corpusmetadata[key] = corpus_metadata[key]

        elif corpus_metadata is None and existing_corpus_metadata is not None:
            # user doesn't want to overwrite metadata extracted from corpus.xml
            new_corpusmetadata = existing_corpus_metadata

        elif corpus_metadata is not None and existing_corpus_metadata is None:
            # no corpusmetadata exists or it shall not be used, just use the provided metadata
            new_corpusmetadata = corpus_metadata

        else:
            # corpus metadata is not provided and non-existend (because not corpus.xml) Need to create it.
            logging.debug("Did not provide corpus metadata and not using corpus.xml.")
            new_corpusmetadata = {"name": repository_name,
                                  "title": "No title provided",
                                  "description": "Corpus was created automatically during import of corpus "
                                                 " repository from GitHub. The repository did not contain a"
                                                 " corpus.xml file with corpus metadata."}

        # Corpusname is mandatory. If it is not provided in the metadata, use the mandatory repository name
        if "name" not in new_corpusmetadata:
            logging.debug(f"No identifier corpusname for target corpus supplied. Use name of source repository"
                          f" '{repository_name}'.")
            new_corpusmetadata["name"] = repository_name

        create_corpus_status = self.add_corpus(corpus_metadata=new_corpusmetadata, check=False)
        if create_corpus_status is True:
            # register the corpus self._register_corpus()
            # This registers an added corpus in self._corpora (only the metadata and the source, not it's contents)
            # self.add_corpus doesn't do the registering; therefore we do it here
            #Fixes type Problem here
            if existing_corpus_metadata is None:
                existing_corpus_metadata = dict()

            if "name" in existing_corpus_metadata:
                source_corpusname = existing_corpus_metadata["name"]
                source_name = source_corpusname
            else:
                logging.debug(f"There is no corpusname available for the source. Use the name of the repository "
                              f"'{repository_name}' as name of the source. This probably happend because corpus.xml "
                              f" could not be found and might cause further problems.")
                source_name = repository_name
                source_corpusname = None

            self._register_corpus(corpusname=new_corpusmetadata["name"],
                                   source_corpusname=source_corpusname,
                                   source_name=source_name,
                                   source_type="repository",
                                   source_commit=commit,
                                   source_url=f"https://{repository_base_url}/{repository_owner}/{repository_name}")

        filenames = self.list_plays_in_repo(commit=commit,
                                            repository_owner=repository_owner,
                                            repository_name=repository_name,
                                            repository_base_url=repository_base_url,
                                            repository_data_folder=repository_data_folder)
        logging.debug(f"Got {len(filenames)} filenames from repo {repository_owner}/{repository_name}.")

        success = []
        errors = []

        if exclude is None:
            logging.debug("No plays are to be excluded.")
            exclude = []
        else:
            logging.debug(f"Should exclude {', '.join(exclude)}.")

        for filename in filenames:
            if filename in exclude or f"{filename}.xml" in exclude or filename.replace(".xml", "") in exclude:
                logging.debug(f"File {filename} is excluded.")
                if filename.endswith(".xml"):
                    slug = filename[:-4]
                else:
                    slug = filename

                # Exclude the file also from the source in self._corpora
                self._exclude_play_from_corpus_source(corpusname=new_corpusmetadata["name"],
                                                       source_name=source_name,
                                                       id_type="slug",
                                                       id=slug)
                pass
            else:
                # This is what normally happens if a file is not explicitly excluded
                add_file_status = self.add_play_version_to_corpus(
                    corpusname=new_corpusmetadata["name"],
                    commit=commit,
                    filename=filename,
                    repository_name=repository_name,
                    repository_owner=repository_owner)
                if add_file_status is True:
                    success.append(filename)
                else:
                    # There was an error with the file, need to exclude them in self._corpora as well
                    errors.append(filename)
                    if filename.endswith(".xml"):
                        slug = filename[:-4]
                    else:
                        slug = filename

                    # Exclude the file also from the source in self._corpora
                    self._exclude_play_from_corpus_source(corpusname=new_corpusmetadata["name"],
                                                           source_name=source_name,
                                                           id_type="slug",
                                                           id=slug)

        # TODO: this might log a count to self._corpora source; should use len(success)
        # TODO: should log the number of plays successfully added to the source
        self._register_added_play_number_in_corpus_source(corpusname=new_corpusmetadata["name"],
                                                           source_name=source_name,
                                                           num_of_plays=len(success))

        if len(errors) == 0:
            logging.info(f"Successfully added all {len(success)} files to {new_corpusmetadata['name']}.")

            return True
        else:
            logging.warning(f"Added {len(success)} of {len(filenames)} to corpus {new_corpusmetadata['name']}."
                            f"{len(errors)} errors occurred. Files, that were not added: {', '.join(errors)}.")

            return False

    def add_files_from_repo(self,
                            corpusname: str = None,
                            commit: str = None,
                            repository_name: str = None,
                            repository_owner: str = "dracor-org",
                            repository_base_url: str = "github.com",
                            repository_data_folder: str = "tei",
                            exclude: list = None,
                            source_name: str = None,
                            verbose: bool = False
                            ) -> bool:
        """
        Add files from a repository to an existing corpus.

        It is assumed, that the corpus already exists (use method add_corpus, but explicitly register by setting the
        flag "register" to True).
        The metadata of the corpus won't be changed by this method, but it will create a new "source"
        in __corpora/ the manifest.

        Args:
            commit (str, optional): Commit-ID representing the state of the repository at a given point in time.
                If it is not set, the (probably) latest commit will be used.
            repository_name (str): Name of the repository
            repository_owner: Username of the user owning the repository. Defaults to "dracor-org"
            repository_base_url: Base of the repository. If it is the default "github.com", the Github API will be used.
            repository_data_folder (str, optional): Path to the folder containing the files. Defaults to "tei"
            exclude (list, optional): File names (without file extension .xml) of plays to exclude from new corpus.
            source_name (str, optional): Name of the source. Default will be the repostory_name, e.g. gerdracor,
                but can overwrite
            verbose (str, optional): Log verbose info messages. Defaults to false. True will log a message for
                every play.

        Returns:
            bool: True if successful.

        TODO: maybe (!) refactor this and add_corpus_from_repo
        """
        assert corpusname is not None, "Setting a local corpus (corpusname) is required!"
        assert repository_name is not None, "Providing a repository name is required!"

        # need to check if the corpus exists! If not, abort;
        # TODO: could also create the corpus and register it maybe, but what will be the metadata?
        if self._corpus_exists(corpusname) is False:
            logging.warning(f"Corpus {corpusname} does not exist. Create corpus first using method 'add_corpus'.")
            return False

        # need to check if the corpus is registered.
        if corpusname not in self._corpora:
            logging.debug(f"Corpus {corpusname} is not registered in self._corpora. Will add it.")
            self._register_corpus(corpusname=corpusname)

        if commit is None:
            logging.debug("No commit set. Getting latest commit.")
            commit = self._get_latest_commit_hash_in_github_repo(repository_name=repository_name,
                                                                  repository_owner=repository_owner)

        # Register source in corpus data in self._corpora
        logging.debug(f"Registering source of corpus {corpusname}.")
        if "sources" not in self._corpora[corpusname]:
            self._corpora[corpusname]["sources"] = dict()
        else:
            logging.debug(f"Corpus {corpusname} already has {len(self._corpora[corpusname]['sources'].keys())} sources")

        if source_name is None:
            logging.debug(f"Will use '{repository_name}' as source and add to the sources in self._corpora.")
            source_name = repository_name

        if source_name not in self._corpora[corpusname]["sources"]:

            source = dict(
                type="repository",
                commit=commit,
                url=f"https://{repository_base_url}/{repository_owner}/{repository_name}",
                timestamp=datetime.now().isoformat()
            )

            self._corpora[corpusname]["sources"][source_name] = source
        else:
            logging.warning(f"Source {source_name} of corpus {corpusname} already exists. Changing existing "
                            f"source is not implemented. User should to check and update manifest manually.")

        # TODO: This part was taken from get_corpus_from_repo so there might be a chance to refactor
        filenames = self.list_plays_in_repo(commit=commit,
                                            repository_owner=repository_owner,
                                            repository_name=repository_name,
                                            repository_base_url=repository_base_url,
                                            repository_data_folder=repository_data_folder)

        logging.debug(f"Got {len(filenames)} filenames from repo {repository_owner}/{repository_name}.")

        success = []
        errors = []

        if exclude is None:
            logging.debug("No plays are to be excluded.")
            exclude = []
        else:
            logging.debug(f"Should exclude {', '.join(exclude)}.")

        for filename in filenames:
            if filename in exclude or f"{filename}.xml" in exclude or filename.replace(".xml", "") in exclude:
                logging.debug(f"File {filename} is excluded.")
                if filename.endswith(".xml"):
                    slug = filename[:-4]
                else:
                    slug = filename

                # Exclude the file also from the source in self._corpora
                self._exclude_play_from_corpus_source(corpusname=corpusname,
                                                       source_name=source_name,
                                                       id_type="slug",
                                                       id=slug)
                pass
            else:
                # This is what normally happens if a file is not explicitly excluded
                add_file_status = self.add_play_version_to_corpus(
                    corpusname=corpusname,
                    commit=commit,
                    filename=filename,
                    repository_name=repository_name,
                    repository_owner=repository_owner,
                    verbose=verbose)
                if add_file_status is True:
                    success.append(filename)
                else:
                    # There was an error with the file, need to exclude them in self._corpora as well
                    errors.append(filename)
                    if filename.endswith(".xml"):
                        slug = filename[:-4]
                    else:
                        slug = filename

                    # Exclude the file also from the source in self._corpora
                    self._exclude_play_from_corpus_source(corpusname=corpusname,
                                                           source_name=source_name,
                                                           id_type="slug",
                                                           id=slug)

        # log a count to self._corpora source; should use len(success)
        self._register_added_play_number_in_corpus_source(corpusname=corpusname,
                                                           source_name=source_name,
                                                           num_of_plays=len(success))

        if len(errors) == 0:
            logging.info(f"Successfully added all {len(success)} files of repository "
                         f"'{repository_owner}/{repository_name}' to corpus '{corpusname}'.")

            return True
        else:
            logging.warning(f"Added {len(success)} of {len(filenames)} of repository "
                            f"{repository_owner}/{repository_name} to corpus '{corpusname}'. "
                            f"{len(errors)} errors occurred. Files, that were not added: {', '.join(errors)}.")

            return False

    def list_dracor_github_repos(self):
        """List available Repositories of dracor-og on Github. This should allow for excluding
        repositories that don't have a corpus.xml file in the root directory and no folder "tei" containing xml files
        """
        raise Exception("Not implemented.")


