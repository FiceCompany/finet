"""Embed the Windows application manifest into a built executable.

Nuitka writes a small manifest of its own (``asInvoker``, ``supportedOS`` and
``longPathAware``).  The release manifest adds Per-Monitor V2 DPI awareness and
the Common Controls v6 dependency, and replaces the generic ``Mini`` assembly
identity with the product one.  Windows reads this resource when the process
starts.

This changes only how Windows hosts the window.  It does **not** affect
SmartScreen: that warning is driven by the Authenticode signature and the
reputation Microsoft has collected for the signed file.  See ``SIGNING.md``.

Usage:
    python tools/embed_windows_manifest.py FiNet.exe packaging/windows/FiNet.manifest
    python tools/embed_windows_manifest.py --check FiNet.exe packaging/windows/FiNet.manifest
"""
from __future__ import annotations

import argparse
import ctypes
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

RT_MANIFEST = 24
MANIFEST_RESOURCE_ID = 1
LOAD_LIBRARY_AS_DATAFILE = 0x00000002

if sys.platform == "win32":
    from ctypes import wintypes as _wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _kernel32.BeginUpdateResourceW.argtypes = [_wintypes.LPCWSTR, _wintypes.BOOL]
    _kernel32.BeginUpdateResourceW.restype = _wintypes.HANDLE

    _kernel32.UpdateResourceW.argtypes = [
        _wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        _wintypes.WORD,
        ctypes.c_void_p,
        _wintypes.DWORD,
    ]
    _kernel32.UpdateResourceW.restype = _wintypes.BOOL

    _kernel32.EndUpdateResourceW.argtypes = [_wintypes.HANDLE, _wintypes.BOOL]
    _kernel32.EndUpdateResourceW.restype = _wintypes.BOOL

    _kernel32.LoadLibraryExW.argtypes = [_wintypes.LPCWSTR, _wintypes.HANDLE, _wintypes.DWORD]
    _kernel32.LoadLibraryExW.restype = _wintypes.HMODULE

    _kernel32.FindResourceExW.argtypes = [
        _wintypes.HMODULE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        _wintypes.WORD,
    ]
    _kernel32.FindResourceExW.restype = _wintypes.HANDLE

    _ENUMRESLANGPROC = ctypes.WINFUNCTYPE(
        _wintypes.BOOL,
        _wintypes.HMODULE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        _wintypes.WORD,
        _wintypes.LPARAM,
    )
    _kernel32.EnumResourceLanguagesW.argtypes = [
        _wintypes.HMODULE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        _ENUMRESLANGPROC,
        _wintypes.LPARAM,
    ]
    _kernel32.EnumResourceLanguagesW.restype = _wintypes.BOOL

    _kernel32.LoadResource.argtypes = [_wintypes.HMODULE, _wintypes.HANDLE]
    _kernel32.LoadResource.restype = _wintypes.HANDLE

    _kernel32.LockResource.argtypes = [_wintypes.HANDLE]
    _kernel32.LockResource.restype = ctypes.c_void_p

    _kernel32.SizeofResource.argtypes = [_wintypes.HMODULE, _wintypes.HANDLE]
    _kernel32.SizeofResource.restype = _wintypes.DWORD

    _kernel32.FreeLibrary.argtypes = [_wintypes.HMODULE]
    _kernel32.FreeLibrary.restype = _wintypes.BOOL
else:
    _kernel32 = None


def _resource_id(value: int) -> ctypes.c_void_p:
    """MAKEINTRESOURCE for the ctypes declarations above."""
    return ctypes.c_void_p(value)


def _last_error(action: str) -> OSError:
    return OSError(f"{action}: {ctypes.WinError(ctypes.get_last_error())}")


