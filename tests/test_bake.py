"""Tests for the bake pipeline (dracor_snap.bake).

Sub-phase 5a: sanitize(). The eXist client and the docker calls are faked,
so these exercise the translation of bake/sanitize.sh without a real stack.
"""

import base64
import json
import types

import pytest
import yaml

from dracor_snap import bake
from dracor_snap.bake import BakeError, sanitize


class FakeExist:
    """Stand-in for ExistClient — records puts/queries, canned ping + probe."""

    def __init__(self, ping_ok: bool = True, password_empty: bool = True) -> None:
        self.base_url = "http://localhost:8080/exist"
        self.ping_ok = ping_ok
        self.password_empty = password_empty
        self.puts: list = []
        self.queries: list = []

    def ping(self, path: str = "/restxq/v1/info") -> bool:
        return self.ping_ok

    def put(self, db_path, body, content_type="application/xml") -> int:
        self.puts.append((db_path, body))
        return 201

    def get(self, db_path, *, auth=None):
        # The empty-password probe passes auth=("admin", ""); a plain read
        # (the report) passes auth=None and always succeeds here.
        ok = self.password_empty if auth is not None else True
        return types.SimpleNamespace(ok=ok)

    def run_query(self, query) -> str:
        self.queries.append(query)
        return ""


@pytest.fixture
def patched_docker(monkeypatch):
    """Patch the docker helpers; record the docker exec arg-lists."""
    monkeypatch.setattr(bake, "_container_running", lambda _c: True)
    calls: list = []

    def fake_exec(_container, args):
        calls.append(args)
        return types.SimpleNamespace(stdout="no")

    monkeypatch.setattr(bake, "_docker_exec", fake_exec)
    return calls


def test_sanitize_happy_path(patched_docker) -> None:
    exist = FakeExist()
    report = sanitize(exist, "stable-dracor-api-1")

    # secrets.xml wiped to the stub
    assert ("data/dracor/secrets.xml", bake.SECRETS_STUB) in exist.puts
    # WAL flushed
    assert "xmldb:sync()" in exist.queries
    # .docker_secret deletion was issued
    assert any("rm" in args for args in patched_docker)
    assert report == {"docker_secret_present": "no", "secrets_xml_wiped": True}


def test_sanitize_raises_when_container_down(monkeypatch) -> None:
    monkeypatch.setattr(bake, "_container_running", lambda _c: False)
    with pytest.raises(BakeError, match="not running"):
        sanitize(FakeExist(), "missing-api")


def test_sanitize_raises_when_api_unreachable(patched_docker) -> None:
    with pytest.raises(BakeError, match="not responding"):
        sanitize(FakeExist(ping_ok=False), "stable-dracor-api-1")


def test_sanitize_raises_on_nonempty_admin_password(patched_docker) -> None:
    with pytest.raises(BakeError, match="password is NOT empty"):
        sanitize(FakeExist(password_empty=False), "stable-dracor-api-1")


# --- 5b: capture_provenance ------------------------------------------------


class FakeApi:
    """Stand-in for DraCorApi — serves a canned corpora listing + details."""

    def __init__(self, corpora: dict) -> None:
        # corpora: {name: {"commit", "plays" (list), "repository"}}
        self._corpora = corpora

    def get(self, method=None, corpusname=None, **_kw):
        if method == "corpora":
            return [{"name": name} for name in self._corpora]
        return self._corpora[corpusname]


def test_capture_provenance(monkeypatch) -> None:
    monkeypatch.setattr(bake, "_docker_repo_digest", lambda _img: "sha256:deadbeef")
    api = FakeApi(
        {
            "tat": {
                "commit": "abc123",
                "plays": [{}, {}, {}],
                "repository": "https://github.com/dracor-org/tatdracor",
            }
        }
    )
    prov = bake.capture_provenance(api, "dracor/api:1.3.0")

    assert prov["base_image"] == "dracor/api:1.3.0"
    assert prov["base_image_digest"] == "sha256:deadbeef"
    assert prov["timestamp"].endswith("Z")
    import uuid

    uuid.UUID(prov["system_id"])  # raises if not a valid UUID
    tat = prov["corpora"]["tat"]
    assert tat == {
        "commit": "abc123",
        "branch": "main",
        "num_of_plays": 3,
        "repository": "https://github.com/dracor-org/tatdracor",
    }


# --- 5b: assemble_manifest -------------------------------------------------


