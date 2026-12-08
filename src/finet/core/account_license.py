"""Account license keys: carry one account between the user's devices.

A license key is the encrypted ``.fdbt`` container itself, in a copy-paste (or
QR) friendly wrapper::

    finet:license:<base64url json {"v":1,"type":"license","issued":...,
                                   "sum":<sha256>,"data":<base64 .fdbt>}>

The password is *not* part of the key.  Pasting a key alone hands over an
encrypted blob; the account password still has to unlock it, so the code is
safe to send over a chat the same way a password-protected archive is.

Two jobs share one mechanism:

* a **new device** with no ``.fdbt`` installs the account, mints its own device
  id/key (the source device's identity must not be reused) and signs its own
  row into the account's device table;
* an **existing installation** uses a fresh key as an update: profile and
  device rows come from the other device while machine-local settings (the
  device key, download folder, audio devices) stay untouched.

Login requests correlate answers; the encrypted container still requires the
account password before installation. The format is plain JSON/base64url.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from finet.core import account as account_mod
from finet.core import devices_mesh

LICENSE_VERSION = 1
LICENSE_PREFIX = "finet:license:"
LICENSE_URL_PREFIX = "finet://license/"
LOGIN_VERSION = 1
LOGIN_REQUEST_PREFIX = "finet:login-request:"
LOGIN_ANSWER_PREFIX = "finet:login-answer:"
#: Refuse absurd codes before decoding them into memory.
MAX_LICENSE_CHARS = 32 * 1024 * 1024

#: Settings that describe *this machine*, not the account.  A license update
#: must never replace them with the other device's values (a download folder
#: that does not exist here, another machine's microphone index, and above all
#: this installation's own device identity).
LOCAL_FIELDS = (
    "device_id",
    "device_name",
    "device_platform",
    "device_pub",
    "device_priv_enc",
    "downloads_dir",
    "input_device",
    "output_device",
    "camera_device",
    "ip",
)


class LicenseError(ValueError):
    """A stable failure code the UI can translate instead of showing text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def license_code(data: bytes) -> str:
    """Wrap raw ``.fdbt`` bytes into a copy-pasteable license key."""
    body = {
        "v": LICENSE_VERSION,
        "type": "license",
        "issued": int(time.time()),
        "sum": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        # ``.fdbt`` is already an encrypted container; zlib only helps when a
        # caller passes an unusually repetitive file, so the fixed level keeps
        # the common case fast and the output exact.
        "data": _b64encode(zlib.compress(data, 6)),
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return LICENSE_PREFIX + _b64encode(raw.encode("utf-8"))


def parse_license(text: str) -> Dict[str, Any]:
    """Decode and integrity-check a license key.

    Whitespace is ignored: chat clients wrap long pasted codes, and a key that
    fails only because of a line break would look broken to the user.
    """
    raw = "".join(str(text or "").split())
    if len(raw) > MAX_LICENSE_CHARS:
        raise LicenseError("license-invalid")
    if raw.startswith(LICENSE_PREFIX):
        raw = raw[len(LICENSE_PREFIX):]
    elif raw.startswith(LICENSE_URL_PREFIX):
        raw = raw[len(LICENSE_URL_PREFIX):]
    else:
        raise LicenseError("license-invalid")
    raw = raw.split("?", 1)[0].split("#", 1)[0]
    try:
        body = json.loads(_b64decode(raw).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - any decode failure is the same code
        raise LicenseError("license-invalid") from exc
    if not isinstance(body, dict) or body.get("type") != "license":
        raise LicenseError("license-invalid")
    body["data"] = _unpack_data(body)
    return body


def export_from_file(path: Path, password: str) -> str:
    """Read an account file and return its license key.

    The password is required so a typo cannot produce a key for a file that
    the user cannot actually open on the other device.
    """
    path = Path(path)
    try:
        account_mod.read_account_container(path, password)
    except Exception as exc:  # noqa: BLE001 - wrong password or damaged container
        raise LicenseError("license-wrong-password") from exc
    try:
        return license_code(path.read_bytes())
    except OSError as exc:
        raise LicenseError("license-invalid") from exc


def export_account(account: Any, password: str) -> str:
    """Save the current in-memory state, then return its license key."""
    return license_code(_account_bytes(account, password))


def _account_bytes(account: Any, password: str) -> bytes:
    path = account_mod.save_account(account, password)
    return Path(path).read_bytes()


def _json_code(prefix: str, body: Dict[str, Any]) -> str:
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return prefix + _b64encode(raw.encode("utf-8"))


def _decode_code(text: str, prefix: str, kind: str) -> Dict[str, Any]:
    raw = "".join(str(text or "").split())
    if not raw or len(raw) > MAX_LICENSE_CHARS or not raw.startswith(prefix):
        raise LicenseError("license-invalid")
    raw = raw[len(prefix):].split("?", 1)[0].split("#", 1)[0]
    try:
        body = json.loads(_b64decode(raw).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - any decode failure is one code
        raise LicenseError("license-invalid") from exc
    if not isinstance(body, dict) or body.get("type") != kind or body.get("v") != LOGIN_VERSION:
        raise LicenseError("license-invalid")
    return body


def pending_login_request(*, create: bool = False) -> Dict[str, Any]:
    path = account_mod.USERS_DIR / ".login-request"
    if path.exists():
        try:
            return parse_login_request(path.read_text(encoding="utf-8"))
        except (OSError, LicenseError):
            if not create:
                raise
    if not create:
        raise LicenseError("login-request-required")
    request = new_login_request()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(login_request_code(request), encoding="utf-8")
    return request


def finish_login_request() -> None:
    (account_mod.USERS_DIR / ".login-request").unlink(missing_ok=True)


def _unpack_data(body: Dict[str, Any]) -> bytes:
    try:
        decoder = zlib.decompressobj()
        data = decoder.decompress(_b64decode(str(body.get("data") or "")), 16 * 1024 * 1024 + 1)
        if len(data) > 16 * 1024 * 1024 or not decoder.eof or decoder.unused_data:
            raise ValueError("invalid container size")
    except Exception as exc:
        raise LicenseError("license-invalid") from exc
    if not data or hashlib.sha256(data).hexdigest() != str(body.get("sum") or ""):
        raise LicenseError("license-invalid")
    return data


def new_login_request() -> Dict[str, Any]:
    """Create the routing key one device asks another one to answer."""
    return {
        "v": LOGIN_VERSION,
        "type": "login-request",
        "id": secrets.token_hex(16),
        "issued": int(time.time()),
        "platform": devices_mesh.current_platform(),
        "name": devices_mesh.default_device_name() or "",
    }


def login_request_code(request: Optional[Dict[str, Any]] = None) -> str:
    """Wrap a login request (a fresh one by default) into a copyable key."""
    return _json_code(LOGIN_REQUEST_PREFIX, request or new_login_request())


def parse_login_request(text: str) -> Dict[str, Any]:
    """Decode a login request and normalise the fields the UI shows."""
    body = _decode_code(text, LOGIN_REQUEST_PREFIX, "login-request")
    body["id"] = str(body.get("id") or "").strip()
    if not body["id"] or len(body["id"]) > 128:
        raise LicenseError("license-invalid")
    body["name"] = str(body.get("name") or "")[:120]
    body["platform"] = str(body.get("platform") or "")[:40]
    return body


def answer_login_request(text: str, account: Any, password: str) -> str:
    """Export the latest encrypted account in response to a login request."""
    request = parse_login_request(text)
    data = _account_bytes(account, password)
    body = {
        "v": LOGIN_VERSION,
        "type": "login-answer",
        "id": request["id"],
        "issued": int(time.time()),
        "nid": str(getattr(account, "nid", "") or ""),
        "name": str(getattr(account, "name", "") or ""),
        "sum": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "data": _b64encode(zlib.compress(data, 6)),
    }
    return _json_code(LOGIN_ANSWER_PREFIX, body)


def parse_login_answer(text: str) -> Dict[str, Any]:
    """Check transport integrity; authentication requires the account password."""
    body = _decode_code(text, LOGIN_ANSWER_PREFIX, "login-answer")
    body["data"] = _unpack_data(body)
    for field in ("id", "nid", "name"):
        body[field] = str(body.get(field) or "")
    return body


def install_login_answer(
    text: str, password: str, expected_id: str
) -> Tuple[Any, Path, bool]:
    """Install only an answer matching this device's pending request."""
    body = parse_login_answer(text)
    if not expected_id or body["id"] != expected_id:
        raise LicenseError("login-request-mismatch")
    return _install_data(body["data"], password)


def _safe_name(name: str) -> str:
    safe = "".join(ch for ch in str(name or "") if ch.isalnum() or ch in ("-", "_", ".", " "))
    return safe.strip()


def install(text: str, password: str) -> Tuple[Any, Path, bool]:
    """Install or update an account from a license key.

    Returns ``(account, path, updated)`` where ``updated`` is true when this
    installation already had the account and the key refreshed it.
    """
    bundle = parse_license(text)
    return _install_data(bundle["data"], password)


def _install_data(data: bytes, password: str) -> Tuple[Any, Path, bool]:
    if not password:
        raise LicenseError("license-wrong-password")

    with tempfile.TemporaryDirectory(prefix="finet-license-") as raw_dir:
        tmp = Path(raw_dir) / "license.fdbt"
        tmp.write_bytes(data)
        try:
            version, payload = account_mod.read_account_container(tmp, password)
        except Exception as exc:  # noqa: BLE001 - any failure is an unlock failure
            raise LicenseError("license-wrong-password") from exc
        name = _safe_name(str(payload.get("name") or ""))
        nid = str(payload.get("nid") or "")
        if not name or not nid:
            raise LicenseError("license-invalid")

        dest = account_mod.account_path(name)
        local: Optional[Any] = None
        if dest.exists():
            # The destination may only be replaced when it is *this* account.
            # A different password means we cannot prove that, and silently
            # overwriting somebody else's file would destroy their account.
            try:
                _local_version, local_payload = account_mod.read_account_container(
                    dest, password
                )
            except Exception as exc:  # noqa: BLE001
                raise LicenseError("license-name-taken") from exc
            if str(local_payload.get("nid") or "") != nid:
                raise LicenseError("license-name-taken")
            local = account_mod.Account.from_dict(local_payload)

        try:
            account = account_mod.login_account(tmp, password, persist=False)
        except PermissionError as exc:
            raise LicenseError("license-wrong-password") from exc
        except Exception as exc:  # noqa: BLE001
            raise LicenseError("license-wrong-password") from exc

    if local is not None:
        try:
            local_priv = account_mod.unlock_peer_private(local, password)
            incoming_priv = account_mod.unlock_peer_private(account, password)
        except Exception as exc:  # noqa: BLE001
            raise LicenseError("license-wrong-password") from exc
        if local_priv != incoming_priv:
            raise LicenseError("license-wrong-password")
        # Refresh: take the other device's profile and device table, keep this
        # machine's own identity and machine-specific settings.
        for field in LOCAL_FIELDS:
            setattr(account, field, getattr(local, field, None))
        if int(getattr(local, "kdf_version", 0) or 0) >= 3:
            account.peer_priv_enc = local.peer_priv_enc
            account.password_hash = local.password_hash
            account.kdf_version = local.kdf_version
            account.kdf_params = local.kdf_params
    else:
        # New installation: the source device's id/key would make two machines
        # indistinguishable, so mint a fresh identity before it is saved.
        account_mod.reset_device_identity(account, password)
        account.device_name = devices_mesh.default_device_name() or account.device_name
        account.device_platform = devices_mesh.current_platform()

    # The account already holds the master key (it came with the file), so a
    # license import can sign this installation's own device row directly.
    devices_mesh.ensure_own_certificate(account, password)
    try:
        path = account_mod.save_account(account, password)
    except ValueError as exc:
        raise LicenseError("license-invalid") from exc
    return account, path, local is not None
