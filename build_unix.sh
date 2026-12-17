#!/usr/bin/env bash
# Fi.Net 1.4.0 - native Nuitka build for Linux and macOS.
#
#   ./build_unix.sh             Linux: dist-linux/FiNet.dist
#                               macOS: dist-macos/FiNet.dist
#   ./build_unix.sh --app       macOS: dist-macos-app/FiNet.app
#
# Nuitka does not cross-compile: run this on the target OS and architecture.
set -euo pipefail
cd "$(dirname "$0")"

OS="$(uname -s)"
case "$OS" in
  Linux|Darwin) ;;
  *) echo "This script supports Linux and macOS only." >&2; exit 1 ;;
esac

# Gatekeeper only accepts a Developer ID signature plus a notarization ticket.
# Pass the identity and one set of notary credentials to get a quiet first
# launch; without them the build still succeeds but macOS warns.
MACOS_IDENTITY="${FINET_MACOS_IDENTITY:-}"
NOTARY_PROFILE="${FINET_NOTARY_PROFILE:-}"
NOTARY_APPLE_ID="${FINET_NOTARY_APPLE_ID:-}"
NOTARY_TEAM_ID="${FINET_NOTARY_TEAM_ID:-}"
NOTARY_PASSWORD="${FINET_NOTARY_PASSWORD:-}"
REQUIRE_SIGNING="${FINET_REQUIRE_SIGNING:-0}"
if [ "$OS" = "Darwin" ] && [ "$REQUIRE_SIGNING" = "1" ]; then
  if [ -z "$MACOS_IDENTITY" ]; then
    echo "ERROR: FINET_REQUIRE_SIGNING=1 but FINET_MACOS_IDENTITY is not set." >&2
    echo "       Gatekeeper only accepts a Developer ID signature plus notarization." >&2
    exit 1
  fi
  if [ -z "$NOTARY_PROFILE" ] && ! { [ -n "$NOTARY_APPLE_ID" ] && [ -n "$NOTARY_TEAM_ID" ] && [ -n "$NOTARY_PASSWORD" ]; }; then
    echo "ERROR: FINET_REQUIRE_SIGNING=1 but notarization credentials are not set." >&2
    echo "       Set FINET_NOTARY_PROFILE or FINET_NOTARY_APPLE_ID/TEAM_ID/PASSWORD." >&2
    exit 1
  fi
elif [ "$OS" = "Darwin" ] && [ -z "$MACOS_IDENTITY" ]; then
  echo "WARNING: FINET_MACOS_IDENTITY is not set; the app will be ad-hoc signed and Gatekeeper will warn." >&2
  echo "         Set it to a 'Developer ID Application: ...' identity and provide notary credentials." >&2
fi

MODE="standalone"
if [ "${1:-}" = "--app" ]; then
  if [ "$OS" != "Darwin" ]; then
    echo "--app is macOS-only." >&2
    exit 1
  fi
  MODE="app"
elif [ "${1:-}" != "" ]; then
  echo "Unknown argument: $1" >&2
  exit 1
fi

PYTHON="${PYTHON:-python3}"
if ! "$PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "Python 3.11+ is required (found: $("$PYTHON" -V 2>&1))." >&2
  exit 1
fi
export PYTHONPATH="$PWD/src"

if [ "$OS" = "Linux" ] && ! command -v patchelf >/dev/null 2>&1; then
  echo "patchelf is required on Linux:" >&2
  echo "  Fedora: sudo dnf install patchelf" >&2
  echo "  Ubuntu: sudo apt install patchelf" >&2
  exit 1
fi

# --- release signing ---------------------------------------------------------
# The frozen build refuses to start unless FiNet.manifest is signed with the
# key whose public half is embedded in src/finet/core/integrity.py.
KEY="${FINET_MANIFEST_KEY:-$HOME/.finet/manifest_signing.key}"
if [ ! -f "$KEY" ]; then
  echo "Signing key not found: $KEY" >&2
  echo "Copy manifest_signing.key from the Windows machine, or create a new one:" >&2
  echo "  $PYTHON tools/sign_release.py --generate-key \"$KEY\"" >&2
  echo "A new key also requires updating PUBLIC_KEY_HEX in src/finet/core/integrity.py BEFORE the build." >&2
  exit 1
fi

"$PYTHON" - "$KEY" <<'PY'
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, "src")
from finet.core.integrity import PUBLIC_KEY_HEX

