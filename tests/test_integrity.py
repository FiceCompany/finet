"""Integrity manifest: signing, verification and every failure mode.

The real key never appears here; each run generates a throwaway Ed25519 pair.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
SRC = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC))

from finet.core.integrity import (  # noqa: E402
    MANIFEST_NAME,
    SIGNATURE_NAME,
    build_manifest,
    verify_release,
)


def _public(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )


def _prepare(root: Path, key: Ed25519PrivateKey) -> bytes:
    (root / "App.exe").write_bytes(b"exe")
    (root / "lib").mkdir()
    (root / "lib" / "thing.dll").write_bytes(b"dll")
    (root / "resources").mkdir()
    (root / "resources" / "icon.ico").write_bytes(b"ico")
    (root / "data.txt").write_text("hello", encoding="utf-8")
    manifest = build_manifest(root)
    (root / MANIFEST_NAME).write_bytes(manifest)
    (root / SIGNATURE_NAME).write_bytes(key.sign(manifest))
    return manifest


def _check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"  [{'ok' if ok else 'FAIL'}] {label}{f' :: {detail}' if detail else ''}")
    return ok


def _has(problems: list[str], needle: str) -> bool:
    return any(needle in problem for problem in problems)


def main() -> int:
    print("-- integrity manifest --")
    key = Ed25519PrivateKey.generate()
    public = _public(key)
    checks: list[bool] = []

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        original_manifest = _prepare(root, key)

        problems = verify_release(root, public)
        checks.append(_check("clean tree verifies", problems == [], str(problems)))

        (root / "data.txt").write_text("HELLO", encoding="utf-8")
        problems = verify_release(root, public)
        checks.append(
            _check("modified file detected", _has(problems, "hash mismatch: data.txt"), str(problems))
        )

        (root / "data.txt").write_text("hello", encoding="utf-8")
        problems = verify_release(root, public)
        checks.append(_check("restored tree verifies", problems == [], str(problems)))

        (root / MANIFEST_NAME).write_bytes(original_manifest + b" ")
        problems = verify_release(root, public)
        checks.append(
            _check("tampered manifest rejected", _has(problems, "signature"), str(problems))
        )
        (root / MANIFEST_NAME).write_bytes(original_manifest)

        other = Ed25519PrivateKey.generate()
        problems = verify_release(root, _public(other))
        checks.append(
            _check("wrong public key rejected", _has(problems, "signature"), str(problems))
        )

        (root / "evil.dll").write_bytes(b"payload")
        problems = verify_release(root, public)
        checks.append(
            _check(
                "extra native file detected",
                _has(problems, "unexpected native file: evil.dll"),
                str(problems),
            )
        )
        (root / "evil.dll").unlink()

        # macOS: codesign rewrites the launcher while sealing the bundle, so
        # the build signs a manifest that deliberately excludes it.  Changes
        # to that file must not fail verification; everything else still must.
        (root / "FiNet").write_bytes(b"launcher")
        mac_manifest = build_manifest(root, exclude=["FiNet"])
        (root / MANIFEST_NAME).write_bytes(mac_manifest)
        (root / SIGNATURE_NAME).write_bytes(key.sign(mac_manifest))
        problems = verify_release(root, public)
        checks.append(_check("excluded launcher verifies", problems == [], str(problems)))

        (root / "FiNet").write_bytes(b"launcher rewritten by codesign")
        problems = verify_release(root, public)
        checks.append(_check("excluded launcher may change", problems == [], str(problems)))

        (root / "lib" / "thing.dll").write_bytes(b"tampered")
        problems = verify_release(root, public)
        checks.append(
            _check("other files still checked", _has(problems, "lib/thing.dll"), str(problems))
        )
        (root / "lib" / "thing.dll").write_bytes(b"dll")

        (root / MANIFEST_NAME).unlink()
        problems = verify_release(root, public)
        checks.append(
            _check("missing manifest rejected", _has(problems, "missing FiNet.manifest"), str(problems))
        )

        (root / MANIFEST_NAME).write_bytes(original_manifest)
        (root / SIGNATURE_NAME).unlink()
        problems = verify_release(root, public)
        checks.append(
            _check(
                "missing signature rejected",
                _has(problems, "missing FiNet.manifest.sig"),
                str(problems),
            )
        )

    print()
    print("RESULT:", "PASS" if all(checks) else "FAIL")
    return 0 if all(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
