"""#76 — a save must not repolish or refont what did not change.

The native crash reported from the Network tab was traced to whole-tree Qt work
performed on every settings save: ``QApplication.setFont`` was called even when
the family was untouched (an empty family reset the application font each
time), and the stylesheet was only guarded against identical text.  Both are
observable without a window — the "application" here is a recorder — so this
suite pins the no-op behaviour down.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PyQt6.QtGui import QFont  # noqa: E402

from finet.ui import themes  # noqa: E402


class _App:
    """Stands in for QApplication: records what the theme module asks of it."""

    def __init__(self, font: QFont) -> None:
        self._font = font
        self._sheet = ""
        self.fonts: list[QFont] = []
        self.sheets: list[str] = []

    def font(self) -> QFont:
        return self._font

    def setFont(self, font: QFont) -> None:
        self.fonts.append(font)
        self._font = QFont(font)

    def styleSheet(self) -> str:
        return self._sheet

    def setStyleSheet(self, sheet: str) -> None:
        self.sheets.append(sheet)
        self._sheet = sheet


def _reset() -> None:
    themes._last_stylesheet = ""
    themes._last_font_family = None
    themes._default_font = None


def test_same_theme_is_applied_once() -> None:
    _reset()
    app = _App(QFont())
    themes.apply_theme(app, "Darkness")
    themes.apply_theme(app, "Darkness")
    assert len(app.sheets) == 1, len(app.sheets)


def test_theme_alias_is_the_same_sheet() -> None:
    _reset()
    app = _App(QFont())
    themes.apply_theme(app, "Dark")
    themes.apply_theme(app, "Darkness")
    assert len(app.sheets) == 1, len(app.sheets)


def test_same_font_family_is_applied_once() -> None:
    _reset()
    app = _App(QFont())
    themes.apply_interface_font(app, "Verdana")
    themes.apply_interface_font(app, "Verdana")
    assert len(app.fonts) == 1, len(app.fonts)
    assert app.font().family() == "Verdana"


def test_no_family_resets_the_application_font_once() -> None:
    _reset()
    app = _App(QFont())
    themes.apply_interface_font(app, "Verdana")
    themes.apply_interface_font(app, "")
    themes.apply_interface_font(app, "")
    # One set for the chosen family, one to go back to the default; the saves
    # that follow must not touch the application font at all.
    assert len(app.fonts) == 2, len(app.fonts)
    assert app.font().family() == themes._default_font.family()


def test_font_switch_back_and_forth_stays_minimal() -> None:
    _reset()
    app = _App(QFont())
    themes.apply_interface_font(app, "Verdana")
    themes.apply_interface_font(app, "")
    themes.apply_interface_font(app, "Verdana")
    themes.apply_interface_font(app, "Verdana")
    themes.apply_interface_font(app, "")
    assert len(app.fonts) == 4, len(app.fonts)


def main() -> int:
    tests = [
        test_same_theme_is_applied_once,
        test_theme_alias_is_the_same_sheet,
        test_same_font_family_is_applied_once,
        test_no_family_resets_the_application_font_once,
        test_font_switch_back_and_forth_stays_minimal,
    ]
    failed = 0
    for test in tests:
        try:
            test()
        except AssertionError as exc:
            failed += 1
            print(f"  [FAIL] {test.__name__}: {exc}")
        else:
            print(f"  [ok] {test.__name__}")
    print()
    print(f"{len(tests) - failed}/{len(tests)} checks passed")
    print("RESULT: " + ("FAIL" if failed else "PASS"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
