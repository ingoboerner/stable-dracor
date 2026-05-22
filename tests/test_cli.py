"""CLI surface tests using Click's CliRunner.

These exercise the CLI's parsing + dispatch layer without spinning up
Docker. Commands that construct a DraCorSnap (`up`, `down`, `status`,
`list-corpora`, `remove`, `load *`) are only checked at the `--help` /
argument-validation level here; their execution against a real stack is
integration-tier work (tests/integration/).

`inspect` is fully exercised — it needs only `docker inspect`, mocked here.
"""

import pytest
from click.testing import CliRunner

from dracor_snap.cli import main


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def test_help_lists_all_commands(runner: CliRunner) -> None:
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    for cmd in (
        "up", "down", "status", "profiles", "list-corpora", "remove", "inspect", "bake",
        "restore", "load", "load-from-repo", "load-from-api", "load-from-dir",
    ):
        assert cmd in result.output


def test_help_lists_global_multistack_options(runner: CliRunner) -> None:
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    for opt in ("--name", "--port-offset", "--api-url"):
        assert opt in result.output


def test_version(runner: CliRunner) -> None:
    result = runner.invoke(main, ["--version"])
    assert result.exit_code == 0
    assert "dracor-snap" in result.output


def test_profiles_list(runner: CliRunner) -> None:
    result = runner.invoke(main, ["profiles", "list"])
    assert result.exit_code == 0
    for name in ("api-1.0", "api-1.3", "latest"):
        assert name in result.output


def test_profiles_show(runner: CliRunner) -> None:
    result = runner.invoke(main, ["profiles", "show", "api-1.3"])
    assert result.exit_code == 0
    assert "dracor/api:1.3.0" in result.output


def test_profiles_show_unknown_errors(runner: CliRunner) -> None:
    result = runner.invoke(main, ["profiles", "show", "nope"])
    assert result.exit_code != 0
    assert "not found" in result.output.lower()


def test_load_help_mentions_native_loader(runner: CliRunner) -> None:
    result = runner.invoke(main, ["load", "--help"])
    assert result.exit_code == 0
    assert "native" in result.output.lower()


def test_load_from_repo_rejects_exclude_with_include(runner: CliRunner) -> None:
    result = runner.invoke(
        main, ["load-from-repo", "gerdracor", "--exclude", "a", "--include", "b"]
    )
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output.lower()


def test_load_from_repo_rejects_as_with_into(runner: CliRunner) -> None:
    result = runner.invoke(main, ["load-from-repo", "gerdracor", "--as", "x", "--into", "y"])
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output.lower()


def test_load_from_dir_requires_as_or_into(runner: CliRunner, tmp_path) -> None:
    result = runner.invoke(main, ["load-from-dir", str(tmp_path)])
    assert result.exit_code != 0
    assert "--as" in result.output and "--into" in result.output


def test_load_from_dir_rejects_missing_path(runner: CliRunner) -> None:
    result = runner.invoke(main, ["load-from-dir", "/no/such/dir", "--as", "x"])
    assert result.exit_code != 0


def test_inspect_prints_manifest_from_json_label(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    import dracor_snap.images as images

    manifest = {
        "version": "v1",
        "system": {"id": "abc-123"},
        "services": {},
        "corpora": {"ger": {"corpusname": "ger"}},
    }
    monkeypatch.setattr(
        images,
        "get_labels_from_docker_image",
        lambda _img: {"org.dracor.manifest": json.dumps(manifest)},
    )
    result = runner.invoke(main, ["inspect", "some/image:tag"])
    assert result.exit_code == 0
    assert '"version": "v1"' in result.output
    assert '"ger"' in result.output


def test_inspect_prints_manifest_from_indexed_labels(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dracor_snap.images as images

    sample_labels = {
        "org.dracor.manifest.version": "v1",
        "org.dracor.manifest.system.id": "abc-123",
        "org.dracor.manifest.corpora": "ger",
        "org.dracor.manifest.corpora.ger.corpusname": "ger",
    }
    monkeypatch.setattr(images, "get_labels_from_docker_image", lambda _img: sample_labels)

    result = runner.invoke(main, ["inspect", "some/image:tag"])
    assert result.exit_code == 0
    assert '"version": "v1"' in result.output
    assert '"ger"' in result.output


def test_inspect_errors_on_unlabelled_image(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    import dracor_snap.images as images

    monkeypatch.setattr(images, "get_labels_from_docker_image", lambda _img: {})
    result = runner.invoke(main, ["inspect", "bare/image:tag"])
    assert result.exit_code != 0
    assert "no labels" in result.output.lower()


def test_bake_help_lists_options(runner: CliRunner) -> None:
    result = runner.invoke(main, ["bake", "--help"])
    assert result.exit_code == 0
    for opt in ("--profile", "--platform", "--push", "--no-sanitize"):
        assert opt in result.output


def test_down_help_mentions_volumes(runner: CliRunner) -> None:
    result = runner.invoke(main, ["down", "--help"])
    assert result.exit_code == 0
    assert "--volumes" in result.output


def test_restore_help_lists_options(runner: CliRunner) -> None:
    result = runner.invoke(main, ["restore", "--help"])
    assert result.exit_code == 0
    for opt in ("--profile", "--compose-file", "--no-verify"):
        assert opt in result.output


def test_restore_errors_on_unresolvable_source(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SOURCE that is neither a manifest file nor a labelled image fails cleanly."""
    import dracor_snap.restore as restore

    monkeypatch.setattr(restore, "get_labels_from_docker_image", lambda _img: {})
    result = runner.invoke(main, ["restore", "no/such:image"])
    assert result.exit_code != 0
    assert "neither a manifest file nor a labelled" in result.output
