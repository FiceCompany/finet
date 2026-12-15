"""Platform-neutral device identity for one Fi.Net account.

The first step towards "one account, many devices" is a table of devices in
which every entry is signed by the account's master (identity) key.  The wire
format is deliberately plain JSON over UTF-8/base64url — no Python pickles, no
Qt types, no platform-specific field names — so a future Fi.Net Android client
can mint and verify exactly the same payloads.

Layout::

    pairing request (new device -> account)
      {"v":1,"type":"request","device_id":...,"device_name":...,
       "platform":...,"pub":...,"issued":...,"nonce":...}

    certificate (account -> device)
      {"v":1,"type":"cert","nid":<account nid>,"device_id":...,
       "device_name":...,"platform":...,"pub":...,"issued":...,
       "nonce":...,"sig":<base64 Ed25519 by master key>}

A certificate is only trusted when its signature verifies under the account's
``sign_pub`` — the same key that already vouches for the t2t encryption key, so
a device table can never be forged by a relay or a peer.
"""
from __future__ import annotations

import base64
import json
import secrets
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from finet.core import transport_crypto

DEVICE_VERSION = 1
PAIR_PREFIX = "finet:pair:"
PAIR_URL_PREFIX = "finet://pair/"
PAIR_TTL_SECONDS = 10 * 60
_SIGNED_FIELDS = (
    "v",
    "type",
    "nid",
    "device_id",
    "device_name",
    "platform",
    "pub",
    "issued",
    "nonce",
    "master",
)


def new_device_id() -> str:
    return uuid.uuid4().hex


def current_platform() -> str:
    """A stable token (``windows``/``macos``/``linux``/``android``...) peers
    and a future mobile client can compare, not a marketing string."""
    import platform as _platform

    name = (_platform.system() or "").strip().lower()
    return {"darwin": "macos", "win32": "windows", "cygwin": "windows"}.get(name, name or "unknown")


def default_device_name() -> str:
    import socket as _socket

    try:
        return (_socket.gethostname() or "").strip()[:60]
    except Exception:
        return ""


def pair_request(account: Any, password: str) -> Optional[Dict[str, Any]]:
    """This installation's request code, carrying its own device key."""
    from finet.core.account import device_private_key

    _, public = device_private_key(account, password)
    public = public or str(getattr(account, "device_pub", "") or "")
    if not public:
        return None
    return build_pair_request(
        str(getattr(account, "device_name", "") or ""),
        str(getattr(account, "device_platform", "") or ""),
        public,
        str(getattr(account, "device_id", "") or "") or None,
    )


def own_certificate(account: Any) -> Optional[Dict[str, Any]]:
    row = find_device(account, str(getattr(account, "device_id", "") or ""))
    if row is None:
        return None
    cert = {
        "v": DEVICE_VERSION,
        "type": "cert",
        "nid": str(getattr(account, "nid", "") or ""),
        "device_id": row.get("device_id"),
        "device_name": row.get("name"),
        "platform": row.get("platform"),
        "pub": row.get("pub"),
        "issued": row.get("issued"),
        "nonce": row.get("nonce"),
        "master": str(getattr(account, "sign_pub", "") or ""),
        "sig": row.get("sig"),
    }
    return cert


def canonical(payload: Dict[str, Any]) -> bytes:
    """Stable bytes for signing, identical on every platform."""
    fields = {key: payload.get(key) for key in _SIGNED_FIELDS}
    raw = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return b"finet.device.v1|" + raw.encode("utf-8")


def build_pair_request(device_name: str, platform: str, device_pub: str,
                       device_id: Optional[str] = None) -> Dict[str, Any]:
    """What the *new* device shows as a QR code / short link."""
    return {
        "v": DEVICE_VERSION,
        "type": "request",
        "nid": "",
        "device_id": device_id or new_device_id(),
        "device_name": str(device_name or "").strip()[:60],
        "platform": str(platform or "").strip()[:32],
        "pub": str(device_pub or ""),
        "issued": int(time.time()),
        "nonce": secrets.token_hex(16),
    }


