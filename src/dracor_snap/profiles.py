"""Stack profile registry.

A *profile* is a frozen combination of DraCor service image versions known
to work together, shipped as a YAML compose file inside this package. The
registry discovers profiles bundled in `dracor_snap/profiles/` and exposes
helpers to list / load / resolve them by name.

The intent is that upstream DraCor's evolving Docker compose lineup (api
1.0 → 1.3, frontend 2.1 → 2.6, …) is handled by adding a new profile YAML
per release, rather than mutating one shared file.
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path

import yaml


class ProfileNotFoundError(KeyError):
    """Raised when a requested profile name has no matching YAML."""


class ProfileRegistry:
    """Discover and load stack profiles bundled with the package."""

    def __init__(self, profiles_dir: Path | None = None) -> None:
        if profiles_dir is None:
            profiles_dir = Path(str(files("dracor_snap").joinpath("profiles")))
        self._dir = Path(profiles_dir)

    def list(self) -> list[str]:
        """Return sorted profile names (filename stems)."""
        return sorted(p.stem for p in self._dir.glob("*.yaml"))

    def resolve_path(self, name: str) -> Path:
        """Return the on-disk path for a profile name."""
        path = self._dir / f"{name}.yaml"
        if not path.is_file():
            raise ProfileNotFoundError(
                f"profile {name!r} not found in {self._dir} "
                f"(available: {', '.join(self.list()) or 'none'})"
            )
        return path

    def load(self, name: str) -> dict:
        """Return the parsed YAML for a profile."""
        with self.resolve_path(name).open() as fh:
            return yaml.safe_load(fh)

    def read_text(self, name: str) -> str:
        """Return the raw YAML text for a profile (useful for `profiles show`)."""
        return self.resolve_path(name).read_text()
