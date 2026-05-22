"""Tests for the dracor-ops MCP server (dracor_snap.mcp).

The MCP layer is thin: it resolves a stack handle, builds a DraCorSnap and
delegates. These tests exercise that wiring with a fake DraCorSnap — no
Docker, no network — calling each tool's underlying function via the
FunctionTool's ``.fn`` attribute.
"""

import asyncio
import time

import pytest

import dracor_snap.mcp as mcp_mod
from dracor_snap.mcp import (
    bake,
    bake_status,
    diagnose,
    get_manifest,
    inspect_image,
    list_dracor_corpora,
    load_corpus,
    mcp,
    restore,
    stack_status,
    start_stack,
    stop_stack,
)


# --------------------------------------------------------------------------
# A fake DraCorSnap — records calls, returns canned values.
# --------------------------------------------------------------------------


class FakeSnap:
    """Stand-in for DraCorSnap; records the calls the MCP tools make."""

    instances: list["FakeSnap"] = []

    def __init__(self, name=None, port_offset=0, api_base_url=None):
        self.name = name
        self.port_offset = port_offset
        self._api_url = api_base_url or f"http://localhost:{8088 + port_offset}/api/v1"
        self.calls: list[tuple] = []
        FakeSnap.instances.append(self)

    # accessors the tools read
    @property
    def api_base_url(self):
        return self._api_url

    @property
    def frontend_url(self):
        return self._api_url.split("/api")[0]

    @property
    def services(self):
        return {"api": {"container": "c1", "image": "dracor/api:1.3.0"},
                "frontend": None, "metrics": None, "triplestore": None}

    # operations
    def run(self, compose_file=None, url=None):
        self.calls.append(("run", compose_file))
        return True

    def down(self, volumes=False):
        self.calls.append(("down", volumes))
        return True

    def list_corpora(self):
        return [{"name": "ger", "title": "GerDraCor"}]

    def get_manifest(self):
        return {"version": "v1", "corpora": {"ger": {}}}

    def bake(self, tag, **kw):
        self.calls.append(("bake", tag, kw))
        return {"tag": tag, "pushed": kw.get("push", False),
                "corpora": ["ger"], "platforms": ["linux/amd64"],
                "manifest_bytes": 123}

    def load_corpus(self, corpus, branch="main"):
        self.calls.append(("load_corpus", corpus, branch))
        return True

    def load_corpus_from_repo(self, **kw):
        self.calls.append(("load_corpus_from_repo", kw))
        return True

    def load_corpus_from_api(self, **kw):
        self.calls.append(("load_corpus_from_api", kw))
        return True

    def load_corpus_from_files(self, **kw):
        self.calls.append(("load_corpus_from_files", kw))
        return True


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    """Patch in FakeSnap and reset the module-level handle / job registry."""
    FakeSnap.instances = []
    monkeypatch.setattr(mcp_mod, "DraCorSnap", FakeSnap)
    monkeypatch.setattr(mcp_mod, "_LAST_STACK", None)
    mcp_mod._BAKE_JOBS.clear()
    yield
    mcp_mod._BAKE_JOBS.clear()


# --------------------------------------------------------------------------
# Server registration
# --------------------------------------------------------------------------


def test_all_tools_register():
    tools = asyncio.run(mcp.get_tools())
    assert set(tools) == {
        "start_stack", "stop_stack", "stack_status", "load_corpus",
        "bake", "bake_status", "restore", "inspect_image", "get_manifest",
        "diagnose", "list_dracor_corpora",
    }


def test_load_corpus_method_is_an_enum():
    tools = asyncio.run(mcp.get_tools())
    method = tools["load_corpus"].parameters["properties"]["method"]
    assert method["enum"] == ["native", "repo", "api", "dir"]


# --------------------------------------------------------------------------
# Stack-handle resolution
# --------------------------------------------------------------------------


def test_resolve_stack_explicit_handle():
    stack = mcp_mod._resolve_stack("s2", 100, None)
    assert stack == {"name": "s2", "port_offset": 100, "api_url": None}


