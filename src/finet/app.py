"""Fi.Net application bootstrap."""
from __future__ import annotations

import faulthandler
import logging
import os
import sys
import threading
import time
import traceback
import wave
from pathlib import Path

from PyQt6.QtWidgets import QApplication, QMessageBox
from PyQt6.QtGui import QIcon

from finet.core.config import DATA_ROOT, DATA_ROOT_IS_FALLBACK, ICONS_DIR, SOUNDS_DIR, ensure_runtime_dirs
from finet.ui.auth import AuthUI
from finet.ui.hub import MainHub
from finet.ui.themes import apply_interface_font, apply_theme

#: Where unhandled errors and native crash dumps are written.
CRASH_LOG = DATA_ROOT / "finet-crash.log"
#: Keeps the faulthandler's file open for the life of the process.
_FAULT_FILE: list = []


def _install_crash_guards() -> None:
    """Keep one failing slot from taking the whole client down.

    PyQt6 aborts the process on an exception raised inside a slot unless
    ``sys.excepthook`` has been replaced — so with the default hook any single
    bug (a bad packet, a vanished file, a driver error) closed the program with
    nothing to show for it.  The hook logs the traceback and the event loop
    carries on.  ``faulthandler`` covers what Python cannot catch: a native
    crash inside Qt, FFmpeg or a driver leaves its stack in the same log.
    """

    def write(text: str) -> None:
        try:
            CRASH_LOG.parent.mkdir(parents=True, exist_ok=True)
            with open(CRASH_LOG, "a", encoding="utf-8") as fh:
                fh.write(text)
        except OSError:
            pass

    def hook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        logging.error("Unhandled exception (Fi.Net keeps running):\n%s", text)
        write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n{text}")

    sys.excepthook = hook
    threading.excepthook = lambda args: hook(args.exc_type, args.exc_value, args.exc_traceback)
    try:
        CRASH_LOG.parent.mkdir(parents=True, exist_ok=True)
        handle = open(CRASH_LOG, "a", encoding="utf-8")
        faulthandler.enable(file=handle, all_threads=True)
        _FAULT_FILE.append(handle)
    except OSError:
        faulthandler.enable()


def _remove_placeholder_sounds() -> None:
    """Delete the legacy generated beep files that nothing ever played.

    Fi.Net used to synthesise three placeholder WAV beeps at startup
    (default_sound.wav, calling_c-sound.wav, message_sound.wav).  No code ever
    played them — the real tones are reg-notif-sound.ogg, reg-call-sound.ogg
    and ringback.wav — while the sound picker listed the beeps as choices.
    Only the exact synthesised files are removed; anything else with those
    names is a user's own file and stays untouched.
    """
    for name in ("default_sound.wav", "calling_c-sound.wav", "message_sound.wav"):
        path = SOUNDS_DIR / name
        try:
            if not path.is_file() or path.stat().st_size != 8044:
                continue
            with wave.open(str(path), "rb") as handle:
                params = (
                    handle.getnchannels(),
                    handle.getsampwidth(),
                    handle.getframerate(),
                    handle.getnframes(),
                )
            if params == (1, 2, 16000, 4000):
                path.unlink()
        except Exception:
            logging.debug("Could not remove legacy placeholder sound %s", path, exc_info=True)


def _log_handlers() -> list[logging.Handler]:
    """Console plus, in a packaged build, a log file next to the executable.

    A frozen GUI build has no console attached, so without a file the only
    diagnostic available would be a silently missing window.
    """
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        try:
            log_path = DATA_ROOT / "finet.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
        except OSError:
            pass
    return handlers