_PROVENANCE = {
    "system_id": "sys-1",
    "timestamp": "2026-05-22T10:00:00Z",
    "base_image": "dracor/api:1.3.0",
    "base_image_digest": "sha256:x",
    "corpora": {
        "tat": {
            "commit": "abc",
            "branch": "main",
            "num_of_plays": 3,
            "repository": "https://github.com/dracor-org/tatdracor",
        }
    },
}
_SERVICES = {
    "api": {
        "image": "me/snap:v1",
        "base-image": "dracor/api:1.3.0",
        "version": "1.3.0",
        "existdb": "6.4.0",
    },
    "frontend": {"image": "dracor/frontend:2.6.1"},
}


def _manifest():
    return bake.assemble_manifest(
        _PROVENANCE,
        system_name="test snap",
        system_description="a test",
        security_notice="empty password by default",
        services=_SERVICES,
    )


def test_assemble_manifest_shape() -> None:
    m = _manifest()
    assert m["version"] == "v1"
    assert m["system"]["id"] == "sys-1"
    assert m["system"]["timestamp"] == "2026-05-22T10:00:00Z"
    assert m["services"] == _SERVICES
    corpus = m["corpora"]["tat"]
    assert corpus["num-of-plays"] == 3
    source = corpus["sources"]["tatdracor"]  # source key from the repo URL
    assert source["type"] == "repository"
    assert source["commit"] == "abc"
    assert source["url"] == "https://github.com/dracor-org/tatdracor"


def test_assemble_manifest_source_key_fallback() -> None:
    prov = {**_PROVENANCE, "corpora": {"xyz": {"commit": "c", "num_of_plays": 1}}}
    m = bake.assemble_manifest(
        prov, system_name="n", system_description="d", security_notice="s", services={}
    )
    # No repository -> source key falls back to "<corpus>dracor"
    assert "xyzdracor" in m["corpora"]["xyz"]["sources"]


def test_assembled_manifest_round_trips_through_inspect() -> None:
    """A bake's manifest, as the JSON label, is read back by `inspect`."""
    from dracor_snap.manifest import manifest_from_labels

    m = _manifest()
    assert manifest_from_labels({"org.dracor.manifest": json.dumps(m)}) == m


# --- 5c: runtime files, image labels, Dockerfile ---------------------------


def test_generate_runtime_files_points_compose_at_baked_image() -> None:
    profile = {
        "name": "dracor-snap",
        "services": {
            "api": {"image": "dracor/api:1.3.0"},
            "frontend": {"image": "dracor/frontend:2.6.1"},
        },
    }
    compose_yaml, readme = bake.generate_runtime_files("me/snap:v1", profile)
    parsed = yaml.safe_load(compose_yaml)
    assert parsed["services"]["api"]["image"] == "me/snap:v1"  # swapped
    assert parsed["services"]["frontend"]["image"] == "dracor/frontend:2.6.1"  # untouched
    assert "me/snap:v1" in readme


def test_assemble_image_labels() -> None:
    m = _manifest()
    labels = bake.assemble_image_labels(
        m,
        base_image="dracor/api:1.3.0",
        base_image_digest="sha256:x",
        runtime_compose="services: {}\n",
        runtime_readme="# readme",
    )
    # the round-trip JSON manifest label
    assert json.loads(labels["org.dracor.manifest"]) == m
    # an indexed manifest label
    assert labels["org.dracor.manifest.version"] == "v1"
    # runtime self-sufficiency labels
    assert labels["org.dracor.manifest.runtime.compose-path"] == bake.RUNTIME_COMPOSE_PATH
    decoded = base64.b64decode(labels["org.dracor.manifest.runtime.compose-b64"]).decode()
    assert decoded == "services: {}\n"
    # OCI labels
    assert labels["org.opencontainers.image.base.digest"] == "sha256:x"
    assert labels["org.opencontainers.image.title"] == "test snap"


def test_render_dockerfile() -> None:
    labels = {
        "org.dracor.manifest.version": "v1",
        "org.dracor.manifest": '{"a":"b","c":"d"}',  # quotes — must not need escaping
    }
    text, build_args = bake.render_dockerfile(labels, base_image="dracor/api:1.3.0")

    assert "FROM dracor/api:1.3.0" in text
    assert "COPY --chown=dracor:dracor exist-data /opt/exist/data" in text
    assert "COPY --chown=dracor:dracor runtime /etc/dracor/runtime" in text
    # one build arg per label; values carried verbatim (no Dockerfile escaping)
    assert len(build_args) == len(labels)
    assert '{"a":"b","c":"d"}' in build_args.values()
    # every label key appears in the LABEL block, every arg is declared
    assert '"org.dracor.manifest.version"' in text
    for arg in build_args:
        assert f"ARG {arg}" in text