def test_resolve_stack_falls_back_to_last_stack(monkeypatch):
    monkeypatch.setattr(mcp_mod, "_LAST_STACK",
                        {"name": "prev", "port_offset": 50, "api_url": None})
    stack = mcp_mod._resolve_stack(None, 0, None)
    assert stack["name"] == "prev" and stack["port_offset"] == 50


def test_start_stack_records_most_recent(monkeypatch):
    monkeypatch.setattr(mcp_mod, "_LAST_STACK", None)
    start_stack.fn(profile="latest", name="s2", port_offset=100)
    assert mcp_mod._LAST_STACK["name"] == "s2"
    # a later tool with no handle reuses it
    stack = mcp_mod._resolve_stack(None, 0, None)
    assert stack["name"] == "s2"


# --------------------------------------------------------------------------
# Lifecycle tools
# --------------------------------------------------------------------------


def test_start_stack_returns_handle_and_services():
    result = start_stack.fn(profile="latest", name="t1", port_offset=0)
    assert result["ok"] is True
    assert result["handle"]["name"] == "t1"
    assert "api" in result["services"]


def test_start_stack_unknown_profile_errors():
    result = start_stack.fn(profile="no-such-profile")
    assert result["ok"] is False
    assert "not found" in result["error"].lower()


def test_stop_stack_passes_remove_volumes():
    stop_stack.fn(name="t1", remove_volumes=True)
    assert FakeSnap.instances[-1].calls == [("down", True)]


def test_stack_status_reports_corpora():
    result = stack_status.fn(name="t1")
    assert result["reachable"] is True
    assert result["corpora"][0]["name"] == "ger"


# --------------------------------------------------------------------------
# load_corpus — validation + dispatch
# --------------------------------------------------------------------------


def test_load_corpus_rejects_include_with_exclude():
    result = load_corpus.fn(method="repo", repo="gerdracor",
                            include=["a"], exclude=["b"])
    assert result["ok"] is False
    assert "mutually exclusive" in result["error"]


def test_load_corpus_rejects_as_with_into():
    result = load_corpus.fn(method="repo", repo="gerdracor",
                            as_name="x", into="y")
    assert result["ok"] is False
    assert "mutually exclusive" in result["error"]


def test_load_corpus_native_needs_corpus():
    result = load_corpus.fn(method="native")
    assert result["ok"] is False
    assert "corpus" in result["error"]


def test_load_corpus_native_dispatches():
    result = load_corpus.fn(method="native", corpus="ger")
    assert result["ok"] is True
    assert FakeSnap.instances[-1].calls[0] == ("load_corpus", "ger", "main")


def test_load_corpus_repo_passes_filters():
    load_corpus.fn(method="repo", repo="gerdracor", include=["a", "b"],
                   commit="abc123")
    name, kw = FakeSnap.instances[-1].calls[0]
    assert name == "load_corpus_from_repo"
    assert kw["include"] == ["a", "b"] and kw["commit"] == "abc123"


def test_load_corpus_dir_needs_target_name():
    result = load_corpus.fn(method="dir", path="/tmp/tei")
    assert result["ok"] is False
    assert "as_name" in result["error"] or "into" in result["error"]


# --------------------------------------------------------------------------
# bake — background job + poll
# --------------------------------------------------------------------------


def test_bake_returns_job_id_then_completes():
    started = bake.fn(tag="me/dracor:v1", name="t1", push=False)
    assert started["status"] == "running"
    job_id = started["job_id"]

    # the bake runs in a daemon thread; FakeSnap.bake returns fast
    for _ in range(50):
        status = bake_status.fn(job_id)
        if status["status"] != "running":
            break
        time.sleep(0.02)

    assert status["status"] == "done"
    assert status["result"]["tag"] == "me/dracor:v1"
    assert status["finished"] is not None


def test_bake_status_unknown_job():
    result = bake_status.fn("deadbeef")
    assert "error" in result


# --------------------------------------------------------------------------
# restore
# --------------------------------------------------------------------------


