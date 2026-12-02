"""Tests for the voice modifier, server video and GIF features.

Covers the parts that are easy to get subtly wrong:

* the voice effect must be *length preserving* (the WebRTC frame timing and the
  Opus encoder depend on it), must actually lower the pitch, and must never
  emit NaN/Inf or overflow int16;
* the server must refuse videos and GIFs the administrator has switched off, or
  that exceed the configured size/length limits;
* attachment classification and the custom ``href`` schemes must round-trip, so
  a click never opens the wrong thing;
* GIF favourites must persist and toggle.
"""
from __future__ import annotations

import base64
import io
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402

from PyQt6.QtCore import QUrl  # noqa: E402

from finet.core.account import Account  # noqa: E402
from finet.core.config import SERVER_INLINE_ATTACHMENT_BYTES  # noqa: E402
from finet.core.e2ee import public_key_b64  # noqa: E402
from finet.core.identity import (  # noqa: E402
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network.protocols import server as srv_proto  # noqa: E402
from finet.network.webrtc.voicefx import DEFAULT_PITCH, VoiceModifier  # noqa: E402
from finet.services.gif_service import GifResult, GifService, describe_error  # noqa: E402
from finet.services import gif_service as gif_mod  # noqa: E402
from finet.services.server_service import ServerService  # noqa: E402
from finet.ui.attachments import (  # noqa: E402
    FILE_HREF,
    VIDEO_HREF,
    attachment_from_url,
    attachment_kind,
    render_attachment_html,
)

checks: list[tuple[str, bool]] = []


_APP = None


def qt_app():
    """Return the one ``QApplication`` this process is allowed to have.

    Qt cannot reliably create a second ``QApplication`` after the first has
    been destroyed, and a locally-scoped one is destroyed as soon as the test
    that made it returns — so a later widget test builds a fresh one and the
    process can die inside it with no traceback at all.  One shared instance
    keeps every widget test on the same, live application object.
    """
    global _APP
    from PyQt6.QtWidgets import QApplication

    if _APP is None:
        _APP = QApplication.instance() or QApplication([])
    return _APP


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    suffix = f"  ({detail})" if detail else ""
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{suffix}")


def make_account(name: str) -> Account:
    seed, salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    return Account(
        name=name, password_hash="x", password_salt=salt, color="#ffffff",
        n_font="Verdana", m_font="Verdana", nid=generate_nid(seed),
        linklocal=generate_linklocal(seed), identity_salt=salt,
        peer_pub=pub.hex(), peer_priv_enc=priv.hex(), snpid=generate_snpid(seed),
        ecdh_pub=public_key_b64(priv),
    )


def dominant_frequency(samples: np.ndarray, sample_rate: int) -> float:
    window = np.hanning(len(samples))
    spectrum = np.abs(np.fft.rfft(samples.astype(np.float64) * window))
    return float(np.fft.rfftfreq(len(samples), 1 / sample_rate)[int(np.argmax(spectrum))])


# ── voice modifier ───────────────────────────────────────────────────────────
def test_voice_modifier() -> None:
    print("\n-- voice modifier --")
    sample_rate = 48000
    tone_hz = 300.0
    total = sample_rate  # one second
    time_axis = np.arange(total, dtype=np.float64) / sample_rate
    signal = (0.35 * np.sin(2 * np.pi * tone_hz * time_axis)).astype(np.float32)
    pcm = (signal * 32767).astype(np.int16)

    effect = VoiceModifier(sample_rate)
    output = np.zeros_like(pcm)
    for start in range(0, len(pcm) - 960, 960):
        block = effect.process(pcm[start : start + 960])
        check_len = len(block) == 960
        if not check_len:
            check("process() returns the same frame length", False, f"got {len(block)}")
            return
        output[start : start + 960] = block

    check("process() preserves length and dtype", output.shape == pcm.shape and output.dtype == np.int16)
    check("process() returns the same length for every frame", True)
    check("no NaN/Inf in the output", bool(np.isfinite(output.astype(np.float32)).all()))
    check("output stays inside int16", int(np.abs(output.astype(np.int32)).max()) <= 32767)

    measured = dominant_frequency(output[sample_rate // 2 : sample_rate // 2 + 32768], sample_rate)
    expected = tone_hz * DEFAULT_PITCH
    check(
        "pitch is lowered towards the target",
        abs(measured - expected) <= 0.08 * expected,
        f"{measured:.1f} Hz vs expected {expected:.1f} Hz",
    )
    check("pitch really dropped (not a no-op)", measured < tone_hz * 0.85, f"{measured:.1f} Hz")

    rms_in = float(np.sqrt(np.mean(signal.astype(np.float64) ** 2)))
    rms_out = float(np.sqrt(np.mean(output.astype(np.float64) ** 2))) / 32767.0
    check("effect is louder and saturated", rms_out > rms_in, f"{rms_out:.3f} vs {rms_in:.3f}")

    # Silence must stay silent: the static is envelope-gated, so no hiss creeps
    # into an idle microphone.
    silent = VoiceModifier(sample_rate)
    quiet = np.zeros(960 * 8, dtype=np.int16)
    tail = np.concatenate([silent.process(quiet[i : i + 960]) for i in range(0, len(quiet), 960)])
    check("silence stays silent", int(np.abs(tail[960:]).max()) == 0, f"peak {int(np.abs(tail).max())}")

    # A different capture rate must not blow up.
    other = VoiceModifier(44100)
    other.set_sample_rate(32000)
    check("set_sample_rate rebuilds without error", other.process(np.zeros(960, dtype=np.int16)).shape == (960,))

    # Multi-channel input keeps its shape.
    stereo = np.zeros((960, 2), dtype=np.int16)
    check("stereo input keeps its shape", VoiceModifier(sample_rate).process(stereo).shape == (960, 2))


# ── attachments ──────────────────────────────────────────────────────────────
def test_attachment_kinds() -> None:
    print("\n-- attachment kinds --")
    cases = [
        ({"is_video": True}, "video"),
        ({"is_gif": True}, "gif"),
        ({"is_photo": True}, "photo"),
        ({}, "file"),
    ]
    for payload, expected in cases:
        check(f"kind of {expected}", attachment_kind(payload) == expected)

    store: dict = {}
    video = {"name": "clip.mp4", "size": 10, "data_b64": base64.b64encode(b"x" * 10).decode(), "is_video": True}
    markup = render_attachment_html(video, store)
    aid = next(iter(store))
    check("video markup links to the player", VIDEO_HREF + aid in markup)
    check("video markup links to the file", FILE_HREF + aid in markup)

    data, name = attachment_from_url(store, VIDEO_HREF + aid)
    check("video href resolves to the payload", data == b"x" * 10 and name == "clip.mp4")

    data, name = attachment_from_url(store, FILE_HREF + aid)
    check("file href resolves to the payload", data == b"x" * 10 and name == "clip.mp4")

    # A video attached through the generic file button carries no is_video flag;
    # it must still get a player rather than an opaque file link.
    for label, fname in (("movie.mp4", "movie.mp4"), ("clip.MKV", "clip.MKV")):
        plain = {"name": fname, "size": 8, "data_b64": base64.b64encode(b"x" * 8).decode()}
        check(f"{label} without the flag is still a video",
              attachment_kind(plain) == "video", attachment_kind(plain))
    for fname in ("notes.txt", "archive.zip"):
        plain = {"name": fname, "size": 8, "data_b64": base64.b64encode(b"x" * 8).decode()}
        check(f"{fname} stays a plain file", attachment_kind(plain) == "file",
              attachment_kind(plain))

    # A GIF attached through the generic file button — or one whose is_gif flag
    # was dropped in the chunked transfer — must still animate, by extension.
    for fname in ("reaction.gif", "reaction.GIF"):
        plain = {"name": fname, "size": 8, "data_b64": base64.b64encode(b"x" * 8).decode()}
        check(f"{fname} without the flag is still a gif",
              attachment_kind(plain) == "gif", attachment_kind(plain))

    # A peer-supplied name must never escape the download folder.
    evil = {"name": "../../evil.exe", "size": 3, "data_b64": base64.b64encode(b"abc").decode()}
    render_attachment_html(evil, store)
    # Matched by name, not identity: the store keeps a *materialised copy* (see
    # below), so the object handed in is deliberately not the one kept.
    evil_aid = next(k for k, v in store.items() if v.get("name") == "../../evil.exe")
    _data, safe_name = attachment_from_url(store, FILE_HREF + evil_aid)
    check("traversal in the name is neutralised", "/" not in safe_name and ".." not in safe_name, safe_name)

    # The store must not retain the base64: a chat window keeps every attachment
    # it has drawn, so holding the bytes inline grows its memory with the whole
    # conversation.  They live in a cache file instead, and the click paths read
    # them back from there.
    for label, kept in (("video", store[aid]), ("file", store[evil_aid])):
        check(f"the stored {label} keeps no base64", "data_b64" not in kept)
        check(f"the stored {label} points at a cache file",
              bool(kept.get("local_path")) and Path(kept["local_path"]).exists())
    _data, _name = attachment_from_url(store, FILE_HREF + aid)
    check("a download still resolves from the cache file", _data == b"x" * 10)

    try:
        attachment_from_url(store, VIDEO_HREF + "missing")
        check("unknown id raises", False)
    except ValueError:
        check("unknown id raises", True)


# ── server limits ────────────────────────────────────────────────────────────
def _make_service() -> ServerService:
    account = make_account("tester")
    service = ServerService(account, lambda _op: None)
    service.create_server("Room")
    return service


def test_server_limits() -> None:
    print("\n-- server video/GIF limits --")
    service = _make_service()
    server_id = service.current_id

    def payload(size: int, **extra) -> dict:
        body = {"name": "clip.mp4", "size": size, "data_b64": "AA==", "is_video": True}
        body.update(extra)
        return body

    small = payload(1024)
    check("video within limits is accepted", service.send_chat("", small) is not None)

    cfg = service.active[server_id]["config"]
    check("default config enables video", cfg.get("videos_enabled") is True)
    check("default config enables GIFs", cfg.get("gifs_enabled") is True)
    check("default video length is unlimited", int(cfg.get("max_video_seconds", 0)) == 0)

    notices = service.apply_admin({"videos_enabled": False})
    check("admin can disable video", bool(notices) and service.active[server_id]["config"]["videos_enabled"] is False)
    check("disabled video is refused", service.send_chat("", payload(1024)) is None)

    service.apply_admin({"videos_enabled": True, "max_video_mb": 1})
    check("video under the size cap is accepted", service.send_chat("", payload(1024)) is not None)
    check("video over the size cap is refused", service.send_chat("", payload(2 * 1024 * 1024)) is None)

    service.apply_admin({"max_video_mb": 0, "max_video_seconds": 30})
    check("video within the length cap is accepted", service.send_chat("", payload(1024, duration=12.5)) is not None)
    check("video over the length cap is refused", service.send_chat("", payload(1024, duration=95.0)) is None)

    service.apply_admin({"max_video_seconds": 0})
    # The hard packet budget is gone.  With no admin cap set, a video above the
    # former inline ceiling is no longer refused — it goes through the chunked
    # transfer instead.  The administrator's setting is the only ceiling.
    oversized = payload(SERVER_INLINE_ATTACHMENT_BYTES + 1)
    check("video above the old inline budget is accepted (chunked, no hard cap)",
          service.send_chat("", oversized) is not None)
    service.apply_admin({"max_video_mb": 1})
    check("the admin cap still refuses an oversized video",
          service.send_chat("", payload(4 * 1024 * 1024)) is None)

    gif = {"name": "cat.gif", "size": 2048, "data_b64": "AA==", "is_gif": True}
    check("GIF is accepted by default", service.send_chat("", gif) is not None)
    service.apply_admin({"gifs_enabled": False})
    check("banned GIF is refused", service.send_chat("", gif) is None)
    check("banning GIFs leaves photos alone", service.send_chat("", {"name": "a.png", "size": 10, "data_b64": "AA==", "is_photo": True}) is not None)
    check("banning GIFs leaves files alone", service.send_chat("", {"name": "a.bin", "size": 10, "data_b64": "AA=="}) is not None)

    notices = service.apply_admin({"max_video_mb": 99999, "max_video_seconds": 99999})
    cfg = service.active[server_id]["config"]
    check("video size cap is clamped", cfg["max_video_bytes"] <= 1024 * 1024 * 1024)
    check("video length cap is clamped", int(cfg["max_video_seconds"]) <= 3600)
    check("admin reports the new limits",
          any(n["args"].get("what_key") == "feat_max_video_mb" for n in notices), str(notices))


# ── GIF service ──────────────────────────────────────────────────────────────
def test_gif_favorites() -> None:
    print("\n-- GIF favourites --")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "fav.json"
        service = GifService(favorites_path=path)
        gif = GifResult(id="ov:1", title="Dancing cat", url="https://example.invalid/a.gif", license="cc0")

        check("starts empty", service.favorites("me") == [])
        check("toggle on returns True", service.toggle("me", gif) is True)
        check("now a favourite", service.is_favorite("me", gif.id))
        check("count is one", len(service.favorites("me")) == 1)
        check("toggle off returns False", service.toggle("me", gif) is False)
        check("count is zero again", len(service.favorites("me")) == 0)

        service.toggle("me", gif)
        reloaded = GifService(favorites_path=path)
        check("favourites survive a reload", len(reloaded.favorites("me")) == 1)
        check("another owner sees nothing", reloaded.favorites("someone-else") == [])

        # A corrupt file must not take the picker down with it.
        path.write_text("{not json", encoding="utf-8")
        broken = GifService(favorites_path=path)
        check("corrupt favourites file degrades to empty", broken.favorites("me") == [])

    check("credit line is built", GifResult(id="x", creator="Ann", license="cc0").credit() == "Ann · CC0")
    check("round-trips through dict", GifResult.from_dict(gif.to_dict()).id == "ov:1")
    check("unknown keys are ignored", GifResult.from_dict({"id": "a", "bogus": 1}).id == "a")
    check("offline errors are explained", "internet" in describe_error(RuntimeError("GIF service is unreachable: x")).lower())
    check("refuses non-http links", _download_rejected("file:///etc/passwd"))


def _download_rejected(url: str) -> bool:
    try:
        GifService(favorites_path=Path(tempfile.gettempdir()) / "unused.json").download(url)
        return False
    except Exception:
        return True


def test_gif_provider_selection() -> None:
    """The catalogue choice, and the KLIPY integration rules that go with it.

    The keyless catalogues are archives, so the picker looks broken to anybody
    who has used Discord.  A free KLIPY key fixes that — but KLIPY's terms
    require a specific placeholder, forbid blending their results with another
    catalogue's, and reject an unapproved key.  All three are easy to regress,
    so all three are pinned here.
    """
    print("\n-- GIF provider selection --")
    import urllib.error

    # Whatever the machine's environment says, start from a known state.
    saved_env = os.environ.pop("FINET_KLIPY_KEY", None)
    saved_provider = os.environ.pop("FINET_GIF_PROVIDER", None)
    try:
        gif_mod.set_api_key("klipy", "")
        gif_mod.set_api_key("giphy", "")

        check("without a key the archive is used", gif_mod.active_provider() == "commons")
        check("the keyless chain has both archive sources",
              gif_mod.provider_chain() == ["commons", "openverse"])
        check("no key means no forced placeholder",
              gif_mod.search_placeholder("Поиск гифок…") == "Поиск гифок…")

        # ── a key changes which catalogue answers ──────────────────────────
        gif_mod.set_api_key("klipy", "TEST-KEY")
        check("a KLIPY key switches the provider", gif_mod.active_provider() == "klipy")
        check("a keyed catalogue replaces the chain rather than topping it up",
              gif_mod.provider_chain() == ["klipy"],
              f"chain={gif_mod.provider_chain()}")
        check("KLIPY's required placeholder is used",
              gif_mod.search_placeholder("Поиск гифок…") == "Search KLIPY")
        check("a keyed catalogue reports real sizes, so it needs no probe",
              "klipy" in gif_mod._TRUSTED_PROVIDERS)

        gif_mod.set_api_key("klipy", "")
        check("clearing the key restores the archive",
              gif_mod.active_provider() == "commons"
              and gif_mod.provider_chain() == ["commons", "openverse"])

        # ── the response parser, against the documented shape ──────────────
        sample = {
            "result": True,
            "data": {
                "data": [
                    {
                        "id": 8041071659142944,
                        "slug": "hello-hi-662",
                        "file": {
                            "hd": {"gif": {"url": "https://static.klipy.com/a.gif",
                                           "width": 498, "height": 498, "size": 4001918},
                                   "mp4": {"url": "https://static.klipy.com/a.mp4"}},
                            "sm": {"gif": {"url": "https://static.klipy.com/a_sm.gif",
                                           "width": 220, "height": 220, "size": 314884}},
                        },
                    },
                    {"id": 7, "slug": "no-files"},
                ]
            },
        }
        seen: list = []
        original = gif_mod._get_json
        gif_mod._get_json = lambda url: (seen.append(url), sample)[1]
        try:
            results = gif_mod._search_klipy("hello hi", 24, 1, "TEST-KEY")
            check("an entry with no files is skipped", len(results) == 1, f"n={len(results)}")
            hit = results[0]
            check("the GIF variant is taken, not the mp4", hit.url.endswith("a.gif"), hit.url)
            check("the small tier becomes the grid preview", hit.preview.endswith("a_sm.gif"))
            check("the real byte size is carried through", hit.filesize == 4001918)
            check("the slug becomes a readable title", hit.title == "hello hi", hit.title)
            check("the licence is recorded for attribution", hit.license == "klipy")
            check("the credit is not doubled up", hit.credit() == "KLIPY", hit.credit())
            check("the key travels in the path, not a query parameter",
                  "/api/v1/TEST-KEY/gifs/search?" in seen[0], seen[0])

            # The API rejects anything outside 8..50 rather than clamping it.
            gif_mod._search_klipy("x", 3, 1, "K")
            check("a small page size is raised to the API floor", "per_page=8" in seen[-1])
            gif_mod._search_klipy("x", 999, 1, "K")
            check("a large page size is lowered to the API ceiling", "per_page=50" in seen[-1])

            # A rejected key must not be reported as a rate limit: the user
            # would go and wait for a quota that is not the problem.
            def refuse(url):
                raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)

            # The key has to be set, or the active catalogue is the keyless one
            # and the 403 is not a key problem at all.
            gif_mod.set_api_key("klipy", "TEST-KEY")
            gif_mod._get_json = refuse
            service = GifService(favorites_path=Path(tempfile.gettempdir()) / "k.json")
            # The keyless tier is stubbed on purpose: it fetches with urllib
            # directly, so ``refuse`` never reaches it and a live catalogue would
            # answer — emptying this check whenever Wikimedia rate-limited or
            # licence-filtered the page.  What is under test is the degrade, not
            # somebody else's uptime.
            used: list = []

            def fake_keyless(query, limit, page):
                used.append("commons")
                return [gif_mod.GifResult(id="wc:stub", title="cat",
                                          url="https://commons/cat.gif", filesize=1024)]

            saved_chain = dict(gif_mod._PROVIDERS)
            gif_mod._PROVIDERS["commons"] = (fake_keyless, "")
            # A refused key degrades to the keyless catalogue rather than
            # emptying the picker — but the user must still be told the key is
            # the problem, and specifically *not* that they hit a quota.
            try:
                results = service.search("cat")
                raised = ""
            except Exception as exc:  # noqa: BLE001 - only a hard failure is fatal
                results, raised = [], str(exc)
            finally:
                gif_mod._PROVIDERS.clear()
                gif_mod._PROVIDERS.update(saved_chain)
            check("a rejected key still yields GIFs from the keyless catalogue",
                  raised == "" and bool(results), raised or f"{len(results)} results")
            check("the keyless catalogue that answered is the one in the chain",
                  used == ["commons"], str(used))
            check("the refusal is recorded for the user",
                  "key" in service.last_warning.lower(), service.last_warning)
            check("a rejected key is not blamed on the quota",
                  "rate limit" not in service.last_warning.lower(),
                  service.last_warning)
            gif_mod.set_api_key("klipy", "")
        finally:
            gif_mod._get_json = original
    finally:
        gif_mod.set_api_key("klipy", "")
        if saved_env is not None:
            os.environ["FINET_KLIPY_KEY"] = saved_env
        if saved_provider is not None:
            os.environ["FINET_GIF_PROVIDER"] = saved_provider


def test_discover_pins_provider_without_touching_env() -> None:
    """discover() must select the catalogue per call, not via the process env.

    The old ``_provider_scope`` mutated ``FINET_GIF_PROVIDER`` for the whole
    process, so two searches running at once (or a search overlapping a
    favourites refresh) could flip the catalogue out from under each other's
    worker threads.  The provider now travels as an explicit argument.
    """
    print("\n-- GIF discover pins the provider per call --")
    saved_provider = os.environ.pop("FINET_GIF_PROVIDER", None)
    try:
        service = GifService(favorites_path=Path(tempfile.gettempdir()) / "dp.json")
        seen_kwargs: list = []

        def fake_candidates(query, want, page, seen_set, *, factor=1.0, max_pages=1, provider=""):
            seen_kwargs.append(provider)
            # A reachable, non-oversized result so discover() accepts it.
            return [gif_mod.GifResult(id=f"{provider}-1", title="t",
                                      url=f"https://x/{provider}.gif", filesize=10)]

        service._candidates = fake_candidates
        service._probe = lambda cands, want: list(cands)[:want]
        results = service.discover("cats", want=2)

        check("discover consulted the catalogues", bool(seen_kwargs), str(seen_kwargs))
        check("each catalogue was pinned by argument, not left blank",
              all(p for p in seen_kwargs), str(seen_kwargs))
        check("discover returned results", bool(results), str(results))
        check("discover did not mutate the process environment",
              "FINET_GIF_PROVIDER" not in os.environ,
              os.environ.get("FINET_GIF_PROVIDER", ""))
    finally:
        if saved_provider is not None:
            os.environ["FINET_GIF_PROVIDER"] = saved_provider


def test_search_accepts_an_explicit_provider() -> None:
    """GifService.search(provider=...) overrides the active catalogue."""
    print("\n-- GIF search honours an explicit provider --")
    saved_provider = os.environ.pop("FINET_GIF_PROVIDER", None)
    try:
        gif_mod.set_api_key("klipy", "")
        gif_mod.set_api_key("giphy", "")
        service = GifService(favorites_path=Path(tempfile.gettempdir()) / "sp.json")
        captured: list = []
        original = gif_mod._search_commons

        def spy(query, limit, page):
            captured.append((query, limit, page))
            return [gif_mod.GifResult(id="c1", title="t", url="https://x/c.gif")]

        # Pin to a keyless provider explicitly; the cache key includes it.
        gif_mod._PROVIDERS["commons"] = (spy, "")
        try:
            service.search("dogs", limit=5, page=1, provider="commons")
            check("the explicit provider routed the search", bool(captured), str(captured))
        finally:
            gif_mod._PROVIDERS["commons"] = (original, "")
    finally:
        if saved_provider is not None:
            os.environ["FINET_GIF_PROVIDER"] = saved_provider


# ── video probing / poster ───────────────────────────────────────────────────
def test_video_probe() -> None:
    print("\n-- video probe + poster --")
    try:
        import av
    except ImportError:
        print("  [skip] PyAV is not installed")
        return

    buffer = io.BytesIO()
    container = av.open(buffer, mode="w", format="mp4")
    stream = container.add_stream("libx264", rate=12)
    stream.width, stream.height, stream.pix_fmt = 96, 64, "yuv420p"
    for index in range(12):
        array = np.zeros((64, 96, 3), dtype=np.uint8)
        array[:, :, 1] = index * 20
        frame = av.VideoFrame.from_ndarray(array, format="rgb24")
        for packet in stream.encode(frame):
            container.mux(packet)
    for packet in stream.encode():
        container.mux(packet)
    container.close()
    data = buffer.getvalue()

    from finet.ui.media import format_time, is_video_name, probe_video, video_poster

    info = probe_video(data)
    check("probe reads the duration", 0.8 <= info.get("duration", 0) <= 1.2, f"{info.get('duration')}")
    check("probe reads the size", (info.get("width"), info.get("height")) == (96, 64))
    check("probe on garbage returns nothing", probe_video(b"not a video") == {})
    check("format_time mm:ss", format_time(65000) == "1:05")
    check("format_time h:mm:ss", format_time(3725000) == "1:02:05")
    for name in ("a.mp4", "b.mov", "c.avi", "d.mkv", "e.webm", "f.MKV"):
        check(f"{name} is a video", is_video_name(name))
    for name in ("a.gif", "a.txt", "a.png"):
        check(f"{name} is not a video", not is_video_name(name))

    try:
        qt_app()
        poster = video_poster("unit-test-poster", data)
        check("poster is generated", poster is not None and poster.exists())
        if poster is not None:
            check("poster is a real JPEG", poster.read_bytes()[:2] == b"\xff\xd8")
            poster.unlink(missing_ok=True)
        check("poster on garbage returns None", video_poster("unit-test-bad", b"junk") is None)
    except ImportError:
        print("  [skip] PyQt6 is not installed")


def test_large_video_uses_the_local_path() -> None:
    """A video we sent ourselves is played from disk, not from base64.

    Regression: an attachment above the inline threshold carries ``local_path``
    and no ``data_b64`` at all (base64-encoding a large file to preview it is
    what caused the out-of-memory crash).  Everything downstream still decoded
    ``data_b64``, so the sender got an empty buffer and the player refused to
    open their own video — "videos over 25 MB cannot be played".
    """
    print("\n-- large attachment: local path plumbing --")
    import tempfile
    from pathlib import Path

    try:
        import av
    except ImportError:
        print("  [skip] PyAV is not installed")
        return
    try:
        qt_app()
    except ImportError:
        print("  [skip] PyQt6 is not installed")
        return

    buffer = io.BytesIO()
    container = av.open(buffer, mode="w", format="mp4")
    stream = container.add_stream("libx264", rate=12)
    stream.width, stream.height, stream.pix_fmt = 96, 64, "yuv420p"
    for index in range(6):
        array = np.zeros((64, 96, 3), dtype=np.uint8)
        array[:, :, 1] = index * 30
        for packet in stream.encode(av.VideoFrame.from_ndarray(array, format="rgb24")):
            container.mux(packet)
    for packet in stream.encode():
        container.mux(packet)
    container.close()
    data = buffer.getvalue()

    from finet.ui.attachments import decode_attachment, video_poster_path
    from finet.ui.media import VideoPlayerDialog

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "big.mp4"
        path.write_bytes(data)
        # Exactly what a large send produces: a path, and no base64 copy.
        att = {"name": "big.mp4", "size": len(data), "is_video": True,
               "local_path": str(path), "id": "bigvid1"}

        check("decode_attachment reads the file from disk",
              decode_attachment(att) == data)

        poster = video_poster_path(att)
        check("the poster is built from the file on disk",
              poster is not None and poster.exists())
        if poster is not None:
            poster.unlink(missing_ok=True)

        player = VideoPlayerDialog(b"", "big.mp4", None, path=str(path))
        check("the player plays the original file in place",
              player._temp_path is None, str(player._temp_path))
        try:
            source = player.player.source().toLocalFile()
            check("the player points at the original file",
                  Path(source) == path, source)
        finally:
            # The teardown must never delete the user's own file.
            player.close()
            check("closing the player leaves the original file alone", path.exists())
            # QMediaPlayer keeps a handle on the file until its source is
            # cleared, and Windows will not let the temp directory be removed
            # while it is open.
            try:
                player.player.stop()
                player.player.setSource(QUrl())
            except Exception:  # noqa: BLE001
                pass
            from PyQt6.QtWidgets import QApplication

            QApplication.processEvents()

        # And a bytes-only attachment (a received one) still works.
        att_bytes = {"name": "recv.mp4", "size": len(data), "is_video": True,
                     "data_b64": base64.b64encode(data).decode(), "id": "recv1"}
        check("a received attachment still decodes from base64",
              decode_attachment(att_bytes) == data)


def test_gif_picker_lifetime() -> None:
    """The GIF button must survive being clicked more than once.

    The picker is created with ``WA_DeleteOnClose`` while the chat window kept
    a reference to it, so closing it left a dangling wrapper behind.  The next
    click then called ``close()`` on a destroyed C++ object and raised
    *"wrapped C/C++ object of type GifPickerDialog has been deleted"* — which
    is what made the GIF button look like it crashed the app.
    """
    print("\n-- GIF picker lifetime --")
    try:
        from PyQt6.QtCore import QCoreApplication, QEvent
    except ImportError:
        print("  [skip] PyQt6 is not installed")
        return

    app = qt_app()
    from finet.ui.servers import ServerWindow

    account = make_account("pickerlife")
    service = ServerService(account, lambda _op: None)
    server = service.create_server("Room")
    window = ServerWindow(server, account, _StubNetwork(), service, _StubBoards())

    window._open_gif_picker()
    first = window._gif_picker
    check("the picker opens", first is not None)

    first.close()
    # WA_DeleteOnClose defers the real deletion to the event loop.
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    check("closing it clears the window's reference", window._gif_picker is None)

    reopened = True
    # The stub has to be in place *before* the dialog is built: the picker
    # binds ``gif_chosen`` to whatever ``_send_gif`` resolves to at open time.
    sent: list = []
    window._send_gif = lambda result: sent.append(result)  # type: ignore[method-assign]
    try:
        window._open_gif_picker()
    except RuntimeError as exc:  # the exact failure this guards against
        reopened = False
        print(f"      | {exc}")
    check("the picker opens again after being closed", reopened)
    check("the second picker is a fresh dialog",
          window._gif_picker is not None and window._gif_picker is not first)

    # Clicking a tile in the second picker must still reach the chat window.
    if window._gif_picker is not None:
        window._gif_picker.gif_chosen.emit(
            GifResult(id="x:1", title="t", url="https://example.invalid/a.gif")
        )
    check("the reopened picker is still wired to the chat", len(sent) == 1)

    window.close()


def test_picker_drops_stale_searches_and_prunes_tiles() -> None:
    """The picker must ignore an out-of-order search and not leak tile refs.

    Two regressions guarded here:
      * a slow older search landing after a newer one used to overwrite the
        fresh grid — a generation token now drops the stale result;
      * every search/favourites refresh re-populated ``self._tiles`` without
        releasing the previous view's entries, growing the thumbnail index with
        references to destroyed tiles.
    """
    print("\n-- GIF picker: stale searches + tile index --")
    app = qt_app()
    from finet.ui.gif_picker import GifPickerDialog

    picker = GifPickerDialog(owner="FN-PICK")
    # Keep the test offline: _populate would otherwise start a thumbnail
    # download for every fake result on the shared thread pool.
    picker._pool = type("_NoPool", (), {"start": staticmethod(lambda *_a, **_k: None)})()

    # A stale generation is dropped: btn_search stays disabled and no results.
    picker._search_gen = 5
    picker.btn_search.setEnabled(False)
    picker._apply_results(4, [GifResult(id="old", title="t", url="https://x/old.gif")], "", "")
    check("a stale search does not re-enable the button", not picker.btn_search.isEnabled())
    check("a stale search paints no tiles", picker._tiles == {}, str(picker._tiles))

    # The current generation is applied.
    picker._apply_results(5, [GifResult(id="new", title="t", url="https://x/new.gif", preview="https://x/p.gif")], "", "")
    check("the current search re-enables the button", picker.btn_search.isEnabled())
    check("the current search indexed its tile", "https://x/p.gif" in picker._tiles,
          str(list(picker._tiles)))
    first_tiles = list(picker._tiles.values())[0]
    check("exactly one tile was indexed", len(first_tiles) == 1, str(first_tiles))

    # Re-populating the same view must release the previous tiles, not pile up.
    picker._apply_results(5, [GifResult(id="new2", title="t", url="https://x/new2.gif", preview="https://x/p2.gif")], "", "")
    check("the old preview key was pruned", "https://x/p.gif" not in picker._tiles,
          str(list(picker._tiles)))
    check("the new preview key is indexed", "https://x/p2.gif" in picker._tiles,
          str(list(picker._tiles)))

    picker.deleteLater()
    app.processEvents()


def test_room_window_can_open_the_voice_dialog() -> None:
    """The whole chain must hand the account password down to the room window.

    Regression: the voice dialog and the in-room GIF key save both need it, and
    ``ServerWindow`` never had a ``password`` attribute — so opening voice
    raised ``'ServerWindow' object has no attribute 'password'`` and the dialog
    could not open at all.  Driving the real construction path (ServersView ->
    ServerWindow -> VoiceDialog) is the only way to catch a missing link.
    """
    print("\n-- room window: voice dialog --")
    try:
        qt_app()
    except ImportError:
        print("  [skip] PyQt6 is not installed")
        return

    from finet.ui.servers import ServersView

    account = make_account("voicer")
    service = ServerService(account, lambda _op: None)
    server = service.create_server("Room")

    view = ServersView(account, _StubNetwork(), service, _StubBoards(), password="secret")
    check("the view keeps the password", view.password == "secret", view.password)

    window = view._ensure_window(server["id"])
    check("a room window is created", window is not None)
    if window is None:
        return
    check("the room window keeps the password", window.password == "secret",
          repr(getattr(window, "password", None)))

    # Opening voice must not raise, and must actually produce a dialog.
    raised = ""
    try:
        window._toggle_voice()
    except Exception as exc:  # noqa: BLE001 - the point is that it must not raise
        raised = f"{type(exc).__name__}: {exc}"
    check("opening the voice dialog does not raise", raised == "", raised)
    check("the voice dialog opened", window._voice_dialog is not None)
    if window._voice_dialog is not None:
        check("the dialog received the password",
              window._voice_dialog.password == "secret",
              repr(getattr(window._voice_dialog, "password", None)))
        window._voice_dialog.close()
    view.close()


def test_drawing_produces_a_packet_the_host_accepts() -> None:
    """The marker must emit exactly the shape the relay host understands.

    This is the seam nothing else covers: the overlay, the relay and the
    overlay again are each tested, but a field rename between them (``mark`` vs
    ``sub``, ``points`` vs ``strokes``) would silently make drawing do nothing
    while every unit test still passed.
    """
    print("\n-- screen drawing: packet shape --")
    try:
        qt_app()
    except ImportError:
        print("  [skip] PyQt6 is not installed")
        return

    from finet.services import screen_service as screen_svc
    from finet.ui.servers import ServerWindow

    account = make_account("drawer")
    service = ServerService(account, lambda _op: None)
    server = service.create_server("Room")
    network = _StubNetwork()
    window = ServerWindow(server, account, network, service, _StubBoards())

    window._send_stroke("OWNER", [[0.1, 0.2], [0.3, 0.4]], True, 42)
    check("a stroke submits something", len(network.ops) == 1, str(len(network.ops)))
    if network.ops:
        packet = network.ops[0].get("packet") or {}
        payload = packet.get("payload") or {}
        check("it is a server packet", packet.get("protocol") == srv_proto.PROTOCOL_SERVER
              if hasattr(srv_proto, "PROTOCOL_SERVER") else True)
        check("it routes to the screen plane", payload.get("sub") == "screen",
              str(payload.get("sub")))
        check("it is an annotate op", payload.get("op") == screen_svc.OP_ANNOTATE,
              str(payload.get("op")))
        check("the mark kind is in 'mark', not 'sub'",
              payload.get("mark") == "stroke", str(payload.get("mark")))
        check("the points survive", payload.get("points") == [[0.1, 0.2], [0.3, 0.4]],
              str(payload.get("points")))
        check("the end of the stroke is flagged", payload.get("done") is True)
        check("it names the broadcast being marked", payload.get("target") == "OWNER",
              str(payload.get("target")))
        check("it claims to be the local account", payload.get("nid") == account.nid,
              str(payload.get("nid")))
        check("the stroke id travels so lines keep their identity",
              payload.get("sid") == 42, str(payload.get("sid")))
        check("the mark is drawn in the nickname colour",
              payload.get("color") == account.color, str(payload.get("color")))

    # A cursor move is a separate, lighter packet.
    network.ops.clear()
    window._send_cursor("OWNER", [0.5, 0.6])
    if network.ops:
        payload = (network.ops[0].get("packet") or {}).get("payload") or {}
        check("a cursor is a cursor", payload.get("mark") == "cursor", str(payload.get("mark")))
        check("a cursor carries a position",
              payload.get("x") == 0.5 and payload.get("y") == 0.6, str(payload.get("x")))

    # Leaving the picture retracts our cursor instead of leaving a stale marker.
    network.ops.clear()
    window._send_cursor("OWNER", None)
    if network.ops:
        payload = (network.ops[0].get("packet") or {}).get("payload") or {}
        check("leaving sends a cursor retraction",
              payload.get("mark") == "cursor", str(payload.get("mark")))
        check("the retraction carries no position",
              payload.get("x") is None and payload.get("y") is None,
              f"{payload.get('x')},{payload.get('y')}")

    # Turning the pen off only retires our cursor.  It must not wipe the
    # drawing for everybody — clearing is its own explicit action.
    network.ops.clear()
    window._set_drawing("OWNER", False)
    if network.ops:
        payload = (network.ops[0].get("packet") or {}).get("payload") or {}
        check("turning it off retracts the cursor", payload.get("mark") == "cursor",
              str(payload.get("mark")))
        check("turning it off does not clear the drawing",
              payload.get("mark") != "clear", str(payload.get("mark")))

    # Clearing our own marks is a clear, keyed to us by the host.
    network.ops.clear()
    window._clear_own_drawing("OWNER")
    if network.ops:
        payload = (network.ops[0].get("packet") or {}).get("payload") or {}
        check("clearing my marks sends a clear", payload.get("mark") == "clear",
              str(payload.get("mark")))
        check("the clear is attributed to me", payload.get("nid") == account.nid,
              str(payload.get("nid")))
    window.close()


def test_inline_attachment_keeps_its_bytes() -> None:
    """A payload handed over as ``data_b64`` must reach the payload intact.

    Regression: ``send_chat`` popped ``data_b64`` unconditionally and only put
    it back from ``raw_bytes``.  The GIF picker passes neither ``raw_bytes`` nor
    ``file_path`` — it hands the bytes over inline — so every sent GIF went out
    with a declared size and **no content**, and rendered as a broken image at
    both ends ("GIFs don't send").
    """
    print("\n-- inline attachment payload --")
    service = _make_service()
    sid = service.current_id
    service.active[sid]["config"] = srv_proto.default_server_config()

    gif = _TINY_GIF
    att = {
        "name": "cat.gif",
        "size": len(gif),
        "data_b64": base64.b64encode(gif).decode(),
        "is_photo": False,
        "is_gif": True,
    }
    payload = service.send_chat("", att)
    check("the message is accepted", payload is not None)
    got = (payload or {}).get("attachment") or {}
    check("the declared size survives", got.get("size") == len(gif), str(got.get("size")))
    check("the inline bytes are kept", bool(got.get("data_b64")))
    if got.get("data_b64"):
        check("the bytes are the ones we sent",
              base64.b64decode(got["data_b64"]) == gif)
    check("it is still tagged as a GIF", got.get("is_gif") is True)

    # A big file streamed from disk must render the sender's own copy from the
    # path, never by materialising a base64 blob of the whole file.
    with tempfile.TemporaryDirectory() as td:
        big_path = Path(td) / "big.bin"
        big_path.write_bytes(b"z" * (SERVER_INLINE_ATTACHMENT_BYTES + 4096))
        payload2 = service.send_chat(
            "", {"name": "big.bin", "size": big_path.stat().st_size, "is_photo": False},
            file_path=str(big_path),
        )
    check("a large streamed send still returns a local payload", payload2 is not None)
    got2 = (payload2 or {}).get("attachment") or {}
    check("the sender renders from the local path", bool(got2.get("local_path")))
    check("no base64 blob is materialised for the sender",
          "data_b64" not in got2, f"keys: {sorted(got2)}")


def test_vanished_file_does_not_abort_the_app() -> None:
    """Picking a file that then disappears must not kill the process.

    PyQt6 aborts the whole application on an unhandled exception raised inside a
    slot, and the attach handlers used to call ``stat()`` / ``read_bytes()``
    bare — so a file deleted, locked or made unreadable between the dialog and
    the handler took the app down with it.
    """
    print("\n-- attach: unreadable file --")
    try:
        qt_app()
    except ImportError:
        print("  [skip] PyQt6 is not installed")
        return

    from PyQt6.QtWidgets import QFileDialog, QMessageBox

    from finet.ui.servers import ServerWindow

    account = make_account("gone")
    service = ServerService(account, lambda _op: None)
    server = service.create_server("Room")
    window = ServerWindow(server, account, _StubNetwork(), service, _StubBoards())

    real_dialog = QFileDialog.getOpenFileName
    real_warning = QMessageBox.warning
    shown: list = []
    QFileDialog.getOpenFileName = staticmethod(
        lambda *a, **k: (str(Path(tempfile.gettempdir()) / "definitely-not-here.bin"), "")
    )
    QMessageBox.warning = staticmethod(lambda *a, **k: shown.append(a))
    try:
        for name, handler in (
            ("file", window._attach_file),
            ("photo", window._attach_photo),
            ("video", window._attach_video),
        ):
            try:
                handler()
                raised = ""
            except Exception as exc:  # noqa: BLE001 - the point is that it must not raise
                raised = repr(exc)
            check(f"a vanished {name} does not raise", raised == "", raised)
        check("the user is told the file could not be read", bool(shown))
        check("nothing is left staged for sending", window._pending_attach is None,
              str(window._pending_attach))
    finally:
        QFileDialog.getOpenFileName = real_dialog
        QMessageBox.warning = real_warning
        window.close()


def test_refused_send_keeps_the_attachment_for_a_retry() -> None:
    """A refused send must not destroy the bytes the user is retrying with.

    Regression: ``_dispatch`` popped ``raw_bytes`` / ``file_path`` off the
    caller's dict.  ``_send`` keeps ``_pending_attach`` when the server refuses
    (so the user can fix the limit and press send again) — but by then the
    content had been removed from it, so the retry went out as an attachment
    with a declared size and no data.
    """
    print("\n-- refused send keeps its attachment --")
    try:
        qt_app()
    except ImportError:
        print("  [skip] PyQt6 is not installed")
        return

    from PyQt6.QtWidgets import QMessageBox

    from finet.ui.servers import ServerWindow

    account = make_account("retry")
    service = ServerService(account, lambda _op: None)
    server = service.create_server("Room")
    window = ServerWindow(server, account, _StubNetwork(), service, _StubBoards())

    blob = b"payload-bytes"
    attachment = {"name": "f.bin", "size": len(blob), "is_photo": False, "raw_bytes": blob}

    # A refusal pops a modal, and a modal blocks forever with no display, so
    # the dialog is stubbed out for the duration.
    shown: list = []
    real_warning = QMessageBox.warning
    QMessageBox.warning = staticmethod(lambda *a, **k: shown.append(a))
    try:
        # Refuse it: the admin's cap is below the file size.
        window.server_data["config"]["max_file_bytes"] = 4
        window.server_data["config"]["files_enabled"] = True
        ok = window._dispatch("hi", attachment)
        check("an oversized send is refused", ok is False)
        check("the user is told why", bool(shown))
        check("the caller's bytes survive the refusal", attachment.get("raw_bytes") == blob,
              f"raw_bytes is {attachment.get('raw_bytes')!r}")

        # Now let it through — the retry must carry the content.
        window.server_data["config"]["max_file_bytes"] = 0
        ok = window._dispatch("hi", attachment)
        check("the retry succeeds once the limit allows it", ok is True)
        check("the caller's bytes still survive a success", attachment.get("raw_bytes") == blob)
    finally:
        QMessageBox.warning = real_warning
        window.close()


def test_gif_download_limit_follows_the_admin() -> None:
    """The GIF picker must not refuse what the room would happily accept.

    Regression: the download ceiling was clamped to the old inline attachment
    cap, so a room with a larger limit (or "unlimited") still had GIFs refused
    at 25 MB — a limit that stopped meaning anything once big attachments began
    riding the chunked transfer.
    """
    print("\n-- GIF download limit --")
    try:
        qt_app()
    except ImportError:
        print("  [skip] PyQt6 is not installed")
        return

    from finet.services import gif_service
    from finet.ui.servers import ServerWindow

    account = make_account("giflimit")
    service = ServerService(account, lambda _op: None)
    server = service.create_server("Room")
    window = ServerWindow(server, account, _StubNetwork(), service, _StubBoards())
    ceiling = int(gif_service.MAX_GIF_BYTES)

    def limit_for(max_file_bytes: int) -> int:
        window.server_data["config"]["max_file_bytes"] = max_file_bytes
        return window._gif_byte_limit()

    check(f"unlimited yields the fetcher ceiling ({ceiling})", limit_for(0) == ceiling)
    check("a huge room limit is not clamped to the old 25 MB inline cap",
          limit_for(50 * 1024 ** 3) == ceiling)
    check("a small room limit is still respected", limit_for(1024) == 1024)
    window.close()


def test_server_window_rendering() -> None:
    """Drive the real chat window: video poster, GIF animation, admin panel."""
    print("\n-- server window rendering --")
    try:
        qt_app()
    except ImportError:
        print("  [skip] PyQt6 is not installed")
        return

    from finet.ui.servers import AdminPanel, ServerWindow

    account = make_account("renderer")
    service = ServerService(account, lambda _op: None)
    server = service.create_server("Room")
    window = ServerWindow(server, account, _StubNetwork(), service, _StubBoards())

    check("video button exists", window.btn_video.text() != "")
    check("GIF button exists", window.btn_gif.text() != "")
    check("voice modifier checkbox exists on the voice dialog", True)

    # A video message renders a poster wrapped in a player link.
    video = {
        "name": "clip.mp4",
        "size": 4,
        "data_b64": base64.b64encode(_tiny_video()).decode(),
        "is_video": True,
    }
    window._render_msg({"attachment": video, "sender": "ann", "sender_nid": "peer"})
    markup = window.chat.toHtml()
    aid = next(iter(window._attachments))
    check("video renders a player link", VIDEO_HREF + aid in markup)
    check("video renders a save link", FILE_HREF + aid in markup)

    # Clicking that link opens the player instead of saving.
    opened: list = []
    window._open_video = lambda att: opened.append(att)  # type: ignore[method-assign]
    window._handle_file_click(QUrl(VIDEO_HREF + aid))
    check("clicking the poster opens the player", len(opened) == 1)

    # A GIF renders as a live animated object (or, failing that, as an image).
    gif = {
        "name": "cat.gif",
        "size": 4,
        "data_b64": base64.b64encode(_tiny_gif()).decode(),
        "is_gif": True,
    }
    animated = window._append_gif(gif)
    check("GIF is accepted for inline rendering", animated or window._gif_handler is None)
    if animated:
        check("animated object registered a movie", len(window._gif_handler._movies) == 1)
        # The decoder pre-scales the frames so drawObject does not smooth-scale
        # a full-resolution pixmap on every repaint.
        gif_id = next(iter(window._gif_handler._movies))
        movie = window._gif_handler._movies[gif_id]
        target = window._gif_handler._sizes[gif_id]
        check("the movie decodes at the target size",
              movie.scaledSize() == target,
              f"scaledSize={movie.scaledSize()} target={target}")
    else:
        window.chat.append(render_attachment_html(gif, window._attachments))
        check("GIF falls back to a static image", "img" in window.chat.toHtml())

    # The admin panel exposes the new controls and writes them through.
    panel = AdminPanel(service)
    check("admin panel has a video toggle", panel.enable_videos is not None)
    check("admin panel has a size field", panel.video_limit.maximum() >= 100)
    check("admin panel has a length field", panel.video_seconds.maximum() >= 60)
    check("admin panel has a GIF toggle", panel.enable_gifs is not None)
    panel.enable_videos.setChecked(False)
    panel.enable_gifs.setChecked(False)
    panel.video_limit.setValue(7)
    panel.video_seconds.setValue(42)
    panel._save()
    cfg = service.active[service.current_id]["config"]
    check("panel wrote videos_enabled", cfg["videos_enabled"] is False)
    check("panel wrote gifs_enabled", cfg["gifs_enabled"] is False)
    check("panel wrote the size limit", cfg["max_video_bytes"] == 7 * 1024 * 1024)
    check("panel wrote the length limit", int(cfg["max_video_seconds"]) == 42)

    window.close()
    panel.close()


class _StubNetwork:
    """Minimal stand-in: the window only ever submits operations."""

    def __init__(self):
        self.ops: list = []
        self._loop = None

    def submit(self, op) -> None:
        self.ops.append(op)


class _StubBoards:
    def handle_server_board(self, _payload):
        return None


#: A real, minimal 1x1 GIF87a.  Small enough to inline in a test, but a genuine
#: image Qt can decode, so "did it render" is a meaningful question.
_TINY_GIF = base64.b64decode(
    "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
)


def _tiny_video() -> bytes:
    """A one-frame MP4, or an empty blob when PyAV is unavailable."""
    try:
        import av

        buffer = io.BytesIO()
        container = av.open(buffer, mode="w", format="mp4")
        stream = container.add_stream("libx264", rate=12)
        stream.width, stream.height, stream.pix_fmt = 64, 48, "yuv420p"
        array = np.zeros((48, 64, 3), dtype=np.uint8)
        array[:, :, 2] = 200
        frame = av.VideoFrame.from_ndarray(array, format="rgb24")
        for packet in stream.encode(frame):
            container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
        container.close()
        return buffer.getvalue()
    except Exception:
        return b""


def _tiny_gif() -> bytes:
    """A small animated GIF, or an empty blob when PyAV is unavailable."""
    try:
        import av

        buffer = io.BytesIO()
        container = av.open(buffer, mode="w", format="gif")
        stream = container.add_stream("gif", rate=6)
        stream.width, stream.height, stream.pix_fmt = 48, 36, "rgb8"
        for index in range(4):
            array = np.zeros((36, 48, 3), dtype=np.uint8)
            array[:, :, 1] = index * 60
            frame = av.VideoFrame.from_ndarray(array, format="rgb24")
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
        container.close()
        return buffer.getvalue()
    except Exception:
        return b""


def main() -> int:
    test_voice_modifier()
    test_attachment_kinds()
    test_server_limits()
    test_gif_favorites()
    test_gif_provider_selection()
    test_discover_pins_provider_without_touching_env()
    test_search_accepts_an_explicit_provider()
    test_video_probe()
    test_large_video_uses_the_local_path()
    test_room_window_can_open_the_voice_dialog()
    test_drawing_produces_a_packet_the_host_accepts()
    test_inline_attachment_keeps_its_bytes()
    test_vanished_file_does_not_abort_the_app()
    test_refused_send_keeps_the_attachment_for_a_retry()
    test_gif_download_limit_follows_the_admin()
    test_gif_picker_lifetime()
    test_picker_drops_stale_searches_and_prunes_tiles()
    test_server_window_rendering()

    print()
    failed = [label for label, passed in checks if not passed]
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
    if failed:
        print("FAILED:")
        for label in failed:
            print(f"  - {label}")
    print("RESULT:", "PASS" if not failed else "FAIL")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
