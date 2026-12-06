"""Verify path resolution when running from a packaged executable.

A packaged build must place accounts, downloads and cache *next to the exe*,
while reading icons/sounds/banwords from the read-only bundle.  Getting this
wrong silently writes into the temporary extraction directory, so the paths are
asserted against a simulated distribution layout.

The frozen environment is simulated in a subprocess, because ``config``
resolves every path at import time and cannot be re-evaluated in-process.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
SRC = PROJECT_ROOT / "src"


def _probe(dist: Path) -> int:
    """Run inside the simulated frozen process and assert every path."""
    sys.path.insert(0, str(SRC))
    # Simulate Nuitka/PyInstaller: the interpreter reports an executable that
    # lives in the distribution directory, and ``__file__`` is meaningless.
    sys.frozen = True  # type: ignore[attr-defined]
    sys.executable = str(dist / "FiNet.exe")

    import finet.core.config as cfg

    failures: list[str] = []

    def expect(label: str, got: object, want: object) -> None:
        if got == want:
            print(f"  [ok] {label}")
        else:
            print(f"  [FAIL] {label}: got {got!r}, want {want!r}")
            failures.append(label)

    expect("_is_frozen()", cfg._is_frozen(), True)
    expect("BUNDLE_DIR", cfg.BUNDLE_DIR, dist)
    expect("DATA_ROOT", cfg.DATA_ROOT, dist)
    expect("PROJECT_ROOT alias", cfg.PROJECT_ROOT, dist)
    expect("RESOURCES_DIR", cfg.RESOURCES_DIR, dist / "resources")
    expect("ICONS_DIR", cfg.ICONS_DIR, dist / "resources" / "icons")
    expect("USERS_DIR", cfg.USERS_DIR, dist / "users")
    expect("DOWNLOADS_DIR", cfg.DOWNLOADS_DIR, dist / "files")
    expect("SOUNDS_DIR", cfg.SOUNDS_DIR, dist / "sounds")
    expect("BANWORDS_DIR", cfg.BANWORDS_DIR, dist / "banwords")
    expect("TEMP_DIR", cfg.TEMP_DIR, dist / "temp")
    expect("DATA_DIR", cfg.DATA_DIR, dist / "data")
    expect("icon present", (cfg.ICONS_DIR / "logo-icon.ico").is_file(), True)

    # Nuitka onefile: ``__file__`` points into the temp dir but ``containing_dir``
    # is where the bundled data files actually were extracted.
    class _FakeCompiled:
        containing_dir = str(dist)

    original = cfg._compiled_info
    cfg._compiled_info = lambda: _FakeCompiled()  # type: ignore[assignment]
    try:
        expect("onefile bundle dir", cfg._bundle_dir(), dist)
    finally:
        cfg._compiled_info = original  # type: ignore[assignment]

    # Startup must create the writable dirs and seed the user-editable ones,
    # and must never touch the read-only bundle.
    bundle_before = sorted(p.name for p in (dist / "resources").rglob("*"))
    cfg.ensure_runtime_dirs()
    for name in ("users", "files", "temp", "data", "sounds", "banwords"):
        expect(f"created {name}/", (dist / name).is_dir(), True)
    expect("sounds seeded", len(list((dist / "sounds").glob("*.wav"))) > 0, True)
    expect("banwords seeded", len(list((dist / "banwords").glob("*.txt"))) > 0, True)
    expect("bundle untouched", sorted(p.name for p in (dist / "resources").rglob("*")), bundle_before)
    expect("no stray resources copy", (dist / "resources" / "icons").is_dir(), True)

    # A read-only install (Program Files, /opt, /Applications) must fall back
    # to the per-user folder instead of failing to save accounts.
    fallback = dist.parent / "user-data"
    original_writable = cfg._is_writable
    original_lookup = cfg._per_user_data_dir
    cfg._is_writable = lambda path: Path(path) != dist  # type: ignore[assignment]
    cfg._per_user_data_dir = lambda: fallback  # type: ignore[assignment]
    try:
        expect("fallback data root", cfg._data_root(), fallback)
        expect("fallback flag", cfg.DATA_ROOT_IS_FALLBACK, True)
    finally:
        cfg._is_writable = original_writable  # type: ignore[assignment]
        cfg._per_user_data_dir = original_lookup  # type: ignore[assignment]

    # The launcher must not try to pip-install itself when frozen.
    sys.path.insert(0, str(PROJECT_ROOT))
    import main

    calls: list = []
    main.subprocess.run = lambda *a, **k: calls.append((a, k))  # type: ignore[assignment]
    main._ensure_voice_stack()
    expect("no pip self-install when frozen", calls, [])

    if failures:
        print(f"PROBE FAILED: {', '.join(failures)}")
        return 1
    print("PROBE OK")
    return 0


def main() -> int:
    if len(sys.argv) > 2 and sys.argv[1] == "--probe":
        return _probe(Path(sys.argv[2]))

    print("-- frozen path resolution --")
    checks: list[tuple[str, bool]] = []
    with tempfile.TemporaryDirectory() as tmp:
        dist = Path(tmp) / "dist"
        dist.mkdir()
        # A real distribution ships the resources tree next to the exe.
        shutil.copytree(PROJECT_ROOT / "resources", dist / "resources")
        (dist / "FiNet.exe").write_bytes(b"stub")

        # The probe asserts that the installed layout is used; an inherited
        # FINET_DATA_DIR (the test-suite override) would silently redirect it.
        env = {k: v for k, v in os.environ.items()
               if k not in ("FINET_DATA_DIR", "FINET_LAN_UDP_PORT")}
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--probe", str(dist)],
            capture_output=True,
            text=True,
            cwd=str(PROJECT_ROOT),
            env=env,
        )
        sys.stdout.write(result.stdout)
        if result.stderr.strip():
            sys.stderr.write(result.stderr)
        checks.append(("frozen probe", result.returncode == 0))

    print()
    failed = [label for label, passed in checks if not passed]
    print("RESULT:", "PASS" if not failed else "FAIL")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
