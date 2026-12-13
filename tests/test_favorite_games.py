"""Favourite games, the custom-game filter and the renamed themes.

Covers the 1.2.3 feature set end to end without the network:

* the built-in catalogue is large enough and holds the expected titles;
* received lists are re-validated (limit, duplicates, blacklist, banners);
* the encrypted blacklist rejects profanity but accepts real titles;
* an account keeps its games through save/load and media profiles carry them;
* the profile card shows a «Любимые игры» button and slides the panel open;
* the theme registry exposes the new names while old accounts keep working.
"""
from __future__ import annotations

import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core.account import Account, update_mutable_profile
from finet.core.config import THEMES as CONFIG_THEMES
from finet.core.gamefilter import validate_game_name
from finet.core.games import (
    CATALOG,
    MAX_FAVORITE_GAMES,
    catalog_names,
    clean_games,
)
from finet.ui.themes import DEFAULT_THEME, THEMES, THEME_NAMES, normalize_theme

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


def make_account() -> Account:
    from finet.core.account import register_account

    return register_account("Alice", "secret", "#00FF41", "Verdana")


def test_catalog() -> None:
    print("\n-- built-in catalogue --")
    names = catalog_names()
    check("the catalogue holds at least 100 titles", len(CATALOG) >= 100, str(len(CATALOG)))
    check("catalogue names are unique", len(names) == len(set(names)), str(len(names)))
    check(
        "the requested titles are present",
        "The Binding of Isaac: Rebirth" in names and "Deltarune" in names,
    )
    check("the catalogue is sorted for the picker", names == sorted(names, key=str.casefold))


def test_validation() -> None:
    print("\n-- custom game moderation --")
    for raw, expected in (
        ("Deltarune", ""),
        ("The Binding of Isaac: Rebirth", ""),
        ("My Cool Game", ""),
        ("fuck", "banned"),
        ("f u c k", "banned"),
        ("пизда", "banned"),
        ("http://example.com/game", "url"),
        ("!!!", "chars"),
        ("a", "too_short"),
        ("x" * 60, "too_long"),
    ):
        _name, error, _custom = validate_game_name(raw)
        check(f"{raw!r} -> {expected or 'accepted'}", error == expected, error or "ok")

    jpeg = "data:image/jpeg;base64,"  # deliberately not a banner: dropped
    games = clean_games(
        [
            {"name": "Deltarune", "custom": True, "banner": jpeg},  # catalogue: no banner
            {"name": "deltarune", "custom": True},  # duplicate
            {"name": "My Cool Game", "custom": False, "banner": ""},
            "Hollow Knight",
            {"name": "fuck"},
            {"name": ""},
            42,
            {"name": "Celeste", "custom": False, "banner": "Zm9v"},
        ]
    )
    check(
        "duplicates and invalid names are dropped",
        [g["name"] for g in games] == ["Deltarune", "My Cool Game", "Hollow Knight", "Celeste"],
        str([g["name"] for g in games]),
    )
    check("catalogue titles never carry a banner", games[0]["banner"] == "")
    check("a bogus banner is dropped", games[1]["banner"] == "")
    check("the custom flag is recomputed, not trusted", games[1]["custom"] is True)

    many = clean_games([{"name": f"Custom Game {i}"} for i in range(40)])
    check(
        f"a received list is capped at {MAX_FAVORITE_GAMES}",
        len(many) == MAX_FAVORITE_GAMES,
        str(len(many)),
    )
    check("garbage instead of a list yields no games", clean_games("Deltarune") == [])


def test_account_persistence() -> None:
    print("\n-- account storage --")
    account = make_account()
    games = [{"name": "Deltarune"}, {"name": "My Cool Game", "banner": ""}]
    update_mutable_profile(account, "secret", favorite_games=games, theme="Modern-like")
    check("games are stored on the account", [g["name"] for g in account.favorite_games]
          == ["Deltarune", "My Cool Game"], str(account.favorite_games))
    check("the modern theme is stored as chosen", account.theme == "Modern-like")

    restored = Account.from_dict(account.to_dict())
    check(
        "games survive a save/load roundtrip",
        [g["name"] for g in restored.favorite_games] == ["Deltarune", "My Cool Game"],
        str(restored.favorite_games),
    )
    rich = restored.public_profile(include_media=True)
    lean = restored.public_profile(include_media=False)
    check("a media profile carries the games", "favorite_games" in rich)
    check("a lean profile stays small", "favorite_games" not in lean)

    update_mutable_profile(restored, "secret", favorite_games=[])
    check(
        "clearing the list is saved, not ignored",
        restored.favorite_games == []
        and restored.public_profile(include_media=True)["favorite_games"] == [],
    )