def _validate_manifest(data: bytes) -> None:
    """Reject a file that is not a Windows assembly manifest."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError(f"manifest is not valid XML: {exc}") from exc
    if root.tag.rsplit("}", 1)[-1] != "assembly":
        raise ValueError("manifest root element must be <assembly>")
    levels = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1] == "requestedExecutionLevel"]
    if not levels:
        raise ValueError("manifest has no requestedExecutionLevel")
    if levels[0].get("level") != "asInvoker":
        raise ValueError("manifest must request asInvoker, not elevation")


def _manifest_languages(exe: Path) -> list[int]:
    """Language ids of the existing RT_MANIFEST entries (may be empty)."""
    handle = _kernel32.LoadLibraryExW(str(exe), None, LOAD_LIBRARY_AS_DATAFILE)
    if not handle:
        raise _last_error(f"cannot open {exe}")
    languages: list[int] = []

    def collect(_module, _type, _name, language, _param):
        languages.append(int(language))
        return True

    try:
        _kernel32.EnumResourceLanguagesW(
            handle,
            _resource_id(RT_MANIFEST),
            _resource_id(MANIFEST_RESOURCE_ID),
            _ENUMRESLANGPROC(collect),
            0,
        )
    finally:
        _kernel32.FreeLibrary(handle)
    return languages


def read_embedded_manifest(exe: Path) -> bytes:
    """Return the RT_MANIFEST resource currently stored in *exe*."""
    if _kernel32 is None:
        raise OSError("reading PE resources is only available on Windows")
    handle = _kernel32.LoadLibraryExW(str(exe), None, LOAD_LIBRARY_AS_DATAFILE)
    if not handle:
        raise _last_error(f"cannot open {exe}")
    try:
        resource = _kernel32.FindResourceExW(
            handle,
            _resource_id(RT_MANIFEST),
            _resource_id(MANIFEST_RESOURCE_ID),
            0,
        )
        if not resource:
            raise _last_error(f"no RT_MANIFEST resource in {exe}")
        size = _kernel32.SizeofResource(handle, resource)
        if not size:
            raise _last_error(f"empty RT_MANIFEST resource in {exe}")
        pointer = _kernel32.LockResource(_kernel32.LoadResource(handle, resource))
        if not pointer:
            raise _last_error(f"cannot lock RT_MANIFEST in {exe}")
        return ctypes.string_at(pointer, size)
    finally:
        _kernel32.FreeLibrary(handle)


def embed_manifest(exe: Path, manifest: Path) -> None:
    """Replace the executable's RT_MANIFEST #1 with *manifest*."""
    if _kernel32 is None:
        raise OSError("updating PE resources is only available on Windows")
    data = manifest.read_bytes()
    _validate_manifest(data)

    # Replace every language variant.  If the executable only has a neutral
    # entry, updating language 0 in place is enough; a binary that inherited a
    # localised manifest (CPython does) would otherwise keep the old one next
    # to the new neutral copy.
    languages = _manifest_languages(exe) or [0]
    handle = _kernel32.BeginUpdateResourceW(str(exe), False)
    if not handle:
        raise _last_error(f"cannot start updating {exe}")
    committed = False
    try:
        buffer = ctypes.create_string_buffer(data)
        for language in languages:
            if not _kernel32.UpdateResourceW(
                handle,
                _resource_id(RT_MANIFEST),
                _resource_id(MANIFEST_RESOURCE_ID),
                language,
                ctypes.cast(buffer, ctypes.c_void_p),
                len(data),
            ):
                raise _last_error(f"cannot update RT_MANIFEST in {exe}")
        if not _kernel32.EndUpdateResourceW(handle, False):
            raise _last_error(f"cannot commit the resource update to {exe}")
        committed = True
    finally:
        if not committed:
            try:
                _kernel32.EndUpdateResourceW(handle, True)
            except Exception:
                pass

    actual = read_embedded_manifest(exe)
    if actual.rstrip(b"\x00") != data.rstrip(b"\x00"):
        raise OSError("embedded manifest does not match the requested file")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("exe", type=Path, help="built Windows executable")
    parser.add_argument("manifest", type=Path, help="assembly manifest to embed")
    parser.add_argument(
        "--check",
        action="store_true",
        help="only verify that the executable already contains this manifest",
    )
    args = parser.parse_args(argv)

    if sys.platform != "win32":
        print("Windows PE resources can only be updated on Windows.", file=sys.stderr)
        return 1
    if not args.exe.is_file():
        print(f"Executable not found: {args.exe}", file=sys.stderr)
        return 1
    if not args.manifest.is_file():
        print(f"Manifest not found: {args.manifest}", file=sys.stderr)
        return 1

    try:
        data = args.manifest.read_bytes()
        _validate_manifest(data)
        if args.check:
            actual = read_embedded_manifest(args.exe)
            if actual.rstrip(b"\x00") != data.rstrip(b"\x00"):
                print(f"Embedded manifest does not match {args.manifest}", file=sys.stderr)
                return 1
            print(f"Embedded manifest verified: {args.exe}")
            return 0
        embed_manifest(args.exe, args.manifest)
    except (OSError, ValueError) as exc:
        print(f"Manifest embedding failed: {exc}", file=sys.stderr)
        return 1

    print(f"Embedded manifest: {args.manifest} -> {args.exe}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
