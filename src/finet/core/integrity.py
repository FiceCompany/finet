"""Signed file manifest for the packaged Windows build.

Nuitka compiles the Python modules into native code, but the distribution still
ships DLLs and ``.pyd`` extensions that can be replaced on disk.  This module
builds a manifest of every immutable shipped file, signs it with Ed25519, and
checks both the signature and the files at startup.  It deliberately imports
only the standard library and ``cryptography``: the check runs before Qt is
loaded, so a tampered Qt plugin is not imported before the signature has been
verified.

A patched executable can skip its own check; the manifest raises the cost of
tampering, it does not make it impossible.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Iterable

from finet.version import PRODUCT, VERSION  # noqa: F401 - re-exported for tools

MANIFEST_NAME = "FiNet.manifest"
SIGNATURE_NAME = "FiNet.manifest.sig"
SCHEMA = 1

#: Raw 32-byte Ed25519 public key.  The private half lives outside the tree,
#: in ``%USERPROFILE%\.finet\manifest_signing.key``, and is never shipped.
PUBLIC_KEY_HEX = "b9b87b52f4c6614065a90b0d2106c39f6271238c6dc07e0016b7193b4fdd7708"

#: State written by the running client, not part of the immutable payload.
MUTABLE_DIRS = frozenset({"users", "files", "temp", "data", "sounds", "banwords", "icons", "profiles"})
MUTABLE_NAMES = frozenset({MANIFEST_NAME, SIGNATURE_NAME, ".finet-instance.lock"})
MUTABLE_SUFFIXES = frozenset({".log", ".pyc", ".pyo"})
NATIVE_SUFFIXES = frozenset({".dll", ".pyd", ".exe"})

_CHUNK = 1024 * 1024


def _exe_dir() -> Path:
    return Path(sys.executable).resolve().parent


def _excluded(rel: Path) -> bool:
    parts = rel.parts
    if not parts:
        return True
    if parts[0] in MUTABLE_DIRS:
        return True
    if "__pycache__" in parts:
        return True
    if rel.name in MUTABLE_NAMES:
        return True
    return rel.suffix.lower() in MUTABLE_SUFFIXES


def _iter_manifest_files(root: Path) -> Iterable[Path]:
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if _excluded(path.relative_to(root)):
            continue
        yield path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_manifest(root: Path, exclude: Iterable[str] = ()) -> bytes:
    """Deterministic manifest bytes for every immutable file under ``root``.

    ``exclude`` lists paths relative to ``root`` that the manifest must not
    cover.  macOS uses it for the main executable: ``codesign`` rewrites that
    file while sealing the bundle, so a hash taken before signing can never
    match.  The platform code signature protects the executable instead.
    """
    root = Path(root)
    skipped = {Path(item).as_posix() for item in exclude}
    files: dict[str, dict[str, object]] = {}
    for path in _iter_manifest_files(root):
        rel = path.relative_to(root).as_posix()
        if rel in skipped:
            continue
        files[rel] = {"sha256": sha256_file(path), "size": path.stat().st_size}
    doc = {"schema": SCHEMA, "product": PRODUCT, "files": files}
    text = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return (text + chr(10)).encode("utf-8")


def _public_key_bytes(public_key: bytes | None) -> bytes:
    if public_key is not None:
        return public_key
    return bytes.fromhex(PUBLIC_KEY_HEX)


def _manifest_dir(root: Path) -> Path:
    """Directory holding the signed manifest for ``root``.

    macOS app bundles keep the executable in ``Contents/MacOS``.  Code signing
    treats every file in that directory as executable code, so the build moves
    the manifest and its signature to ``Contents/Resources`` before signing
    the bundle.  Keep looking next to the executable first so Linux, Windows
    and plain standalone builds are unchanged.
    """
    candidates = (root, root.parent / "Resources", root / "Contents" / "Resources")
    for candidate in candidates:
        if (candidate / MANIFEST_NAME).is_file():
            return candidate
    return root


def verify_release(root: Path | None = None, public_key: bytes | None = None) -> list[str]:
    """Return a list of integrity problems; an empty list means the build is intact."""
    root = Path(root) if root is not None else _exe_dir()
    manifest_dir = _manifest_dir(root)
    manifest_path = manifest_dir / MANIFEST_NAME
    signature_path = manifest_dir / SIGNATURE_NAME
    if not manifest_path.is_file():
        return [f"missing {MANIFEST_NAME}"]
    if not signature_path.is_file():
        return [f"missing {SIGNATURE_NAME}"]

    try:
        manifest_bytes = manifest_path.read_bytes()
        signature = signature_path.read_bytes()
    except OSError as exc:
        return [f"cannot read manifest: {exc}"]

    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        Ed25519PublicKey.from_public_bytes(_public_key_bytes(public_key)).verify(
            signature, manifest_bytes
        )
    except InvalidSignature:
        return ["manifest signature does not match the embedded public key"]
    except Exception as exc:
        return [f"manifest signature check failed: {type(exc).__name__}: {exc}"]

    try:
        doc = json.loads(manifest_bytes.decode("utf-8"))
    except Exception as exc:
        return [f"manifest is not valid JSON: {exc}"]

    problems: list[str] = []
    if doc.get("schema") != SCHEMA:
        problems.append(f"unsupported manifest schema: {doc.get('schema')!r}")
    if doc.get("product") != PRODUCT:
        problems.append(
            f"manifest belongs to {doc.get('product')!r}, expected {PRODUCT!r}"
        )

    files = doc.get("files")
    if not isinstance(files, dict) or not files:
        return problems + ["manifest contains no files"]

    for rel, meta in sorted(files.items()):
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            problems.append(f"unsafe path in manifest: {rel}")
            continue
        path = root / rel_path
        if not path.is_file():
            problems.append(f"missing file: {rel}")
            continue
        if not isinstance(meta, dict):
            problems.append(f"bad entry: {rel}")
            continue
        try:
            if path.stat().st_size != meta.get("size"):
                problems.append(f"size mismatch: {rel}")
                continue
            digest = sha256_file(path)
        except OSError as exc:
            problems.append(f"cannot read {rel}: {exc}")
            continue
        if digest != meta.get("sha256"):
            problems.append(f"hash mismatch: {rel}")

    # An extra native module is how code is injected into a distribution that
    # otherwise matches its manifest.
    expected = set(files)
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in NATIVE_SUFFIXES:
            continue
        rel = path.relative_to(root)
        if _excluded(rel):
            continue
        if rel.as_posix() not in expected:
            problems.append(f"unexpected native file: {rel.as_posix()}")

    return problems
