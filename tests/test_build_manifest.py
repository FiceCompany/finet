"""Check the Windows application manifest and the release signing gates.

The manifest controls how Windows hosts the window (DPI, UAC, long paths); it
cannot suppress SmartScreen.  These checks keep the manifest valid and make
sure the build scripts keep the actual trust steps — Authenticode and Apple
notarization — in front of the release.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
MANIFEST = ROOT / "packaging" / "windows" / "FiNet.manifest"
EMBED = ROOT / "tools" / "embed_windows_manifest.py"
BUILD_WSS = ROOT / "build_wss.bat"
BUILD_BAT = ROOT / "build.bat"
BUILD_UNIX = ROOT / "build_unix.sh"
SIGNING = ROOT / "SIGNING.md"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find(root: ET.Element, name: str) -> list[ET.Element]:
    return [node for node in root.iter() if _local(node.tag) == name]


def main() -> int:
    failures: list[str] = []

    def expect(label: str, ok: bool, detail: object = "") -> None:
        print(f"  [{'ok' if ok else 'FAIL'}] {label}" + (f"  ({detail})" if detail and not ok else ""))
        if not ok:
            failures.append(label)

    print("-- Windows application manifest --")
    expect("manifest file exists", MANIFEST.is_file(), MANIFEST)
    if not MANIFEST.is_file():
        print("PROBE FAILED: manifest missing")
        return 1

    data = MANIFEST.read_bytes()
    root = ET.fromstring(data)
    expect("root is <assembly>", _local(root.tag) == "assembly")
    expect("manifestVersion is 1.0", root.get("manifestVersion") == "1.0")

    identities = _find(root, "assemblyIdentity")
    expect("assembly identity exists", bool(identities))
    if identities:
        expect(
            "identity names the product",
            identities[0].get("name") == "FiceCompany.FiNet",
            identities[0].get("name"),
        )
        expect(
            "identity has the release version",
            identities[0].get("version") == "1.4.0.0",
            identities[0].get("version"),
        )

    levels = _find(root, "requestedExecutionLevel")
    expect("requestedExecutionLevel exists", bool(levels))
    if levels:
        expect("runs asInvoker, not elevated", levels[0].get("level") == "asInvoker", levels[0].get("level"))
        expect("uiAccess is off", levels[0].get("uiAccess") == "false", levels[0].get("uiAccess"))

    supported = {node.get("Id", "").lower() for node in _find(root, "supportedOS")}
    expect("declares Windows 10/11 support", "{8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a}" in supported)
    expect("declares at least five Windows versions", len(supported) >= 5, len(supported))

    dpi = _find(root, "dpiAwareness")
    expect("dpiAwareness exists", bool(dpi))
    if dpi:
        expect(
            "Per-Monitor V2 is first",
            (dpi[0].text or "").strip().startswith("PerMonitorV2"),
            dpi[0].text,
        )
    dpi_legacy = _find(root, "dpiAware")
    expect("legacy dpiAware fallback is true/pm", bool(dpi_legacy) and (dpi_legacy[0].text or "").strip() == "true/pm")

    long_paths = _find(root, "longPathAware")
    expect("longPathAware is true", bool(long_paths) and (long_paths[0].text or "").strip() == "true")

    common_controls = [
        node
        for node in _find(root, "assemblyIdentity")
        if node.get("name") == "Microsoft.Windows.Common-Controls"
    ]
    expect("Common Controls v6 dependency is declared", bool(common_controls))

    print("-- build integration --")
    wss = BUILD_WSS.read_text(encoding="utf-8", errors="replace")
    bat = BUILD_BAT.read_text(encoding="utf-8", errors="replace")
    unix = BUILD_UNIX.read_text(encoding="utf-8", errors="replace")
    signing = SIGNING.read_text(encoding="utf-8", errors="replace")

    expect("WSS build embeds the manifest", "tools\\embed_windows_manifest.py" in wss and "packaging\\windows\\FiNet.manifest" in wss)
    expect("regular Windows build embeds the manifest", "tools\\embed_windows_manifest.py" in bat and "packaging\\windows\\FiNet.manifest" in bat)
    expect(
        "manifest is embedded before Authenticode signs the exe",
        wss.index("tools\\embed_windows_manifest.py") < wss.index("sign /fd SHA256 /f", wss.index("-- Authenticode signing")),
    )
    expect("WSS build can require a trusted signature", "FINET_REQUIRE_SIGNING" in wss)
    expect("unsigned Windows build refuses the strict flag", "FINET_REQUIRE_SIGNING" in bat)
    expect("macOS build can require a trusted signature", "FINET_REQUIRE_SIGNING" in unix)
    expect("macOS build runs the Gatekeeper assessment", "spctl --assess --type execute" in unix)
    expect(
        "Gatekeeper assessment follows notarization stapling",
        unix.index("xcrun stapler staple") < unix.index("spctl --assess --type execute"),
    )
    expect(
        "documentation explains the manifest does not silence SmartScreen",
        "манифест" in signing.casefold() and "smartscreen" in signing.casefold(),
    )

    print("-- manifest embedding round-trip --")
    if sys.platform != "win32":
        print("  [skip] PE resources are Windows-only")
    elif not EMBED.is_file():
        expect("embedding tool exists", False, EMBED)
    else:
        with tempfile.TemporaryDirectory(prefix="finet-manifest-") as temp:
            copy = Path(temp) / "FiNet-under-test.exe"
            shutil.copy2(sys.executable, copy)
            result = subprocess.run(
                [sys.executable, str(EMBED), str(copy), str(MANIFEST)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=60,
            )
            expect("embedding succeeds", result.returncode == 0, result.stderr.strip())
            check = subprocess.run(
                [sys.executable, str(EMBED), "--check", str(copy), str(MANIFEST)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=60,
            )
            expect("embedded manifest is readable back", check.returncode == 0, check.stderr.strip())

    if failures:
        print(f"PROBE FAILED: {', '.join(failures)}")
        return 1
    print("PROBE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