def build_certificate(request: Dict[str, Any], account_nid: str, master_private,
                      master_pub: str = "") -> Optional[Dict[str, Any]]:
    """Sign a pairing request with the account's master key."""
    if not isinstance(request, dict) or request.get("type") != "request":
        return None
    if not request.get("device_id") or not request.get("pub"):
        return None
    cert = {
        "v": DEVICE_VERSION,
        "type": "cert",
        "nid": str(account_nid or ""),
        "device_id": str(request.get("device_id")),
        "device_name": str(request.get("device_name") or "")[:60],
        "platform": str(request.get("platform") or "")[:32],
        "pub": str(request.get("pub")),
        "issued": int(time.time()),
        "nonce": str(request.get("nonce") or secrets.token_hex(16)),
        "master": str(master_pub or ""),
    }
    cert["sig"] = transport_crypto.sign_bytes(master_private, canonical(cert))
    return cert if cert["sig"] else None


def verify_certificate(cert: Dict[str, Any], master_pub: str) -> bool:
    """Whether ``cert`` was signed by the holder of ``master_pub``."""
    if not isinstance(cert, dict) or cert.get("type") != "cert":
        return False
    if not cert.get("device_id") or not cert.get("pub"):
        return False
    return transport_crypto.verify_bytes(canonical(cert), str(cert.get("sig") or ""), master_pub)


def verify_standalone(cert: Dict[str, Any]) -> bool:
    """Verify against the master key the certificate itself names."""
    return verify_certificate(cert, str((cert or {}).get("master") or ""))


def certificate_is_fresh(cert: Dict[str, Any], ttl: int = PAIR_TTL_SECONDS) -> bool:
    try:
        issued = int(cert.get("issued") or 0)
    except (TypeError, ValueError):
        return False
    return issued > 0 and abs(time.time() - issued) <= ttl


