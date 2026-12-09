"""Single source of truth for the product's identity and version.

Every place that has to print or compare a version — the package ``__version__``,
``pyproject.toml``, the signed release manifest in :mod:`finet.core.integrity`
and the window title — used to carry its own copy, and the copies had drifted
apart (the tree called itself 1.2.3 in the manifest, 3.0.0 in the package and
3.1.0 in the project metadata).

This module is deliberately import-free: the integrity check imports it before
Qt exists, and the build scripts read the same numbers by regex.

When the release line moves, edit ``VERSION`` here and in ``pyproject.toml`` —
``tests/test_version.py`` fails if the two disagree.
"""
from __future__ import annotations

VERSION = "1.4.0"

MODULE = "M3"

PRODUCT = f"Fi.Net Kennet ({MODULE}) {VERSION}"

APP_NAME = "Fi.Net"

VERSION_TUPLE = tuple(int(part) for part in VERSION.split(".")) + (0,)


def version_string() -> str:
    """The one-line version shown in the UI and written to logs."""
    return f"{APP_NAME} {VERSION} ({MODULE})"
