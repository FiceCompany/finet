"""Import Fi.Net's WebRTC/UI modules with a non-Windows ``sys.platform``.

The 1.2.2 audit found win32-only definitions evaluated at module scope (the
GDI ``_BITMAPINFOHEADER``), which made ``finet.network.webrtc.screen`` — and
every module importing it — fail with ``NameError`` on Linux/macOS.  The
guarded definitions are evaluated at import time, so the probe has to run in a
subprocess with a spoofed platform.

Native dependencies (NumPy, OpenCV, Qt, aiortc) are imported *before* the
spoof so they see the real platform; only Fi.Net's own modules are exercised
under the fake one.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
SRC = PROJECT_ROOT / "src"


def _probe(platform: str) -> int:
    sys.path.insert(0, str(SRC))

    # Warm the native stack under the real platform first.
    import numpy  # noqa: F401
    import cv2  # noqa: F401
    import PyQt6.QtWidgets  # noqa: F401
    import aiortc  # noqa: F401
    import av  # noqa: F401
    import sounddevice  # noqa: F401

    sys.platform = platform  # type: ignore[misc]

    from finet.network.webrtc import loopback as loopback_mod
    from finet.network.webrtc import screen as screen_mod
    from finet.network.webrtc import session as session_mod
    import finet.ui.screen_share as screen_share_mod  # noqa: F401

    failures: list[str] = []

    def expect(label: str, ok: bool) -> None:
        print(f"  [{'ok' if ok else 'FAIL'}] {label}")
        if not ok:
            failures.append(label)

    expect("_BITMAPINFOHEADER is None off win32", screen_mod._BITMAPINFOHEADER is None)
    expect("AUDIO_IO_AVAILABLE exists", hasattr(session_mod, "AUDIO_IO_AVAILABLE"))
    expect("VIDEO_IO_AVAILABLE exists", hasattr(session_mod, "VIDEO_IO_AVAILABLE"))
    expect(
        "soundcard backend disabled off win32",
        loopback_mod._load_soundcard() is None,
    )
    expect(
        "screen_share imported",
        hasattr(screen_share_mod, "list_camera_indexes"),
    )

    if failures:
        print(f"PROBE FAILED: {', '.join(failures)}")
        return 1
    print("PROBE OK")
    return 0


def main() -> int:
    if len(sys.argv) > 2 and sys.argv[1] == "--probe":
        return _probe(sys.argv[2])

    print("-- platform imports --")
    env = dict(os.environ)
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    env["PYTHONIOENCODING"] = "utf-8"

    checks: list[tuple[str, bool]] = []
    for platform in ("linux", "darwin"):
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--probe", platform],
            capture_output=True,
            text=True,
            cwd=str(PROJECT_ROOT),
            env=env,
        )
        print(f"[{platform}]")
        sys.stdout.write(result.stdout)
        if result.stderr.strip():
            sys.stderr.write(result.stderr)
        checks.append((f"{platform} imports", result.returncode == 0))

    print()
    failed = [label for label, passed in checks if not passed]
    print("RESULT:", "PASS" if not failed else "FAIL")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