def pairing_code(payload: Dict[str, Any]) -> str:
    """Opaque, URL-safe string that fits in a QR code or a chat message."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return PAIR_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def pairing_url(payload: Dict[str, Any]) -> str:
    """Same payload as a link a phone camera can open directly."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return PAIR_URL_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def parse_pairing_code(text: str) -> Optional[Dict[str, Any]]:
    """Accept either form, and refuse anything that is not a JSON object."""
    raw = str(text or "").strip()
    if raw.startswith(PAIR_PREFIX):
        raw = raw[len(PAIR_PREFIX):]
    elif raw.startswith(PAIR_URL_PREFIX):
        raw = raw[len(PAIR_URL_PREFIX):]
    else:
        return None
    raw = raw.split("?", 1)[0]
    try:
        padded = raw + "=" * (-len(raw) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def own_device(account: Any) -> Dict[str, Any]:
    """The device table row describing this installation."""
    return {
        "device_id": str(getattr(account, "device_id", "") or ""),
        "name": str(getattr(account, "device_name", "") or ""),
        "platform": str(getattr(account, "device_platform", "") or ""),
        "issued": 0,
        "revoked": False,
        "current": True,
    }


def devices(account: Any) -> List[Dict[str, Any]]:
    rows = getattr(account, "devices", None)
    return list(rows) if isinstance(rows, list) else []


def active_devices(account: Any) -> List[Dict[str, Any]]:
    return [row for row in devices(account) if isinstance(row, dict) and not row.get("revoked")]


def find_device(account: Any, device_id: str) -> Optional[Dict[str, Any]]:
    for row in devices(account):
        if isinstance(row, dict) and row.get("device_id") == device_id:
            return row
    return None


def add_device(account: Any, cert: Dict[str, Any]) -> Tuple[bool, str]:
    """Verify ``cert`` against the account master key and add its device.

    Returns ``(ok, reason)``; the reason is a stable token the UI can
    translate instead of a human sentence from this layer.
    """
    master_pub = str(getattr(account, "sign_pub", "") or "")
    if not master_pub:
        return False, "no-master-key"
    if not verify_certificate(cert, master_pub):
        return False, "bad-signature"
    if str(cert.get("nid") or "") != str(getattr(account, "nid", "") or ""):
        return False, "wrong-account"
    device_id = str(cert.get("device_id") or "")
    if not device_id:
        return False, "missing-device"
    existing = find_device(account, device_id)
    if existing and existing.get("revoked"):
        return False, "revoked"
    if not certificate_is_fresh(cert):
        return False, "stale-certificate"
    row = {
        "device_id": device_id,
        "name": str(cert.get("device_name") or "")[:60],
        "platform": str(cert.get("platform") or "")[:32],
        "pub": str(cert.get("pub") or ""),
        "issued": int(cert.get("issued") or 0),
        "nonce": str(cert.get("nonce") or ""),
        "sig": str(cert.get("sig") or ""),
        "revoked": False,
    }
    if existing:
        existing.update(row)
    else:
        account.devices = devices(account) + [row]
    return True, "ok"


def revoke_device(account: Any, device_id: str) -> bool:
    """Mark a device unusable without deleting its history row.

    Kept instead of removed so a replayed certificate can never quietly
    re-add a revoked device on another installation.
    """
    dev_id = str(device_id or "").strip()
    if not dev_id:
        return False
    row = find_device(account, dev_id)
    if row is None:
        row = {
            "device_id": dev_id,
            "name": dev_id[:16],
            "platform": "",
            "pub": "",
            "issued": int(time.time()),
            "nonce": "",
            "sig": "",
            "revoked": True,
        }
        account.devices = devices(account) + [row]
        return True
    row["revoked"] = True
    return True


def merge_devices(account: Any, remote_rows: Any) -> bool:
    """Merge remote device records into ``account.devices``.

    Revocations are monotonic: once a device is marked ``revoked=True`` on
    either side, it stays revoked after merging.  Returns ``True`` when the
    local list changed.
    """
    if not isinstance(remote_rows, list):
        return False
    current = [dict(r) for r in devices(account) if isinstance(r, dict) and r.get("device_id")]
    by_id = {str(r["device_id"]): r for r in current}
    changed = False
    for raw in remote_rows:
        if not isinstance(raw, dict):
            continue
        dev_id = str(raw.get("device_id") or "").strip()
        if not dev_id:
            continue
        existing = by_id.get(dev_id)
        if existing is None:
            entry = {
                "device_id": dev_id,
                "name": str(raw.get("name") or "")[:60],
                "platform": str(raw.get("platform") or "")[:32],
                "pub": str(raw.get("pub") or ""),
                "issued": int(raw.get("issued") or 0),
                "nonce": str(raw.get("nonce") or ""),
                "sig": str(raw.get("sig") or ""),
                "revoked": bool(raw.get("revoked")),
            }
            current.append(entry)
            by_id[dev_id] = entry
            changed = True
        else:
            if raw.get("revoked") and not existing.get("revoked"):
                existing["revoked"] = True
                changed = True
            for field_name in ("name", "platform"):
                val = str(raw.get(field_name) or "").strip()
                if val and not str(existing.get(field_name) or "").strip():
                    existing[field_name] = val
                    changed = True
    if changed:
        account.devices = current
    return changed


def device_is_current(account: Any, device_id: str) -> bool:
    return bool(device_id) and str(getattr(account, "device_id", "") or "") == device_id


def stamp_device(account: Any, platform: str, device_name: str = "") -> None:
    """Give a fresh installation its own device id, if it has none yet."""
    if not str(getattr(account, "device_id", "") or ""):
        account.device_id = new_device_id()
    if platform and not str(getattr(account, "device_platform", "") or ""):
        account.device_platform = str(platform)[:32]
    if device_name and not str(getattr(account, "device_name", "") or ""):
        account.device_name = str(device_name).strip()[:60]


def ensure_own_certificate(account: Any, password: str) -> bool:
    """Put this installation's own certificate into the account device table.

    A device imported from a license key holds the account's master key, so it
    can sign its own row instead of waiting for the two-code exchange.  The
    certificate carries this device's public key only; the master key never
    leaves the account file.
    """
    device_id = str(getattr(account, "device_id", "") or "")
    if not device_id:
        return False
    row = find_device(account, device_id)
    own_pub = str(getattr(account, "device_pub", "") or "")
    if row and own_pub and row.get("pub") == own_pub and not row.get("revoked"):
        return True
    private, public = master_keypair(account, password)
    if private is None:
        return False
    request = pair_request(account, password)
    if not request:
        return False
    cert = build_certificate(
        request,
        str(getattr(account, "nid", "") or ""),
        private,
        str(getattr(account, "sign_pub", "") or public),
    )
    if not cert:
        return False
    ok, _reason = add_device(account, cert)
    return ok


def master_keypair(account: Any, password: str):
    """``(private, public_b64)`` for signing certificates, or ``(None, "")``.

    Imported lazily: ``finet.core.account`` imports the crypto helpers and must
    not pull the device module into its own import cycle.
    """
    from finet.core.account import unlock_peer_private

    try:
        material = unlock_peer_private(account, password)
    except Exception:
        return None, ""
    return transport_crypto.signing_keypair(material)
