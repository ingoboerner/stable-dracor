"""Unit tests for the ProfileRegistry (the evolving-compose mechanism)."""

import pytest

from dracor_snap.profiles import ProfileNotFoundError, ProfileRegistry


@pytest.fixture
def registry() -> ProfileRegistry:
    return ProfileRegistry()


def test_list_includes_shipped_profiles(registry: ProfileRegistry) -> None:
    names = registry.list()
    assert "api-1.0" in names
    assert "api-1.3" in names
    assert "latest" in names


def test_list_is_sorted(registry: ProfileRegistry) -> None:
    names = registry.list()
    assert names == sorted(names)


def test_load_returns_dict_with_services(registry: ProfileRegistry) -> None:
    profile = registry.load("api-1.3")
    assert "services" in profile
    assert set(profile["services"].keys()) == {"api", "frontend", "metrics", "fuseki"}
    assert profile["services"]["api"]["image"] == "dracor/api:1.3.0"


def test_latest_mirrors_api_1_3(registry: ProfileRegistry) -> None:
    """Phase 1 invariant: latest.yaml is functionally identical to api-1.3.yaml.

    When the upstream lineup advances, bump both files in lockstep.
    """
    latest = registry.load("latest")
    pinned = registry.load("api-1.3")
    assert latest["services"] == pinned["services"]


def test_resolve_path_exists(registry: ProfileRegistry) -> None:
    path = registry.resolve_path("api-1.0")
    assert path.is_file()
    assert path.suffix == ".yaml"


def test_unknown_profile_raises(registry: ProfileRegistry) -> None:
    with pytest.raises(ProfileNotFoundError):
        registry.load("nope-does-not-exist")


def test_read_text_returns_yaml_string(registry: ProfileRegistry) -> None:
    text = registry.read_text("api-1.3")
    assert text.startswith("# Stack profile")
    assert "dracor/api:1.3.0" in text