def test_themes() -> None:
    print("\n-- themes --")
    check("the UI offers exactly the eight documented themes",
          tuple(CONFIG_THEMES) == THEME_NAMES, str(CONFIG_THEMES))
    check("Brutalist was renamed", normalize_theme("Brutalist") == "Toxic Green")
    check("Classic was renamed", normalize_theme("Classic") == "GrayClassic")
    check("old Darkness accounts still work", normalize_theme("Dark") == "Darkness")
    check("the modern alias resolves", normalize_theme("Modern") == "Modern-like")
    check("Dark10's short aliases resolve",
          normalize_theme("Dark10") == "Dark10's"
          and normalize_theme("Dark10s") == "Dark10's")
    dark10 = THEMES["Dark10's"]
    check("Dark10's has the graphite palette",
          "#1B1A19" in dark10 and "#232220" in dark10 and "#6BC260" in dark10)
    check("Dark10's keeps square 3-4 px corners",
          "border-radius: 4px" in dark10 and "border-radius: 10px" not in dark10)
    from finet.ui.themes import is_chinatown_theme, is_dark10_theme, is_dark_theme

    check("Dark10's is a dark theme with its own helper",
          is_dark10_theme("Dark10's") and not is_dark10_theme("Modern-like")
          and is_dark_theme("Dark10's"))
    china = THEMES["Chinatown"]
    check("Chinatown has the lacquered burgundy palette",
          "#140D0E" in china and "#231618" in china and "#E89B3C" in china)
    check("Chinatown keeps the sakura accent and warm jade online state",
          "#F2A6B3" in china and "#52B788" in china)
    check("Chinatown is a dark theme with its own helper",
          is_chinatown_theme("Chinatown") and not is_chinatown_theme("Dark10's")
          and is_dark_theme("Chinatown"))
    check("unknown names fall back safely", normalize_theme("Nope") == DEFAULT_THEME)
    modern = THEMES["Modern-like"]
    check("Modern-like has a real stylesheet", len(modern.strip()) > 200, str(len(modern)))
    check(
        "Modern-like styles the chrome, not chat bubbles",
        "QTabBar::tab" in modern and "QScrollBar" in modern,
    )
    check("the Telegram/Discord sheet is the default", DEFAULT_THEME == "Modern-like", DEFAULT_THEME)
    check(
        "Modern-like draws rounded controls and an accent default button",
        "border-radius: 10px" in modern and "QPushButton:default" in modern,
    )
    check(
        "Modern-like underlines the selected tab with the accent",
        "QTabBar::tab:selected" in modern and "#22d3ee" in modern,
    )
    check("Toxic Green is still the brutalist sheet",
          "#00FF41" in THEMES["Toxic Green"] and "Consolas" in THEMES["Toxic Green"])


def test_profile_card_panel() -> None:
    print("\n-- profile card games panel --")
    from PyQt6.QtWidgets import QApplication

    from finet.ui.widgets import ProfileDialog

    app = QApplication.instance() or QApplication([])
    games = [
        {"name": "Deltarune"},
        {"name": "The Binding of Isaac: Rebirth"},
        {"name": "My Cool Game", "banner": ""},
    ]
    dialog = ProfileDialog(
        {"nid": "A" * 64, "name": "Alice", "favorite_games": games},
    )
    check("the profile shows a games button", dialog.games_btn.text() != "")
    check("the button is enabled when the list is not empty", dialog.games_btn.isEnabled())
    check("the games panel starts collapsed", dialog.games_panel.isHidden())
    target = dialog.games_panel.target_height()
    check("the panel target covers the rows", target == min(260, 3 * 46 + 24), str(target))

    dialog.games_btn.setChecked(True)
    deadline = time.time() + 2.0
    while time.time() < deadline and dialog.games_panel.maximumHeight() < target:
        app.processEvents()
        time.sleep(0.01)
    check("opening the panel expands it", dialog.games_panel.maximumHeight() == target,
          str(dialog.games_panel.maximumHeight()))
    check("the expanded panel is visible", not dialog.games_panel.isHidden())

    dialog.games_btn.setChecked(False)
    deadline = time.time() + 2.0
    while time.time() < deadline and dialog.games_panel.maximumHeight() > 0:
        app.processEvents()
        time.sleep(0.01)
    check("closing the panel collapses it", dialog.games_panel.maximumHeight() == 0,
          str(dialog.games_panel.maximumHeight()))
    # Qt delivers ``finished`` just after the last valueChanged, so the hide
    # lands on the following event-loop turn.
    deadline = time.time() + 2.0
    while time.time() < deadline and not dialog.games_panel.isHidden():
        app.processEvents()
        time.sleep(0.01)
    check("the collapsed panel is hidden", dialog.games_panel.isHidden())

    empty = ProfileDialog({"nid": "B" * 64, "name": "Bob"})
    check("a profile without games disables the button", not empty.games_btn.isEnabled())
    dialog.close()
    empty.close()
    app.processEvents()


def test_editor_search_autoselect() -> None:
    print("\n-- settings editor search --")
    from PyQt6.QtWidgets import QApplication

    from finet.ui import games as games_mod
    from finet.ui.games import FavoriteGamesEditor

    app = QApplication.instance() or QApplication([])
    shown: list[str] = []
    saved = games_mod.QMessageBox

    class _Box:
        @staticmethod
        def information(_parent, _title, text):
            shown.append(str(text))

    games_mod.QMessageBox = _Box
    try:
        editor = FavoriteGamesEditor([])
        editor.search.setText("deltarune")
        app.processEvents()
        current = editor.catalog.currentItem()
        check(
            "typing selects the first matching title",
            current is not None and current.text() == "Deltarune",
            current.text() if current is not None else "None",
        )
        editor._add_from_catalog()
        check(
            "Add takes the searched title without a manual click",
            [g["name"] for g in editor.games()] == ["Deltarune"],
            str(editor.games()),
        )
        check("no error dialog appears for a visible match", shown == [], str(shown))

        editor.search.setText("zzzzzzz")
        app.processEvents()
        editor._add_from_catalog()
        check("Add on an empty result still explains itself", shown != [], str(shown))
        editor.close()
    finally:
        games_mod.QMessageBox = saved
    app.processEvents()


def main() -> int:
    test_catalog()
    test_validation()
    test_account_persistence()
    test_themes()
    test_profile_card_panel()
    test_editor_search_autoselect()

    print()
    failed = [label for label, passed in checks if not passed]
    for label in failed:
        print(f"FAILED: {label}")
    print(f"{sum(1 for _l, p in checks if p)}/{len(checks)} checks passed")
    print("RESULT:", "PASS" if not failed else "FAIL")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
