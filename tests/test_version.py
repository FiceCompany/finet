"""One version, everywhere.

The 1.2.x line drifted: the tree called itself 1.2.3 in the signed manifest,
3.0.0 in the package and 3.1.0 in the project metadata, while the folder said
1.2.4 and the shipped exe said 1.2.2.  Users could not tell a build apart from
a bugfix, and the manifest check compares the product string exactly, so a
forgotten bump silently breaks release verification.

``finet.version`` is now the only place the number lives; this suite pins every
copy that has to agree with it, and fails on stale literals anywhere in the
source tree.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_version.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir

import finet  # noqa: E402
from finet import version  # noqa: E402
from finet.core import integrity  # noqa: E402

checks = 0
failed = 0


def check(condition: bool, label: str, detail: str = "") -> None:
    global checks, failed
    checks += 1
    if condition:
        print(f"  [ok] {label}")
    else:
        failed += 1
        print(f"  [FAIL] {label}" + (f" — {detail}" if detail else ""))


def test_single_source() -> None:
    print("\n-- version: one number, one place --")
    check(bool(re.fullmatch(r"\d+\.\d+\.\d+", version.VERSION)),
          "VERSION is a plain x.y.z release number", version.VERSION)
    check(version.PRODUCT == f"Fi.Net Kennet (M3) {version.VERSION}",
          "the product string is derived from VERSION", version.PRODUCT)
    check(finet.__version__ == version.VERSION,
          "the package __version__ matches", finet.__version__)
    check(integrity.PRODUCT == version.PRODUCT,
          "the signed manifest expects the same product", integrity.PRODUCT)
    check(version.VERSION_TUPLE[:3] == tuple(int(p) for p in version.VERSION.split(".")),
          "the Windows metadata tuple follows VERSION", str(version.VERSION_TUPLE))
    check(version.version_string().endswith(f"({version.MODULE})"),
          "the UI line carries the module number", version.version_string())


def test_pyproject_and_readme() -> None:
    print("\n-- version: the project metadata agrees --")
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject)
    check(match is not None and match.group(1) == version.VERSION,
          "pyproject.toml pins the same version",
          match.group(1) if match else "no version field")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    check(f"Fi.Net Kennet (Module 3) {version.VERSION}" in readme,
          "the README installs from this folder", "cd path not updated")


def test_release_documents() -> None:
    print("\n-- version: the release documents agree --")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    release = (ROOT / "RELEASE_README.txt").read_text(encoding="utf-8")
    licence = (ROOT / "LICENSE.md").read_text(encoding="utf-8")
    check(f"Публичный релиз: {version.VERSION}" in release,
          "the release notes name this version", release.splitlines()[1] if release else "")
    check(f"Fi.Net Kennet (Module 3) {version.VERSION}" in release,
          "the release notes carry the product name")
    check("Fi.Net Source-Available License 1.0" in readme
          and "Fi.Net Source-Available License 1.0" in licence,
          "README and LICENSE name the same licence")
    check("Официальные каналы" in readme and "Официальные каналы" in release,
          "both user documents name the official channels")
    for script in ("build.bat", "build_wss.bat"):
        text = (ROOT / script).read_text(encoding="utf-8", errors="replace")
        check("LICENSE.md" in text and "README-RU.txt" in text,
              f"{script} ships the licence and the user guide")


def test_no_stale_literals() -> None:
    print("\n-- version: no stale numbers left in the tree --")
    stale = (
        {f"1.2.{n}" for n in range(0, 10)}
        | {f"1.3.{n}" for n in range(0, 10)}
    ) - {version.VERSION}
    stale |= {"3.0.0", "3.1.0"}
    offenders: list[str] = []
    for path in sorted((ROOT / "src").rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), 1):
            if any(f'"{bad}"' in line or f"'{bad}'" in line for bad in stale):
                offenders.append(f"{path.relative_to(ROOT)}:{line_no}")
    check(not offenders, "no module hard-codes an older version",
          ", ".join(offenders[:5]))

    main_py = (ROOT / "main.py").read_text(encoding="utf-8")
    check(not any(f'"{bad}"' in main_py for bad in stale),
          "the launcher carries no version of its own")


def test_about_dialog_shows_it() -> None:
    print("\n-- version: the About box prints it --")
    from PyQt6.QtWidgets import QApplication

    from finet.ui.info import AboutDialog, VERSION_LINE

    app = QApplication.instance() or QApplication([])
    check(VERSION_LINE == version.version_string(),
          "the About line is the shared version", VERSION_LINE)
    from PyQt6.QtWidgets import QWidget

    dialog = AboutDialog(None)
    texts = " ".join(
        str(getattr(child, "text")())
        for child in dialog.findChildren(QWidget)
        if callable(getattr(child, "text", None))
    )
    check(version.VERSION in texts, "the dialog shows the release number", texts[:120])
    dialog.deleteLater()
    app.processEvents()


def main() -> int:
    test_single_source()
    test_pyproject_and_readme()
    test_release_documents()
    test_no_stale_literals()
    test_about_dialog_shows_it()
    print(f"\n{checks - failed}/{checks} checks passed")
    print("RESULT: PASS" if not failed else "RESULT: FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