key = serialization.load_pem_private_key(Path(sys.argv[1]).read_bytes(), password=None)
if not isinstance(key, Ed25519PrivateKey):
    raise SystemExit("not an Ed25519 private key: " + sys.argv[1])
raw = key.public_key().public_bytes(
    serialization.Encoding.Raw, serialization.PublicFormat.Raw
)
if raw.hex() != PUBLIC_KEY_HEX:
    raise SystemExit(
        "signing key does not match PUBLIC_KEY_HEX in src/finet/core/integrity.py"
    )
print("signing key matches the compiled-in public key")
PY

# --- tests -------------------------------------------------------------------
if [ "${FINET_SKIP_TESTS:-0}" != "1" ]; then
  echo "Running the test suite (set FINET_SKIP_TESTS=1 to skip)..."
  "$PYTHON" tests/run_all.py
fi

SP="$("$PYTHON" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"

ARGS=(
  --standalone
  --remove-output
  --assume-yes-for-downloads
  --enable-plugin=pyqt6
  --include-qt-plugins=platforms,imageformats
  --no-prefer-source-code
  --include-package=finet
  --include-package=cv2
  --include-package=aiortc
  --include-package=soundcard
  --include-package=pylibsrtp
  --include-package=cffi
  --include-package=google_crc32c
  --include-package=pyee
  --include-package=aioice
  --include-module=webrtcvad
  --include-module=PyQt6.QtMultimedia
  --include-module=PyQt6.QtMultimediaWidgets
  --include-package-data=google_crc32c
  --include-package-data=av
  --include-package-data=numpy
  --include-package-data=pylibsrtp
  --include-package-data=soundcard
  --include-data-dir=resources=resources
  --python-flag=-OO
  --nofollow-import-to=tkinter
  --nofollow-import-to=matplotlib
  --nofollow-import-to=IPython
  --nofollow-import-to=pytest
  --output-folder-name=FiNet
  --output-filename=FiNet
)

# Linux wheels keep native libraries in top-level *.libs directories.
for libs in "$SP"/*.libs; do
  if [ -d "$libs" ]; then
    ARGS+=(--include-data-dir="$libs=$(basename "$libs")")
  fi
done

# macOS wheels keep them inside packages as <package>/.dylibs.
for dylibs in "$SP"/*/.dylibs; do
  if [ -d "$dylibs" ]; then
    rel="${dylibs#"$SP"/}"
    ARGS+=(--include-data-dir="$dylibs=$rel")
  fi
done

# sounddevice ships PortAudio next to the package on Windows/macOS.
if [ -d "$SP/_sounddevice_data" ]; then
  ARGS+=(--include-package=_sounddevice_data)
  if [ -d "$SP/_sounddevice_data/portaudio-binaries" ]; then
    ARGS+=(--include-data-dir="$SP/_sounddevice_data/portaudio-binaries=_sounddevice_data/portaudio-binaries")
  fi
fi

sign_macos_nested() {
  # Sign every nested framework and dylib before the manifest is written: the
  # manifest hashes those files, and re-signing them afterwards would break the
  # startup integrity check.  ``--deep`` is deliberately not used — it re-signs
  # the Qt frameworks in a way that makes PyQt6 crash on import.
  local app="$1"
  local identity="$2"
  if [ ! -d "$app/Contents/Frameworks" ]; then
    return 0
  fi
  while IFS= read -r -d '' fw; do
    codesign --force --options runtime --timestamp --sign "$identity" "$fw"
  done < <(find "$app/Contents/Frameworks" -type d -name "*.framework" -print0)
  while IFS= read -r -d '' lib; do
    codesign --force --options runtime --timestamp --sign "$identity" "$lib"
  done < <(find "$app/Contents" -type f \( -name "*.dylib" -o -name "*.so" -o -name "*.so.*" \) -print0)
  codesign --force --options runtime --timestamp --sign "$identity" "$app/Contents/MacOS/FiNet"
}

OUT="dist-linux"
if [ "$OS" = "Darwin" ]; then
  OUT="dist-macos"
  if [ "$MODE" = "app" ]; then
    OUT="dist-macos-app"
    ARGS+=(
      --macos-create-app-bundle
      --macos-app-name="Fi.Net"
      --macos-signed-app-name=com.ficecompany.finet
      --macos-app-version=1.4.0
      --macos-app-category-type=public.app-category.social-networking
      --macos-app-protected-resource="NSMicrophoneUsageDescription:Fi.Net records voice messages and calls."
      --macos-app-protected-resource="NSCameraUsageDescription:Fi.Net uses the camera for video calls."
    )
    if [ -f "build-icons/FiNet.icns" ]; then
      ARGS+=(--macos-app-icon=build-icons/FiNet.icns)
    fi
  fi
