#!/usr/bin/env python3
"""Fi.Net entry point."""
from __future__ import annotations

import sys
import os
import importlib.util
import subprocess
from pathlib import Path


def _is_frozen() -> bool:
    """True when running from a packaged executable (Nuitka or PyInstaller)."""
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


# Directory holding the executable, or the project root when running from
# source.  ``__file__`` is unusable in a packaged build (it points into the
# temporary extraction directory), so it is only consulted unfrozen.
if _is_frozen():
    ROOT = Path(sys.executable).resolve().parent
else:
    ROOT = Path(__file__).resolve().parent
    os.chdir(ROOT)

SRC = ROOT / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

#: Fully isolated clients for side-by-side use.  Each profile has its own
#: accounts, database, downloads and instance marker, so several Fi.Net
#: windows can run on one machine and talk to each other like separate
#: computers.  A second plain launch is moved here automatically; it is never
#: refused.
PROFILES_DIR = ROOT / "profiles"
_PROFILE_FLAGS = ("--profile", "-p")


def _profile_name(raw: str) -> str:
    """A folder-safe profile name, or ``""`` when nothing usable is left."""
    name = "".join(ch for ch in str(raw) if ch.isalnum() or ch in ("-", "_"))
    return name[:32]


def _writable_dir(path: Path) -> bool:
    """Whether ``path`` can hold state, creating it when necessary."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".write-test-{os.getpid()}"
        probe.write_text("", encoding="ascii")
        probe.unlink()
        return True
    except OSError:
        return False


def _per_user_data_root() -> Path:
    """The per-user folder ``finet.core.config`` falls back to."""
    appdata = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
    if appdata:
        return Path(appdata) / "Fi.Net"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Fi.Net"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".local" / "share"
    return base / "finet"


def _default_data_root() -> Path:
    """Where the first, unflagged window stores accounts and the marker.

    This mirrors :func:`finet.core.config._data_root` without importing it:
    importing the module here would freeze ``DATA_ROOT`` before a profile had a
    chance to set ``FINET_DATA_DIR``.  A portable build keeps data next to the
    executable; an installation in a read-only folder uses the per-user folder,
    which is also where the first window's instance marker lives.
    """
    if not _is_frozen():
        return ROOT
    if _writable_dir(ROOT):
        return ROOT
    return _per_user_data_root()


#: Resolved lazily: a portable build keeps profiles next to the executable,
#: while an installation in a read-only folder falls back to the per-user data
#: folder so a second window still gets an isolated profile.
_PROFILE_BASE: Path | None = None


def _profiles_base() -> Path:
    """The writable folder that holds the ``profiles`` directories."""
    global _PROFILE_BASE
    if _PROFILE_BASE is not None:
        return _PROFILE_BASE
    candidates = [PROFILES_DIR, _per_user_data_root() / "profiles"]
    for candidate in candidates:
        if _writable_dir(candidate):
            _PROFILE_BASE = candidate
            return candidate
    _PROFILE_BASE = candidates[0]
    return _PROFILE_BASE


def _profile_root(name: str) -> Path:
    return _profiles_base() / name


def _take_profile_arg(argv: list[str]) -> tuple[str, bool]:
    """Consume ``--profile NAME`` / ``--profile=NAME`` / ``-p NAME``.

    Returns ``(value, present)`` and removes the tokens from ``argv`` so
    ``QApplication`` never sees them.
    """
    for index, arg in enumerate(list(argv)):
        if arg in _PROFILE_FLAGS:
            if index + 1 < len(argv):
                value = argv[index + 1]
                del argv[index:index + 2]
                return value, True
            del argv[index]
            return "", True
        if arg.startswith("--profile="):
            del argv[index]
            return arg.split("=", 1)[1], True
    return "", False


def _profile_is_busy(root: Path) -> bool:
    """Whether another Fi.Net process currently owns the data folder."""
    try:
        from finet.core.instance_lock import BUSY, acquire

        # QLockFile cannot create its file in a folder that does not exist yet,
        # and that failure used to look like "busy" -- which made every fresh
        # ``profiles/devN`` unusable and defeated the automatic second client.
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        lock, status = acquire(root)
        if lock is not None:
            lock.unlock()
        return status == BUSY
    except Exception:
        return False


def _pick_test_profile(is_busy=None) -> tuple[str, Path] | None:
    """The first unused ``profiles/devN``, or ``None`` when all are taken."""
    probe = _profile_is_busy if is_busy is None else is_busy
    for index in range(2, 20):
        name = f"dev{index}"
        root = _profile_root(name)
        if not probe(root):
            return name, root
    return None


def _apply_profile(argv: list[str] | None = None) -> None:
    """Point this process at its own data folder before ``finet`` is imported.

    ``FINET_DATA_DIR`` is read once, when ``finet.core.config`` is first
    imported, so choosing a folder has to happen here.  A second launch with
    no arguments gets the next free ``profiles/devN``: the windows then share
    no accounts, tables or downloads, and LAN discovery sees them as separate
    machines.  Multiple instances are always allowed; isolation only keeps
    them from writing over each other's data.
    """
    args = sys.argv if argv is None else argv
    explicit, present = _take_profile_arg(args)
    if present:
        name = _profile_name(explicit)
        if not name:
            print(
                "Profile name is missing or invalid (use --profile NAME).",
                file=sys.stderr,
            )
            raise SystemExit(2)
    else:
        name = _profile_name(os.environ.get("FINET_PROFILE", ""))
        present = bool(name)

    if present:
        root = _profile_root(name)
        os.environ["FINET_DATA_DIR"] = str(root)
        print(f"[info] Fi.Net profile {name!r}: {root}")
        return

    # Explicit folders and test runs choose their own root.  Packaged builds
    # take the same automatic second-profile path as a source checkout, so
    # double-clicking Fi.Net again opens another window instead of refusing.
    if (
        os.environ.get("FINET_DATA_DIR", "").strip()
        or os.environ.get("FINET_NO_INSTANCE_LOCK", "").strip()
        or os.environ.get("FINET_SMOKE", "").strip() not in ("", "0")
    ):
        return
    if not _profile_is_busy(_default_data_root()):
        return

    picked = _pick_test_profile()
    if picked is None:
        print(
            "[warn] every test profile is running; starting without isolation",
            file=sys.stderr,
        )
        return
    name, root = picked
    os.environ["FINET_DATA_DIR"] = str(root)
    print(
        f"[info] The default profile is already running; this window is a "
        f"separate client {name!r} in {root}"
    )


def _ensure_voice_stack() -> None:
    """Install the declared voice extra before importing the Qt application.

    This runs in the launcher, never in the UI/event loop.  It is skipped when
    the stack is already present.  Failure to download an optional component
    must not prevent the ordinary messenger from starting.
    """
    # A packaged build ships every dependency inside the distribution.  Running
    # pip there would re-launch the executable as ``FiNet.exe -m pip install``
    # and recurse forever, so the self-install path is source-checkout only.
    if _is_frozen():
        return
    required = {"aiortc", "av", "sounddevice", "webrtcvad"}
    missing = sorted(name for name in required if importlib.util.find_spec(name) is None)
    if not missing:
        return
    print("Installing required voice components:", ", ".join(missing))
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", ".[voice]"],
            cwd=str(ROOT), check=True, timeout=600,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        print(
            "Voice components could not be installed automatically; "
            "continuing without unavailable voice features. "
            "To repair them later run: python -m pip install .[voice]",
            file=sys.stderr,
        )

def _smoke_check() -> int:
    """Self-test used by the packaging pipeline (``FINET_SMOKE=1``).

    Verifies the things most likely to be missing from a frozen build: bundled
    resources, writable folders, the Qt platform plugin and the voice stack.
    Prints one line per check and returns a process exit code.
    """
    from finet.core import config as cfg

    failures: list[str] = []

    def report(name: str, ok: bool, detail: str = "") -> None:
        print(f"[{'ok' if ok else 'FAIL'}] {name}{f' :: {detail}' if detail else ''}")
        if not ok:
            failures.append(name)

    report("frozen", cfg._is_frozen(), str(cfg.DATA_ROOT))
    if not cfg._is_frozen():
        # A source-mode smoke run is a valid way to exercise the checks below;
        # only the packaging pipeline expects the frozen mode.
        failures.remove("frozen")
        print("[info] source-mode run (not packaged)")
    cfg.ensure_runtime_dirs()
    report("data root writable", cfg._is_writable(cfg.DATA_ROOT), str(cfg.DATA_ROOT))
    report("icon present", (cfg.ICONS_DIR / "logo-icon.ico").is_file())
    report("sounds seeded", any(cfg.SOUNDS_DIR.glob("*.wav")), str(cfg.SOUNDS_DIR))
    report("banwords seeded", any(cfg.BANWORDS_DIR.glob("*.txt")), str(cfg.BANWORDS_DIR))
    report("users dir", cfg.USERS_DIR.is_dir(), str(cfg.USERS_DIR))
    report("downloads dir", cfg.DOWNLOADS_DIR.is_dir(), str(cfg.DOWNLOADS_DIR))

    # Qt's QLibraryInfo calls CFBundleCopyBundleURL(CFBundleGetMainBundle()).
    # CoreFoundation returns NULL when argv[0] is not an absolute path, and Qt
    # then crashes inside CoreFoundation instead of raising a Python error.
    # Fail cleanly here so the packaging log names the real problem.
    if sys.platform == "darwin" and cfg._is_frozen():
        try:
            import ctypes
            import ctypes.util

            cf = ctypes.CDLL(
                ctypes.util.find_library("CoreFoundation")
                or "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
            )
            cf.CFBundleGetMainBundle.restype = ctypes.c_void_p
            if cf.CFBundleGetMainBundle():
                print("[ok] main bundle")
            else:
                print("[FAIL] main bundle :: CFBundleGetMainBundle returned NULL")
                print(
                    "[hint] launch the executable by its absolute path inside FiNet.app",
                    file=sys.stderr,
                )
                return 1
        except Exception as exc:
            # The check is diagnostic only; never fail the build over ctypes.
            print(f"[info] main bundle check skipped :: {type(exc).__name__}: {exc}")

    for module in (
        "PyQt6.QtWidgets",
        "PyQt6.QtMultimedia",
        # ``QVideoWidget`` lives in a separate Qt module; the packaged build
        # only keeps it if build.bat passes --include-module for it.
        "PyQt6.QtMultimediaWidgets",
        "aiortc",
        "av",
        "sounddevice",
        # SoundCard needs its CFFI header files shipped in the dist; importing
        # it is the only way to prove they arrived.
        "soundcard",
        "webrtcvad",
        "numpy",
        "cryptography",
        # The camera demo needs OpenCV; a build without its pyd/dll must fail here.
        "cv2",
    ):
        try:
            __import__(module)
            report(f"import {module}", True)
        except Exception as exc:
            report(f"import {module}", False, f"{type(exc).__name__}: {exc}")

    try:
        from PyQt6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        report("QApplication", app is not None)
    except Exception as exc:
        report("QApplication", False, f"{type(exc).__name__}: {exc}")
        app = None

    # ``FinetNode`` runs inside a ``QThread`` subclass and talks to the UI
    # through ``pyqtSignal``.  Nuitka's PyQt6 plugin warns that Qt threading is
    # not fully supported, so this is the single most important thing to verify
    # in a packaged build: a silent failure here means the whole network layer
    # never starts.
    if app is not None:
        try:
            from PyQt6.QtCore import QThread, QTimer, pyqtSignal

            class _ThreadProbe(QThread):
                finished_probe = pyqtSignal(str)

                def run(self) -> None:  # noqa: D102
                    self.finished_probe.emit("hello")

            probe = _ThreadProbe()
            received: list[str] = []
            probe.finished_probe.connect(lambda payload: (received.append(payload), app.quit()))
            probe.start()
            QTimer.singleShot(8000, app.quit)
            app.exec()
            probe.wait(2000)
            report("QThread + cross-thread signal", received == ["hello"], str(received))
        except Exception as exc:
            report("QThread + cross-thread signal", False, f"{type(exc).__name__}: {exc}")

    try:
        from finet.app import main as _app_main  # noqa: F401

        report("finet.app import", True)
    except Exception as exc:
        report("finet.app import", False, f"{type(exc).__name__}: {exc}")

    # PortAudio must be loadable, otherwise there is no microphone at all.
    try:
        import sounddevice as sd

        devices = sd.query_devices()
        report("PortAudio loads", isinstance(devices, object), f"{len(devices)} devices")
    except Exception as exc:
        report("PortAudio loads", False, f"{type(exc).__name__}: {exc}")

    # --- 1.2 features -----------------------------------------------------
    # Video posters, the inline animated-GIF text object and the GIF client are
    # all new in 1.2 and each pulls in a different native dependency (PyAV, the
    # Qt multimedia plugin, Qt Network).  Import them explicitly so a packaged
    # build fails loudly here instead of at the first click in the chat.
    for module in (
        "finet.network.webrtc.voicefx",
        "finet.ui.media",
        "finet.ui.animated",
        "finet.services.gif_service",
    ):
        try:
            __import__(module)
            report(f"import {module}", True)
        except Exception as exc:
            report(f"import {module}", False, f"{type(exc).__name__}: {exc}")

    # The relay layer decides at runtime whether this node carries other
    # people's traffic, so a missing module here would silently leave every
    # hard-NAT user unable to reach anyone.
    try:
        from finet.network.relay import MAX_RELAY_HOPS, classify_role, relay_candidates

        role = classify_role(nat_state="mapped")
        report(
            "relay layer",
            role == "direct" and MAX_RELAY_HOPS >= 1 and callable(relay_candidates),
            f"role={role} hops={MAX_RELAY_HOPS}",
        )
    except Exception as exc:
        report("relay layer", False, f"{type(exc).__name__}: {exc}")

    try:
        from finet.ui.media import MULTIMEDIA_AVAILABLE

        report("Qt video backend", bool(MULTIMEDIA_AVAILABLE))
    except Exception as exc:
        report("Qt video backend", False, f"{type(exc).__name__}: {exc}")

    # The voice modifier runs on every 20 ms microphone frame, so a crash or a
    # shape change there would break voice chat outright.  Feed it one frame of
    # silence and require an identical-length, finite result.
    try:
        import numpy as np

        from finet.network.webrtc.voicefx import DEFAULT_PITCH, VoiceModifier

        frame = np.zeros(960, dtype=np.int16)
        fx = VoiceModifier(sample_rate=48000, pitch=DEFAULT_PITCH)
        out = fx.process(frame)
        ok = (
            getattr(out, "shape", None) == frame.shape
            and out.dtype == np.int16
            and bool(np.isfinite(out).all())
        )
        report("voice modifier", ok, f"{frame.shape} -> {getattr(out, 'shape', None)}")
    except Exception as exc:
        report("voice modifier", False, f"{type(exc).__name__}: {exc}")

    # --- packaging protection ---------------------------------------------
    try:
        from finet.core.integrity import verify_release

        if cfg._is_frozen():
            problems = verify_release()
            report("release integrity", not problems, "; ".join(problems[:3]))
        else:
            print("[info] release integrity skipped in source mode")
    except Exception as exc:
        report("release integrity", False, f"{type(exc).__name__}: {exc}")

    try:
        import tempfile

        from finet.core.instance_lock import acquire as acquire_instance_lock

        with tempfile.TemporaryDirectory() as lock_dir:
            lock, lock_status = acquire_instance_lock(Path(lock_dir))
            lock_ok = lock_status == "ok" and lock is not None
            if lock is not None:
                lock.unlock()
            report("instance marker", lock_ok, lock_status)
    except Exception as exc:
        report("instance marker", False, f"{type(exc).__name__}: {exc}")

    if failures:
        print("SMOKE FAILED: " + ", ".join(failures))
        return 1
    print("SMOKE OK")
    return 0


def _write_fallback_log(filename: str, content: str, *, append: bool = False) -> None:
    """Write a startup/integrity log to ROOT, falling back to per-user data dir."""
    for base in (ROOT, _per_user_data_root()):
        try:
            base.mkdir(parents=True, exist_ok=True)
            target = base / filename
            if append:
                with target.open("a", encoding="utf-8") as fh:
                    fh.write(content)
            else:
                target.write_text(content, encoding="utf-8")
            return
        except OSError:
            continue


def _report_integrity_failure(problems: list[str]) -> None:
    """Refuse to start, with a log and a native dialog before Qt is imported."""
    text = chr(10).join(f"- {item}" for item in problems[:20])
    _write_fallback_log(
        "finet-integrity.log",
        "Fi.Net integrity check failed" + chr(10) + text + chr(10),
    )
    print("INTEGRITY CHECK FAILED:" + chr(10) + text, file=sys.stderr)
    if os.environ.get("FINET_INTEGRITY_SILENT", "").strip():
        return
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                None,
                "Файлы Fi.Net были изменены. Запуск остановлен." + chr(10)
                + "The Fi.Net files were modified. Startup refused." + chr(10) + chr(10)
                + text,
                "Fi.Net - integrity check failed",
                0x10,
            )
        except Exception:
            pass


_INTEGRITY_VERIFIED = False


def _check_frozen_integrity() -> bool:
    """Verify frozen payload before importing Qt or native extensions."""
    global _INTEGRITY_VERIFIED
    if _INTEGRITY_VERIFIED or not _is_frozen():
        return True
    from finet.core.integrity import verify_release

    problems = verify_release()
    if problems:
        _report_integrity_failure(problems)
        return False
    _INTEGRITY_VERIFIED = True
    return True


def run() -> int:
    if os.environ.get("FINET_SMOKE", "").strip() not in ("", "0"):
        return _smoke_check()
    if not _check_frozen_integrity():
        return 2
    _ensure_voice_stack()
    from finet.app import main as app_main

    return app_main()


def _write_crash_log(exc: BaseException) -> None:
    """Persist a startup traceback next to the executable.

    A packaged GUI build has no console, so an early failure would otherwise be
    invisible to the user.
    """
    try:
        import datetime
        import io
        import traceback

        buf = io.StringIO()
        buf.write(f"\n=== {datetime.datetime.now().isoformat()} ===\n")
        buf.write(f"{type(exc).__name__}: {exc}\n")
        traceback.print_exception(type(exc), exc, exc.__traceback__, file=buf)
        _write_fallback_log("finet-crash.log", buf.getvalue(), append=True)
    except Exception:
        pass


if __name__ == "__main__":
    if os.environ.get("FINET_SMOKE", "").strip() in ("", "0"):
        if not _check_frozen_integrity():
            sys.exit(2)
    _apply_profile()
    try:
        sys.exit(run())
    except Exception as e:
        import traceback

        print(f"ERROR: {e}", file=sys.stderr)
        traceback.print_exc()
        if _is_frozen():
            _write_crash_log(e)
        sys.exit(1)