def main() -> int:
    try:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(name)s %(levelname)s %(message)s",
            handlers=_log_handlers(),
        )
        logging.info("Starting Fi.Net application...")
        _install_crash_guards()

        if DATA_ROOT_IS_FALLBACK:
            logging.warning(
                "The program folder is not writable; accounts and downloads "
                "are stored in %s instead.", DATA_ROOT,
            )

        logging.info("Ensuring runtime directories...")
        ensure_runtime_dirs()
        
        logging.info("Removing legacy placeholder sounds...")
        _remove_placeholder_sounds()

        logging.info("Creating QApplication...")
        app = QApplication(sys.argv)
        app.setApplicationName("Fi.Net")

        # The lock is only an occupancy marker for the launcher, which uses it
        # to give a second window its own profile folder.  It is deliberately
        # not a refusal: two Fi.Net windows may run at once.  A busy folder
        # here means the launch explicitly reused another window's profile (or
        # two launches raced); the window still starts, and the existing
        # profile picker is what keeps the ordinary case isolated.
        instance_lock = None
        if not os.environ.get("FINET_SMOKE", "").strip() and not os.environ.get(
            "FINET_NO_INSTANCE_LOCK", ""
        ).strip():
            from finet.core.instance_lock import acquire as acquire_instance_lock

            instance_lock, lock_status = acquire_instance_lock(DATA_ROOT)
            if lock_status == "busy":
                logging.info(
                    "Another Fi.Net instance already uses %s; starting anyway",
                    DATA_ROOT,
                )
            if lock_status == "permission":
                logging.warning(
                    "Instance marker is not writable in %s; continuing without it",
                    DATA_ROOT,
                )

        # Set application icon for all windows and taskbar
        icon_path = ICONS_DIR / "logo-icon.ico"
        if icon_path.exists():
            app.setWindowIcon(QIcon(str(icon_path)))
            logging.info(f"Application icon set: {icon_path}")
        else:
            logging.warning(f"Icon file not found: {icon_path}")
        
        logging.info("Applying theme...")
        apply_theme(app, "Dark")

        state = {"hub": None}

        logging.info("Creating AuthUI...")
        auth = AuthUI()

        def on_auth(account, password: str) -> None:
            try:
                logging.info("Authentication successful, creating MainHub...")
                # Hand the GIF catalogue the account's key before any picker can
                # be opened: the key decides which provider answers, and the
                # search box's placeholder depends on that choice.
                try:
                    from finet.services.gif_service import apply_account_key

                    apply_account_key(account)
                except Exception as exc:  # noqa: BLE001 - never block sign-in
                    logging.info("GIF provider key not applied: %s", exc)
                # The account's chosen interface font has to be in place before
                # the hub is built, otherwise already-created widgets keep the
                # old family until the next restart.
                try:
                    apply_interface_font(app, getattr(account, "interface_font", ""))
                    apply_theme(
                        app,
                        account.theme,
                        getattr(account, "interface_font", ""),
                        custom_theme=getattr(account, "custom_theme", None),
                    )
                    from finet.ui.app_icon import apply_app_icon

                    apply_app_icon(app, account)
                except Exception as exc:  # noqa: BLE001 - never block sign-in
                    logging.info("Interface font not applied: %s", exc)
                hub = MainHub(account, password)
                state["hub"] = hub
                app.setQuitOnLastWindowClosed(False)
                try:
                    hub.show()
                    auth.close()
                finally:
                    app.setQuitOnLastWindowClosed(True)
                logging.info("MainHub shown successfully")
            except Exception as e:
                logging.error("Failed to create MainHub: %s", e)
                traceback.print_exc()
                from PyQt6.QtWidgets import QMessageBox
                QMessageBox.critical(None, "Error", f"Failed to initialize main window: {e}")
                app.quit()

        auth.authenticated.connect(on_auth)
        logging.info("Showing AuthUI...")
        auth.show()
        auth.raise_()  # Bring to front
        
        logging.info("Starting event loop...")
        result = app.exec()
        if instance_lock is not None:
            instance_lock.unlock()
        logging.info("Event loop ended with result: %d", result)
        return result
    except Exception as e:
        logging.critical("Fatal error in main(): %s", e)
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        logging.critical("Unhandled exception: %s", e)
        traceback.print_exc()
        sys.exit(1)