fi

"$PYTHON" -m nuitka "${ARGS[@]}" --output-dir="$OUT" main.py

if [ "$MODE" = "app" ]; then
  DIST="$OUT/FiNet.app/Contents/MacOS"
else
  DIST="$OUT/FiNet.dist"
fi

BIN="$DIST/FiNet"
if [ ! -x "$BIN" ]; then
  for candidate in "$DIST/FiNet.bin" "$DIST/main" "$DIST/main.bin"; do
    if [ -x "$candidate" ]; then
      BIN="$candidate"
      break
    fi
  done
fi
if [ ! -x "$BIN" ]; then
  echo "Built executable not found under $DIST" >&2
  exit 1
fi

# CFBundleGetMainBundle() only locates FiNet.app when argv[0] is an absolute
# path; with a relative one it returns NULL and Qt's QLibraryInfo dereferences
# it inside CoreFoundation (SIGSEGV in __CFCheckCFInfoPACSignature).
case "$BIN" in
  /*) ;;
  *) BIN="$(cd "$(dirname "$BIN")" && pwd)/$(basename "$BIN")" ;;
esac

find "$DIST" -name .DS_Store -delete 2>/dev/null || true
DOCS_DIR="$DIST"
if [ "$MODE" = "app" ]; then
  DOCS_DIR="$OUT/FiNet.app/Contents/Resources"
  mkdir -p "$DOCS_DIR"
fi
cp -f RELEASE_README.txt "$DOCS_DIR/README-RU.txt"
cp -f LICENSE.md "$DOCS_DIR/LICENSE.md"
cp -f LICENSE.en.md "$DOCS_DIR/LICENSE.en.md"
cp -f LICENSE.es.md "$DOCS_DIR/LICENSE.es.md"

if [ "$MODE" = "app" ]; then
  # The PyQt6 wheel is a framework build: QtCore's QLibraryInfo looks for
  # QtCore.framework, but Nuitka ships the framework binary as a plain dylib
  # next to the executable.  Without qt.conf Qt dereferences the resulting
  # NULL CFBundleRef and segfaults on the first Qt import.  A qt.conf in
  # Resources supplies the paths directly and avoids that lookup.
  cat > "$DOCS_DIR/qt.conf" <<'EOF'
[Paths]
Prefix = MacOS
Plugins = PyQt6/Qt6/plugins
EOF
fi

if [ "$MODE" = "app" ] && [ -n "$MACOS_IDENTITY" ]; then
  echo "Signing nested code with $MACOS_IDENTITY..."
  sign_macos_nested "$OUT/FiNet.app" "$MACOS_IDENTITY"
fi

# codesign rewrites the main executable while sealing the bundle, so a hash
# taken before signing can never match it.  Leave FiNet out of the manifest on
# macOS; the platform code signature protects that file, the manifest covers
# every other shipped binary and data file.
if [ "$MODE" = "app" ]; then
  "$PYTHON" tools/sign_release.py "$DIST" --key "$KEY" --exclude FiNet
else
  "$PYTHON" tools/sign_release.py "$DIST" --key "$KEY"
fi
"$PYTHON" tools/verify_release.py "$DIST"

if [ "$MODE" = "app" ]; then
  # Nuitka ad-hoc signs every nested binary itself.  Adding the manifest and
  # the docs breaks the outer bundle seal, so re-sign the outer bundle only:
  # ``--deep`` re-signs the Qt frameworks too and leaves them in a state where
  # loading PyQt6 segfaults (__CFCheckCFInfoPACSignature).  Verify the whole
  # tree afterwards, so a broken nested signature fails here instead of in the
  # smoke run.
  #
  # codesign treats every file in Contents/MacOS as code, and it cannot sign
  # the JSON manifest.  Move the manifest and its signature to Resources
  # first; integrity.verify_release() looks there as a fallback.
  mkdir -p "$OUT/FiNet.app/Contents/Resources"
  mv -f "$DIST/FiNet.manifest" "$DIST/FiNet.manifest.sig" "$OUT/FiNet.app/Contents/Resources/"
  if [ -n "$MACOS_IDENTITY" ]; then
    codesign --force --options runtime --timestamp --sign "$MACOS_IDENTITY" "$OUT/FiNet.app"
  else
    codesign --force --sign - "$OUT/FiNet.app"
  fi
  codesign --verify --deep --strict --verbose=2 "$OUT/FiNet.app"
  "$PYTHON" tools/verify_release.py "$DIST"
fi

# Headless machine? Prefix with: QT_QPA_PLATFORM=offscreen
smoke_status=0
PYTHONUNBUFFERED=1 FINET_SMOKE=1 "$BIN" || smoke_status=$?
if [ "$smoke_status" -ne 0 ]; then
  if [ "$OS" = "Darwin" ]; then
    echo "Smoke test exited with $smoke_status; collecting macOS diagnostics..." >&2
    reports="$HOME/Library/Logs/DiagnosticReports"
    newest="$(ls -t "$reports"/FiNet* 2>/dev/null | head -n 1 || true)"
    if [ -z "$newest" ] && [ -d "$reports" ]; then
      newest="$(ls -t "$reports"/* 2>/dev/null | head -n 1 || true)"
    fi
    if [ -n "$newest" ]; then
      echo "--- macOS crash report: $newest" >&2
      cat "$newest" >&2
    else
      echo "No crash report found in $reports" >&2
    fi
    if command -v lldb >/dev/null 2>&1; then
      echo "--- lldb backtrace" >&2
      FINET_SMOKE=1 lldb --batch \
        -o run \
        -o "thread backtrace all" \
        -o "process status" \
        -o quit \
        -- "$BIN" 2>&1 | tail -n 200 >&2 || true
    fi
  fi
  exit "$smoke_status"
fi

# Remove the per-user folders created by the smoke run before packaging.
rm -rf "$DIST"/{users,files,temp,data,sounds,banwords,icons}
rm -f "$DIST/finet.log" "$DIST/finet-crash.log" "$DIST/finet-integrity.log" "$DIST/.finet-instance.lock"

if [ "$OS" = "Darwin" ] && [ "$MODE" = "app" ] && [ -n "$MACOS_IDENTITY" ]; then
  if [ -n "$NOTARY_PROFILE" ] || { [ -n "$NOTARY_APPLE_ID" ] && [ -n "$NOTARY_TEAM_ID" ] && [ -n "$NOTARY_PASSWORD" ]; }; then
    echo "Submitting Fi.Net.app for notarization (this can take several minutes)..."
    notarize_dir="$(mktemp -d -t finet-notarize)"
    notarize_zip="$notarize_dir/Fi.Net.zip"
    ditto -c -k --sequesterRsrc --keepParent "$OUT/FiNet.app" "$notarize_zip"
    if [ -n "$NOTARY_PROFILE" ]; then
      xcrun notarytool submit "$notarize_zip" --keychain-profile "$NOTARY_PROFILE" --wait
    else
      xcrun notarytool submit "$notarize_zip" \
        --apple-id "$NOTARY_APPLE_ID" --team-id "$NOTARY_TEAM_ID" \
        --password "$NOTARY_PASSWORD" --wait
    fi
    rm -rf "$notarize_dir"
    xcrun stapler staple "$OUT/FiNet.app"
    xcrun stapler validate "$OUT/FiNet.app"
  else
    echo "WARNING: notarization credentials are not set; Gatekeeper will still warn on first launch." >&2
  fi

  echo "Checking the Gatekeeper assessment..."
  if ! spctl --assess --type execute --verbose=4 "$OUT/FiNet.app"; then
    if [ "$REQUIRE_SIGNING" = "1" ]; then
      echo "ERROR: Gatekeeper still rejects the app after signing/notarization." >&2
      exit 1
    fi
    echo "WARNING: Gatekeeper still rejects the app; check the Developer ID signature and notarization ticket." >&2
  fi
fi

if [ "$OS" = "Linux" ]; then
  tar -C "$OUT" -czf "FiNet-1.4.0-linux-$(uname -m).tar.gz" FiNet.dist
  echo "DONE: $BIN"
else
  ARCH="$(uname -m)"
  if [ "$MODE" = "app" ]; then
    ditto -c -k --sequesterRsrc --keepParent "$OUT/FiNet.app" "FiNet-1.4.0-macos-$ARCH.app.zip"
    echo "DONE: $OUT/FiNet.app"
  else
    ditto -c -k --sequesterRsrc --keepParent "$OUT/FiNet.dist" "FiNet-1.4.0-macos-$ARCH.zip"
    echo "DONE: $BIN"
  fi
fi
