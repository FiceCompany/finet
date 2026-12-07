#!/usr/bin/env python3
"""Generate the Ed25519 release key or sign a built distribution.

The private key belongs in ``~/.finet/manifest_signing.key`` — outside the tree,
because the tree is zipped and handed around (never inside the distribution).
``keys/manifest_signing.key`` is still read as a fallback for an older checkout,
and ``$FINET_MANIFEST_KEY`` overrides both.  ``--generate-key`` prints the raw
public key to paste into ``src/finet/core/integrity.py``.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from finet.core.integrity import MANIFEST_NAME, SIGNATURE_NAME, build_manifest  # noqa: E402

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402


def _passphrase() -> bytes | None:
    value = os.environ.get("FINET_SIGNING_KEY_PASSPHRASE", "")
    return value.encode("utf-8") if value else None


def _load_key(path: Path) -> Ed25519PrivateKey:
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=_passphrase())
    except (OSError, ValueError, TypeError) as exc:
        raise SystemExit(f"cannot load private key {path}: {exc}")
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit(f"not an Ed25519 private key: {path}")
    return key


def _raw_public(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )


def _generate(path: Path, force: bool) -> int:
    if path.exists() and not force:
        print(f"refusing to overwrite existing key: {path}", file=sys.stderr)
        return 1
    key = Ed25519PrivateKey.generate()
    password = _passphrase()
    encryption = (
        serialization.BestAvailableEncryption(password)
        if password
        else serialization.NoEncryption()
    )
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        encryption,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pem)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    raw = _raw_public(key)
    print(f"private key: {path}")
    print(f"PUBLIC_KEY_HEX={raw.hex()}")
    print(f"public key SHA-256: {hashlib.sha256(raw).hexdigest()}")
    return 0


def _sign(dist: Path, key_path: Path, exclude: list[str] | None = None) -> int:
    dist = dist.resolve()
    if not dist.is_dir():
        print(f"not a directory: {dist}", file=sys.stderr)
        return 1
    if key_path.resolve().is_relative_to(dist):
        print("refusing to sign with a key that lives inside the distribution", file=sys.stderr)
        return 1
    key = _load_key(key_path)
    manifest = build_manifest(dist, exclude or ())
    (dist / MANIFEST_NAME).write_bytes(manifest)
    (dist / SIGNATURE_NAME).write_bytes(key.sign(manifest))
    raw = _raw_public(key)
    print(f"signed: {dist}")
    print(f"entries: {manifest.count(b'"sha256"')}")
    print(f"manifest SHA-256: {hashlib.sha256(manifest).hexdigest()}")
    print(f"PUBLIC_KEY_HEX={raw.hex()}")
    print(f"public key SHA-256: {hashlib.sha256(raw).hexdigest()}")
    return 0


def _default_key_path() -> str:
    """Where the signing key is looked up when ``--key`` is not given.

    The private key must not sit in the tree that is packaged or handed to
    somebody else, so the per-user location is preferred; the in-tree path is
    only a fallback for a checkout that still keeps it there.
    """
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    candidates = (
        home / ".finet" / "manifest_signing.key",
        PROJECT_ROOT / "keys" / "manifest_signing.key",
    )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return str(candidates[0])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist", nargs="?", help="built distribution directory to sign")
    parser.add_argument(
        "--key",
        default=os.environ.get("FINET_MANIFEST_KEY") or _default_key_path(),
        help="Ed25519 private key (PEM); defaults to $FINET_MANIFEST_KEY",
    )
    parser.add_argument("--generate-key", metavar="PATH", help="create a new private key")
    parser.add_argument("--force", action="store_true", help="overwrite an existing key")
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="PATH",
        help="file relative to the distribution that the manifest must skip",
    )
    args = parser.parse_args()

    if args.generate_key:
        return _generate(Path(args.generate_key), args.force)
    if not args.dist:
        parser.error("a distribution directory is required unless --generate-key is used")
    return _sign(Path(args.dist), Path(args.key), args.exclude)


if __name__ == "__main__":
    raise SystemExit(main())
