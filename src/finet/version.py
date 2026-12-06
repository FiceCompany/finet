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

#: Human-facing release number of this working tree.
VERSION = "1.3.1"

#: Module number used across the folders, builds and product names.
MODULE = "M3"

#: Product name exactly as it appears in the window title, the manifest and the
#: installer metadata.
PRODUCT = f"Fi.Net Kennet ({MODULE}) {VERSION}"

#: Full application name for the About box and the task bar.
APP_NAME = "Fi.Net"

#: Numeric version for Windows file/product metadata (``a.b.c.d``).
VERSION_TUPLE = tuple(int(part) for part in VERSION.split(".")) + (0,)


def version_string() -> str:
    """The one-line version shown in the UI and written to logs."""
    return f"{APP_NAME} {VERSION} ({MODULE})"
