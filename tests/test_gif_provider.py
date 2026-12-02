"""GIF catalogue selection

Pure logic only — no network.  Verifies the provider chain, the search-box
branding, and the keyless fallback behave after the pivot to Giphy.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.services import gif_service as svc  # noqa: E402


def check(cond: bool, msg: str) -> None:
    print(("PASS" if cond else "FAIL"), "-", msg)
    if not cond:
        check.failed += 1


check.failed = 0


def _reset_env() -> dict:
    saved = {}
    for var in ("FINET_GIPHY_KEY", "FINET_KLIPY_KEY", "FINET_GIF_PROVIDER"):
        saved[var] = os.environ.pop(var, None)
    return saved


def _restore_env(saved: dict) -> None:
    for var, val in saved.items():
        if val is None:
            os.environ.pop(var, None)
        else:
            os.environ[var] = val


def _clear_keys() -> dict:
    saved = dict(svc._RUNTIME_KEYS)
    svc._RUNTIME_KEYS.clear()
    return saved


def _restore_keys(saved: dict) -> None:
    svc._RUNTIME_KEYS.clear()
    svc._RUNTIME_KEYS.update(saved)


def test_keyless_default() -> None:
    env = _reset_env()
    keys = _clear_keys()
    try:
        check(svc._KEYED_PREFERENCE[0] == "giphy",
              "Giphy is the first keyed provider in the preference order")
        check(svc.configured_keyed_provider() == "",
              "no keyed provider is configured by default")
        check(svc.active_provider() == "commons",
              "the active provider falls back to the keyless archive")
        check(svc.provider_chain() == ["commons", "openverse"],
              "the keyless chain is commons + openverse when no key is set")
        # Keyless -> the picker may use its own localised placeholder.
        check(svc.search_placeholder("Поиск гифок…") == "Поиск гифок…",
              "keyless search keeps the generic placeholder")
    finally:
        _restore_keys(keys)
        _restore_env(env)


def test_giphy_key() -> None:
    env = _reset_env()
    keys = _clear_keys()
    try:
        svc.set_api_key("giphy", "demo-giphy-key")
        check(svc.configured_keyed_provider() == "giphy",
              "a Giphy key makes Giphy the configured keyed provider")
        check(svc.active_provider() == "giphy",
              "Giphy becomes the active provider once keyed")
        check(svc.provider_chain() == ["giphy"],
              "a keyed provider replaces the keyless chain outright")
        check(svc.search_placeholder("x") == "Search GIPHY",
              "the search box is branded 'Search GIPHY' (Giphy's requirement)")
    finally:
        _restore_keys(keys)
        _restore_env(env)


def test_klipy_key_brand() -> None:
    env = _reset_env()
    keys = _clear_keys()
    try:
        svc.set_api_key("klipy", "demo-klipy-key")
        check(svc.configured_keyed_provider() == "klipy",
              "a KLIPY key is still honoured as a keyed provider")
        check(svc.search_placeholder("x") == "Search KLIPY",
              "the search box is branded 'Search KLIPY' (KLIPY's requirement)")
    finally:
        _restore_keys(keys)
        _restore_env(env)


def test_unlabelled_key_maps_to_legacy_provider() -> None:
    """A key with no recorded provider belongs to KLIPY, not Giphy.

    Regression: defaulting the field to Giphy handed every pre-existing KLIPY
    key to Giphy, which rejects it — and because the chosen keyed provider is
    strict, the keyless fallback was suppressed and the picker showed nothing.
    """
    env = _reset_env()
    keys = _clear_keys()
    try:
        class _Acct:
            gif_api_key = "user-pasted-key"
            gif_provider = ""  # never chosen: pre-selector account
            nid = "NID1"

        svc.apply_account_key(_Acct())
        check(svc.configured_keyed_provider() == "klipy",
              "an unlabelled key is attributed to KLIPY (its historical owner)")
        check(svc.active_provider() == "klipy",
              "an unlabelled key does not silently become Giphy")

        # An *explicit* choice is still honoured, and is what makes it strict.
        class _Chosen:
            gif_api_key = "user-pasted-key"
            gif_provider = "giphy"
            nid = "NID1"

        svc.apply_account_key(_Chosen())
        check(svc.configured_keyed_provider() == "giphy",
              "an explicit Giphy choice is honoured")
        check(svc.active_provider() == "giphy", "an explicit choice wins")
    finally:
        _restore_keys(keys)
        _restore_env(env)


def test_rejected_key_falls_back_to_keyless() -> None:
    """A refused key costs the meme library, not every GIF in the app."""
    env = _reset_env()
    keys = _clear_keys()
    try:
        svc.set_api_key("giphy", "bad-key")
        svc.set_preferred_provider("giphy")
        check(svc.active_provider() == "giphy", "the keyed catalogue is selected")

        calls = []

        def _boom(query, limit, page, **kw):
            calls.append("giphy")
            raise svc.GifAuthError("key refused")

        def _ok(query, limit, page, **kw):
            calls.append("commons")
            return [svc.GifResult(id="c:1", title="t", url="u", preview="p",
                                  width=1, height=1, license="cc0", source="s")]

        real = dict(svc._PROVIDERS)
        svc._PROVIDERS["giphy"] = (_boom, "GIPHY_API_KEY")
        svc._PROVIDERS["commons"] = (_ok, "")
        try:
            service = svc.GifService()
            results = service.search("cats", limit=4)
            check(results and results[0].id == "c:1",
                  "a rejected key degrades to the keyless catalogue")
            check(calls == ["giphy", "commons"], f"the fallback ran once ({calls})")
        finally:
            svc._PROVIDERS.clear()
            svc._PROVIDERS.update(real)
    finally:
        _restore_keys(keys)
        _restore_env(env)


def test_picker_path_survives_a_rejected_key() -> None:
    """The *picker* path must degrade too, not just ``search``.

    The picker calls ``discover()``, which walks ``provider_chain()`` itself and
    has its own error handling.  A refused key must not leave the grid empty —
    and the fallback only happens to work because ``_candidates`` delegates to
    ``search()``, which is exactly the kind of coupling that silently breaks, so
    the user-facing entry point is tested directly.
    """
    env = _reset_env()
    keys = _clear_keys()
    try:
        svc.set_api_key("giphy", "bad-key")
        svc.set_preferred_provider("giphy")

        def _refuse(query, limit, page, **kw):
            raise svc.GifAuthError("The GIF service rejected the API key")

        def _commons(query, limit, page, **kw):
            return [
                svc.GifResult(id=f"c:{i}", title=f"t{i}", url=f"https://c/{i}.gif",
                              preview=f"https://c/{i}.png", width=10, height=10,
                              license="cc0", source="commons", filesize=1024)
                for i in range(3)
            ]

        real = dict(svc._PROVIDERS)
        svc._PROVIDERS["giphy"] = (_refuse, "GIPHY_API_KEY")
        svc._PROVIDERS["commons"] = (_commons, "")
        try:
            service = svc.GifService()
            results = service.discover("cats", want=3)
            check(bool(results), f"the picker still gets GIFs ({len(results)})")
            check(all(r.license == "cc0" for r in results),
                  "they come from the keyless catalogue")
            check("key" in service.last_warning.lower(),
                  f"the refusal is reported to the user ({service.last_warning!r})")
        finally:
            svc._PROVIDERS.clear()
            svc._PROVIDERS.update(real)
    finally:
        _restore_keys(keys)
        _restore_env(env)


def test_provider_choice_survives_a_restart() -> None:
    """The chosen provider must round-trip through the encrypted account file.

    A field that is added to the dataclass but never actually persists is
    invisible until the next launch, when the choice silently reverts — the same
    shape as the bug that made every pre-existing KLIPY key get sent to Giphy.
    """
    print("\n-- GIF provider: persistence --")
    import tempfile
    from pathlib import Path

    import finet.core.account as acc_mod

    original_users = acc_mod.USERS_DIR
    try:
        acc_mod.USERS_DIR = Path(tempfile.mkdtemp())
        # The real registration flow: it derives the password hash and saves,
        # which is what ``login_account`` verifies against on the way back.
        account = acc_mod.register_account("rt", "pw", "#ffffff", "Verdana", "Verdana")
        path = acc_mod.account_path("rt")
        check(account.gif_provider == "", "a new account has not chosen a provider")
        acc_mod.save_account(account, "pw")
        check(acc_mod.login_account(path, "pw").gif_provider == "",
              "an unchosen provider stays unchosen across a restart")

        acc_mod.update_mutable_profile(account, "pw", gif_provider="klipy", gif_api_key="K1")
        reloaded = acc_mod.login_account(path, "pw")
        check(reloaded.gif_provider == "klipy", f"the choice persists ({reloaded.gif_provider})")
        check(reloaded.gif_api_key == "K1", "the key persists alongside it")

        acc_mod.update_mutable_profile(reloaded, "pw", gif_provider="giphy")
        check(acc_mod.login_account(path, "pw").gif_provider == "giphy",
              "a later switch also persists")
    finally:
        acc_mod.USERS_DIR = original_users


def test_favourite_keeps_its_bytes() -> None:
    """A starred GIF is downloaded once and kept, so it outlives the catalogue.

    Catalogues are not archives: the GIF someone starred today is routinely
    gone next month, and a favourite that no longer loads is worse than none.
    """
    print("\n-- GIF favourites: kept bytes --")
    import tempfile
    import time
    from pathlib import Path

    env = _reset_env()
    keys = _clear_keys()
    tmp = Path(tempfile.mkdtemp())
    blob = b"GIF89a" + b"\x00" * 32
    try:
        service = svc.GifService(favorites_path=tmp / "fav.json", cache_dir=tmp / "cache")
        result = svc.GifResult(id="kl:keepme", title="Keep", url="https://x/keep.gif",
                               preview="https://x/keep.png", width=10, height=10,
                               license="klipy", source="klipy")

        calls: list = []
        real_download = svc.GifService.download
        svc.GifService.download = lambda self, url, max_bytes=0: (calls.append(url), blob)[1]
        try:
            check(service.toggle("me", result) is True, "starring reports it as a favourite")
            deadline = time.time() + 5.0
            while time.time() < deadline and service.cached_file("kl:keepme") is None:
                time.sleep(0.02)
            path = service.cached_file("kl:keepme")
            check(calls == ["https://x/keep.gif"], f"the bytes were fetched once ({calls})")
            check(path is not None and path.read_bytes() == blob,
                  f"the bytes are kept on disk ({path})")
        finally:
            svc.GifService.download = real_download

        # A fresh service (a restart) still finds them, and serves them offline.
        reopened = svc.GifService(favorites_path=tmp / "fav.json", cache_dir=tmp / "cache")
        favourites = reopened.favorites("me")
        check(len(favourites) == 1, f"the favourite survives a restart ({len(favourites)})")
        check(bool(favourites and favourites[0].local_path),
              "it remembers where its bytes are")
        check(reopened.cached_file("kl:keepme") is not None,
              "cached_file resolves after a restart")

        # Unstarring drops it from the list.
        check(reopened.toggle("me", result) is False, "unstarring works")
        check(reopened.favorites("me") == [], "it is gone from the list")
    finally:
        _restore_keys(keys)
        _restore_env(env)


def test_provider_choice_switch() -> None:
    """The user's provider choice decides which catalogue answers.

    Switching to Klipy must move the key and drop Giphy's, and vice versa —
    a stale key on the other provider would otherwise keep answering after the
    user switched, which reads as "the setting does nothing".
    """
    env = _reset_env()
    keys = _clear_keys()
    try:
        class _Acct:
            def __init__(self, provider, key):
                self.gif_provider = provider
                self.gif_api_key = key
                self.nid = "NID1"

        svc.apply_account_key(_Acct("klipy", "klipy-key-1"))
        check(svc.configured_keyed_provider() == "klipy",
              "choosing Klipy makes Klipy the keyed catalogue")
        check(svc.active_provider() == "klipy", "Klipy becomes the active provider")
        check(svc.search_placeholder("x") == "Search KLIPY",
              "the search box is branded 'Search KLIPY' after switching")

        # Switch back to Giphy with a Giphy key.
        svc.apply_account_key(_Acct("giphy", "giphy-key-1"))
        check(svc.configured_keyed_provider() == "giphy",
              "switching to Giphy makes Giphy the keyed catalogue")
        check(svc.search_placeholder("x") == "Search GIPHY",
              "the search box is branded 'Search GIPHY' again")
        check(svc._RUNTIME_KEYS.get("klipy", "") == "",
              "the Klipy key is dropped on switch (no stale catalogue answers)")

        # An unknown provider name must not break the mapping.
        svc.apply_account_key(_Acct("nonsense", "giphy-key-1"))
        check(svc.configured_keyed_provider() == "giphy",
              "an unknown provider falls back to the recommended one")
    finally:
        _restore_keys(keys)
        _restore_env(env)


def test_giphy_parse() -> None:
    """A Giphy-shaped response must become well-formed GifResults (no network).

    The sandbox cannot reach api.giphy.com, so we feed the real parser a
    representative Giphy payload through ``_get_json`` and assert the fields
    come out as the rest of the app expects: giphy source, original-URL kept,
    small preview used for the grid, broken entries skipped.
    """
    env = _reset_env()
    keys = _clear_keys()
    saved_get = svc._get_json
    try:
        svc.set_api_key("giphy", "demo-giphy-key")

        def fake_get(url, timeout=None):
            assert "api.giphy.com" in url, url
            return {
                "data": [
                    {
                        "id": "abc123",
                        "title": "excited cat",
                        "url": "https://giphy.com/gifs/abc123",
                        "user": {"display_name": "CatLovers"},
                        "images": {
                            "original": {
                                "url": "https://media.giphy.com/media/abc123/giphy.gif",
                                "width": "480", "height": "270", "size": "1234567",
                            },
                            "fixed_height_small": {"url": "https://media.giphy.com/media/abc123/100.gif"},
                        },
                    },
                    {
                        "id": "def456",
                        "title": "",
                        "url": "https://giphy.com/gifs/def456",
                        "images": {
                            "original": {
                                "url": "https://media.giphy.com/media/def456/giphy.gif",
                                "width": "300", "height": "200", "size": "500000",
                            },
                        },
                    },
                    # No original URL -> must be dropped, never yield a blank tile.
                    {"id": "noimg", "title": "broken", "images": {}},
                ],
            }

        svc._get_json = fake_get
        results = svc.GifService().search("excited", limit=24, page=1)
        check(len(results) == 2, f"two valid GIFs parsed, broken entry skipped (got {len(results)})")
        first = results[0]
        check(first.license == "giphy", "the licence is tagged giphy")
        check(first.id == "gp:abc123", f"the id is namespaced (got {first.id})")
        check(first.url == "https://media.giphy.com/media/abc123/giphy.gif", "the original URL is kept")
        check("100.gif" in first.preview, "the grid uses the small preview, not the original")
        check(first.width == 480 and first.height == 270, "dimensions are parsed to ints")
        check(first.creator == "CatLovers", "the creator is read from user.display_name")
        check(results[1].title == "GIF", "a missing title falls back to 'GIF'")
    finally:
        svc._get_json = saved_get
        _restore_keys(keys)
        _restore_env(env)


def main() -> int:
    test_keyless_default()
    test_giphy_key()
    test_klipy_key_brand()
    test_unlabelled_key_maps_to_legacy_provider()
    test_rejected_key_falls_back_to_keyless()
    test_picker_path_survives_a_rejected_key()
    test_provider_choice_survives_a_restart()
    test_favourite_keeps_its_bytes()
    test_provider_choice_switch()
    test_giphy_parse()
    print(f"\nGIF provider checks complete: "
          f"{'ALL PASS' if check.failed == 0 else str(check.failed) + ' FAILED'}")
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
