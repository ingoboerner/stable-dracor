"""dracor-snap — manage a local DraCor stack from published Docker images.

The main class is :class:`DraCorSnap`. The legacy name ``StableDraCor`` is
kept as an alias for one release so existing notebooks and tutorials keep
working; new code should use ``DraCorSnap``.

This is the Phase 1 package skeleton. Most code still lives in client.py
(unchanged from the legacy stabledracor monolith); subsequent phases
decompose it into smaller modules.
"""

from dracor_snap.client import DraCorSnap

# Backwards-compatible alias — to be removed after one release.
StableDraCor = DraCorSnap

__all__ = ["DraCorSnap", "StableDraCor", "__version__"]

try:
    from importlib.metadata import version as _pkg_version

    __version__ = _pkg_version("dracor-snap")
except Exception:
    __version__ = "0.0.0+unknown"