def test_restore_summarises_replay(monkeypatch):
    fake_snap = FakeSnap(name="r1", port_offset=0)

    def fake_system_from_manifest(source, **kw):
        return {
            "snap": fake_snap,
            "replay": {"ok": True, "sources": [{"corpus": "ger", "ok": True}]},
            "verification": {"ok": True},
        }

    import dracor_snap.restore as restore_mod

    monkeypatch.setattr(restore_mod, "system_from_manifest",
                        fake_system_from_manifest)

    result = restore.fn(source="me/dracor:v1", name="r1")
    assert result["ok"] is True
    assert result["sources"][0]["corpus"] == "ger"
    assert mcp_mod._LAST_STACK["name"] == "r1"


def test_restore_surfaces_restore_error(monkeypatch):
    import dracor_snap.restore as restore_mod
    from dracor_snap.restore import RestoreError

    def boom(source, **kw):
        raise RestoreError("bad manifest")

    monkeypatch.setattr(restore_mod, "system_from_manifest", boom)
    result = restore.fn(source="no/such:image")
    assert result["ok"] is False
    assert "bad manifest" in result["error"]


# --------------------------------------------------------------------------
# static reads
# --------------------------------------------------------------------------


def test_inspect_image_reads_manifest(monkeypatch):
    import json

    import dracor_snap.images as images

    manifest = {"version": "v1", "corpora": {"ger": {}}}
    monkeypatch.setattr(images, "get_labels_from_docker_image",
                        lambda _img: {"org.dracor.manifest": json.dumps(manifest)})
    result = inspect_image.fn("some/image:tag")
    assert result["ok"] is True
    assert result["manifest"]["version"] == "v1"


def test_inspect_image_errors_on_unlabelled(monkeypatch):
    import dracor_snap.images as images

    monkeypatch.setattr(images, "get_labels_from_docker_image", lambda _img: {})
    result = inspect_image.fn("bare/image:tag")
    assert result["ok"] is False
    assert "no labels" in result["error"].lower()


def test_get_manifest_returns_running_manifest():
    result = get_manifest.fn(name="t1")
    assert result["ok"] is True
    assert result["manifest"]["version"] == "v1"


# --------------------------------------------------------------------------
# environment & discovery
# --------------------------------------------------------------------------


def test_diagnose_delegates_to_doctor(monkeypatch):
    import dracor_snap.doctor as doctor

    monkeypatch.setattr(
        doctor, "diagnose",
        lambda: {"ok": True, "summary": "all good", "checks": []},
    )
    assert diagnose.fn() == {"ok": True, "summary": "all good", "checks": []}


def test_list_dracor_corpora_shows_registry_and_repo_names(monkeypatch):
    import dracor_snap.registry as registry_mod
    from dracor_snap.registry import CorpusRegistryEntry

    sample = [
        CorpusRegistryEntry(
            name="bash", title="Bashkir Drama Corpus",
            repository="https://github.com/dracor-org/bashdracor",
            status="published"),
        CorpusRegistryEntry(
            name="ger", title="German Drama Corpus",
            repository="https://github.com/dracor-org/gerdracor",
            status="draft"),
    ]

    class FakeRegistry:
        def __init__(self, *a, **k):
            self.entries: list = []

        def fetch(self):
            self.entries = sample
            return sample

        def __iter__(self):
            return iter(self.entries)

        def by_status(self, status):
            return [e for e in self.entries if e.status == status]

        def statuses(self):
            return ["published", "draft"]

    monkeypatch.setattr(registry_mod, "CorpusRegistry", FakeRegistry)

    result = list_dracor_corpora.fn()
    assert result["ok"] is True and result["count"] == 2
    bash = next(c for c in result["corpora"] if c["name"] == "bash")
    # the whole point: registry name ("bash") differs from the repo ("bashdracor")
    assert bash["repo"] == "bashdracor"
    assert bash["owner"] == "dracor-org"

    published = list_dracor_corpora.fn(status="published")
    assert [c["name"] for c in published["corpora"]] == ["bash"]
