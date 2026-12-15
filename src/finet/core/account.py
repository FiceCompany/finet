"""Encrypted .fdbt account storage."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import socket
import struct
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from finet.core.config import (
    APP_ICONS_DIR,
    ICONS_DIR,
    TRANSPORT_BOOTSTRAP,
    TRANSPORT_CONNECTIONS,
    TRANSPORT_SERVER,
    USERS_DIR,
    resolve_downloads_dir,
)
from finet.core.crypto import (
    SCRYPT_N,
    SCRYPT_P,
    SCRYPT_R,
    account_kdf_parameters,
    aes_decrypt,
    aes_encrypt,
    derive_account_keys_v3,
    derive_key,
    parse_account_kdf_parameters,
    validate_scrypt_params,
    verify_password,
    verify_password_v3,
)
from finet.core.e2ee import public_key_b64
from finet.core.games import clean_games
from finet.core.identity import (
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)


LOCKED_FIELDS = frozenset(
    {
        "color",
        "n_font",
        "m_font",
        "nid",
        "linklocal",
        "identity_salt",
        "snpid",
        "gender",
        "password_hash",
        "password_salt",
        "peer_pub",
        "peer_priv_enc",
    }
)

_UNSET = object()

NETWORK_EXTRAS = (TRANSPORT_BOOTSTRAP, TRANSPORT_CONNECTIONS, TRANSPORT_SERVER)


def clean_network_tokens(values) -> List[str]:
    """Keep only known extra-network tokens, de-duplicated and ordered."""
    wanted = {str(value or "").strip().lower() for value in (values or [])}
    return [token for token in NETWORK_EXTRAS if token in wanted]


STATUS_MAX_CHARS = 12
DESCRIPTION_MAX_CHARS = 75
MOOD_MAX_CHARS = 16

GENDERS = ("none", "she/her", "he/him", "nb")

EMPTY_CLEARS_PROFILE_FIELDS = frozenset(
    {"status", "description", "mood_color", "mood_label", "favorite_games"}
)


def clean_status(value: Any) -> str:
    return str(value or "").strip()[:STATUS_MAX_CHARS]


def clean_description(value: Any) -> str:
    return str(value or "").strip()[:DESCRIPTION_MAX_CHARS]


def clean_mood_label(value: Any) -> str:
    return str(value or "").strip()[:MOOD_MAX_CHARS]


def clean_gender(value: Any) -> str:
    value = str(value or "").strip().lower()
    return value if value in GENDERS else "none"


def clean_mood_color(value: Any) -> str:
    raw = str(value or "").strip()
    candidate = raw if raw.startswith("#") else f"#{raw}"
    if len(candidate) == 7 and all(ch in "0123456789abcdefABCDEF" for ch in candidate[1:]):
        return candidate.upper()
    return ""


def clean_sound_name(value: Any) -> str:
    """Accept only a bare filename, never a path out of the sounds folder."""
    name = str(value or "").strip()
    if not name or Path(name).name != name or name in (".", ".."):
        return ""
    return name[:120]


def clean_app_icon(value: Any) -> str:
    """Validate an icon token: a shipped catalogue name or ``custom:<file>``."""
    token = str(value or "").strip()
    if not token:
        return ""
    custom = token.startswith("custom:")
    name = token.split(":", 1)[1] if custom else token
    if not name or Path(name).name != name or name in (".", ".."):
        return ""
    if name.lower().rsplit(".", 1)[-1] not in {"png", "ico", "jpg", "jpeg", "bmp"}:
        return ""
    folder = APP_ICONS_DIR if custom else ICONS_DIR
    return token if (folder / name).is_file() else ""


@dataclass
class Account:
    name: str
    password_hash: str
    password_salt: str
    color: str
    n_font: str
    m_font: str
    nid: str
    linklocal: str
    identity_salt: str
    peer_pub: str
    peer_priv_enc: str
    ecdh_pub: str = ""
    ecdh_sig: str = ""
    sign_pub: str = ""
    snpid: str = ""
    theme: str = "Dark"
    lang: str = "RU"
    interface_font: str = ""
    status: str = "online"
    description: str = ""
    gender: str = "none"
    mood_color: str = ""
    mood_label: str = ""
    avatar: str = ""
    banner: str = ""
    favorite_games: List[Dict[str, Any]] = field(default_factory=list)
    ip: str = ""
    servers: List[str] = field(default_factory=list)
    my_servers: List[Dict[str, Any]] = field(default_factory=list)
    notify_sound: str = "reg-notif-sound.ogg"
    call_sound: str = "reg-call-sound.ogg"
    notify_enabled: bool = True
    notify_t2t: bool = True
    notify_calls: bool = True
    notify_servers: bool = True
    notify_fields: bool = True
    app_icon: str = ""
    bootstrap_peers: List[str] = field(default_factory=list)
    saved_networks: List[Dict[str, Any]] = field(default_factory=list)
    active_network_id: str = ""
    bootstrap_enabled: bool = False
    downloads_dir: str = ""
    transport_mode: str = "dht"
    dht_network: str = "mainline"
    dht_routers: List[str] = field(default_factory=list)
    dht_servers: List[str] = field(default_factory=list)
    multi_network: bool = False
    active_networks: Optional[List[str]] = None
    own_server: str = ""
    connections_tab: bool = False
    minimize_to_tray: bool = True
    turn_servers: List[str] = field(default_factory=list)
    custom_theme: Optional[Dict[str, Any]] = None
    custom_themes: List[Dict[str, Any]] = field(default_factory=list)
    voice_note_key: str = "V"
    emoji_pack: str = ""
    show_media_history: bool = True
    t2t_status_tabs: bool = True
    compacted_mode: bool = False
    show_scroll_down_btn: bool = True
    dnd_mode: bool = False
    lock_hotkey_enabled: bool = True
    lock_hotkey: str = "Ctrl+L"
    clipboard_history_enabled: bool = True
    clipboard_hotkey: str = "Ctrl+Shift+V"
    blocked_nids: List[str] = field(default_factory=list)
    last_seen_whats_new: str = ""
    ghost_mode: bool = False
    t2t_folders: List[Dict[str, Any]] = field(default_factory=list)
    archived_chats: List[str] = field(default_factory=list)
    t2t_snippets: Dict[str, str] = field(default_factory=dict)
    t2t_formatting_enabled: bool = True
    upload_limit_mbps: float = 0.0
    muted_contacts: Dict[str, float] = field(default_factory=dict)
    contact_sounds: Dict[str, str] = field(default_factory=dict)
    network_setup_done: bool = False
    nat_enabled: bool = True
    relay_enabled: bool = True
    gif_api_key: str = ""
    gif_provider: str = ""
    input_device: Optional[int] = None
    output_device: Optional[int] = None
    camera_device: Optional[int] = None
    kdf_version: int = 2
    kdf_params: str = ""
    device_id: str = ""
    device_name: str = ""
    device_platform: str = ""
    device_pub: str = ""
    device_priv_enc: str = ""
    devices: List[Dict[str, Any]] = field(default_factory=list)
    field_created_ts: float = 0.0
    auto_lock_minutes: int = 0
    panic_pin_hash: str = ""
    panic_pin_salt: str = ""
    panic_action: str = "clear_cache"
    verify_file_sha256: bool = False
    mic_noise_gate: int = 0
    global_search_hotkey: str = "Ctrl+K"
    global_search_hotkey_enabled: bool = True

    def public_profile(self, include_media: bool = False) -> Dict[str, Any]:
        """Profile fields sent to peers.

        ``include_media`` is deliberately opt-in.  The same dictionary is
        stored in Mainline DHT records and gossiped over UDP, where a base64
        picture would blow the datagram budget; direct channels (t2t presence,
        BayEvery presence, a server join) ask for the pictures explicitly.
        """
        profile = {
            "name": self.name,
            "color": self.color,
            "n_font": self.n_font,
            "m_font": self.m_font,
            "nid": self.nid,
            "linklocal": self.linklocal,
            "snpid": self.snpid,
            "status": clean_status(self.status),
            "description": clean_description(self.description),
            "gender": clean_gender(self.gender),
            "mood_color": clean_mood_color(self.mood_color),
            "mood_label": clean_mood_label(self.mood_label),
            "peer_pub": self.peer_pub,
            "ecdh_pub": self.ecdh_pub,
        }
        if getattr(self, "device_id", ""):
            profile["device_id"] = str(self.device_id)
        if self.ecdh_pub and self.ecdh_sig and self.sign_pub:
            profile["ecdh_sig"] = self.ecdh_sig
            profile["sign_pub"] = self.sign_pub
        if include_media:
            profile["avatar"] = self.avatar or ""
            profile["banner"] = self.banner or ""
            profile["favorite_games"] = clean_games(self.favorite_games)
        return profile

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Account":
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        filtered = {k: v for k, v in data.items() if k in known}
        filtered.setdefault("servers", [])
        filtered.setdefault("my_servers", [])
        filtered.setdefault("bootstrap_peers", [])
        filtered.setdefault("saved_networks", [])
        filtered.setdefault("dht_routers", [])
        filtered.setdefault("dht_servers", [])
        filtered.setdefault("favorite_games", [])
        filtered.setdefault("devices", [])
        filtered.setdefault("turn_servers", [])
        filtered.setdefault("custom_theme", None)
        filtered.setdefault("custom_themes", [])
        filtered.setdefault("voice_note_key", "V")
        filtered.setdefault("emoji_pack", "")
        filtered.setdefault("show_media_history", True)
        filtered.setdefault("t2t_status_tabs", True)
        filtered.setdefault("compacted_mode", False)
        filtered.setdefault("show_scroll_down_btn", True)
        filtered.setdefault("dnd_mode", False)
        filtered.setdefault("lock_hotkey_enabled", True)
        filtered.setdefault("lock_hotkey", "Ctrl+L")
        filtered.setdefault("clipboard_history_enabled", True)
        filtered.setdefault("clipboard_hotkey", "Ctrl+Shift+V")
        filtered.setdefault("blocked_nids", [])
        filtered.setdefault("last_seen_whats_new", "")
        filtered.setdefault("ghost_mode", False)
        filtered.setdefault("t2t_folders", [])
        filtered.setdefault("archived_chats", [])
        filtered.setdefault("t2t_snippets", {})
        filtered.setdefault("t2t_formatting_enabled", True)
        filtered.setdefault("upload_limit_mbps", 0.0)
        filtered.setdefault("muted_contacts", {})
        filtered.setdefault("contact_sounds", {})
        filtered.setdefault("auto_lock_minutes", 0)
        filtered.setdefault("panic_pin_hash", "")
        filtered.setdefault("panic_pin_salt", "")
        filtered.setdefault("panic_action", "clear_cache")
        filtered.setdefault("verify_file_sha256", False)
        filtered.setdefault("mic_noise_gate", 0)
        filtered.setdefault("global_search_hotkey", "Ctrl+K")
        filtered.setdefault("global_search_hotkey_enabled", True)
        return cls(**filtered)


def hash_pin(pin: str) -> tuple[str, str]:
    """Derive a salted PBKDF2-SHA256 digest and hex salt for the panic PIN."""
    cleaned = str(pin or "").strip()
    if not cleaned:
        return ("", "")
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", cleaned.encode("utf-8"), salt, 120_000)
    return (digest.hex(), salt.hex())


def verify_pin(pin: str, pin_hash: str, pin_salt: str) -> bool:
    """Verify a candidate panic PIN in constant time."""
    cleaned = str(pin or "").strip()
    if not cleaned or not pin_hash or not pin_salt:
        return False
    try:
        salt = bytes.fromhex(str(pin_salt))
        expected = bytes.fromhex(str(pin_hash))
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", cleaned.encode("utf-8"), salt, 120_000)
    return hmac.compare_digest(digest, expected)


def _local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def account_path(name: str) -> Path:
    safe = "".join(c for c in name if c.isalnum() or c in ("-", "_", ".", " ")).strip()
    return USERS_DIR / f"{safe}.fdbt"


def _peer_priv_aad(nid: str) -> bytes:
    return b"finet.peer-priv.v3|" + (nid or "").encode("ascii", "ignore")


def _device_seed_aad(nid: str, device_id: str) -> bytes:
    return (
        b"finet.device-key.v1|"
        + (nid or "").encode("utf-8", "ignore")
        + b"|"
        + (device_id or "").encode("utf-8", "ignore")
    )


def account_file_key(account: Account, password: str) -> bytes:
    """The FDBT file key, used to wrap per-device secrets."""
    salt = bytes.fromhex(account.password_salt)
    if int(account.kdf_version or 0) >= 3:
        n, r, p = parse_account_kdf_parameters(account.kdf_params)
        file_key, _ = derive_account_keys_v3(password, salt, n=n, r=r, p=p)
        return file_key
    return derive_key(password, salt)


def ensure_device_identity(account: Account, password: str) -> None:
    """Mint this installation's device signing key once.

    A copied account file keeps the same device row, which is why a *new*
    installation must re-stamp instead of reusing it — that is the import
    flow's job, not this one's.
    """
    if account.device_pub and account.device_priv_enc:
        return
    from finet.core import transport_crypto

    seed = os.urandom(32)
    private, public = transport_crypto.signing_keypair(seed)
    if private is None or not public:
        return
    account.device_pub = public
    account.device_priv_enc = aes_encrypt(
        account_file_key(account, password),
        seed,
        aad=_device_seed_aad(account.nid, account.device_id),
    ).hex()


def device_private_key(account: Account, password: str):
    """``(private, public_b64)`` for this device, or ``(None, "")``."""
    from finet.core import transport_crypto

    if not (account.device_priv_enc and account.device_pub):
        return None, ""
    try:
        seed = aes_decrypt(
            account_file_key(account, password),
            bytes.fromhex(account.device_priv_enc),
            aad=_device_seed_aad(account.nid, account.device_id),
        )
    except Exception:
        return None, ""
    private, public = transport_crypto.signing_keypair(seed)
    return (private, public) if public == account.device_pub else (None, "")


def reset_device_identity(account: Account, password: str) -> None:
    """Forget the local device row so the next ensure mints a fresh one.

    Used when the account file is imported onto another machine: reusing the
    old id and key would make two installations indistinguishable.
    """
    from finet.core.devices_mesh import new_device_id

    account.device_id = new_device_id()
    account.device_pub = ""
    account.device_priv_enc = ""
    account.devices = [
        row for row in account.devices if row.get("device_id") != account.device_id
    ]
    ensure_device_identity(account, password)


def _atomic_write(path: Path, data: bytes) -> None:
    """Write ``data`` without ever leaving a truncated account file behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _read_container(path: Path, password: str) -> tuple[int, Dict[str, Any]]:
    """Return ``(format_version, payload)`` for any supported .fdbt file."""
    try:
        raw = base64.b64decode(path.read_bytes())
    except Exception as exc:
        raise ValueError(f"not a Fi.Net account file: {exc}") from exc
    if raw.startswith(b"FDBT3"):
        if len(raw) < 12:
            raise ValueError("Truncated .fdbt file")
        salt_length = raw[5]
        params_offset = 6 + salt_length
        if salt_length < 1 or len(raw) < params_offset + 6 + 28:
            raise ValueError("Truncated .fdbt file")
        salt = raw[6:params_offset]
        n, r, p = struct.unpack(">IBB", raw[params_offset:params_offset + 6])
        n, r, p = validate_scrypt_params(n, r, p)
        header = raw[:params_offset + 6]
        blob = raw[params_offset + 6:]
        file_key, _ = derive_account_keys_v3(password, salt, n=n, r=r, p=p)
        plaintext = aes_decrypt(file_key, blob, aad=b"finet.fdbt.v3|" + header)
        data = json.loads(plaintext.decode("utf-8"))
        data.setdefault("kdf_version", 3)
        data.setdefault("kdf_params", account_kdf_parameters(n, r, p))
        return 3, data
    if raw.startswith(b"FDBT2"):
        if len(raw) < 6:
            raise ValueError("Truncated .fdbt file")
        salt_length = raw[5]
        if salt_length < 1 or len(raw) < 6 + salt_length + 28:
            raise ValueError("Truncated .fdbt file")
        salt = raw[6:6 + salt_length]
        blob = raw[6 + salt_length:]
        key = derive_key(password, salt)
        plaintext = aes_decrypt(key, blob, aad=b"finet.fdbt.v1")
        return 2, json.loads(plaintext.decode("utf-8"))
    if raw.startswith(b"FDBT1"):
        if len(raw) < 21 + 28:
            raise ValueError("Truncated .fdbt file")
        salt = raw[5:21]
        blob = raw[21:]
        key = derive_key(password, salt)
        plaintext = aes_decrypt(key, blob, aad=b"finet.fdbt.v1")
        return 1, json.loads(plaintext.decode("utf-8"))
    raise ValueError("Unsupported .fdbt format")


def read_account_container(path: Path, password: str) -> tuple[int, Dict[str, Any]]:
    """Public wrapper around the container reader (license import, audit)."""
    return _read_container(Path(path), password)


def _write_account(
    account: Account,
    password: str,
    path: Path,
    version: int,
) -> Path:
    salt = bytes.fromhex(account.password_salt)
    if version >= 3:
        n, r, p = parse_account_kdf_parameters(account.kdf_params)
        account.kdf_version = 3
        account.kdf_params = account_kdf_parameters(n, r, p)
        payload = json.dumps(account.to_dict(), ensure_ascii=False).encode("utf-8")
        file_key, _ = derive_account_keys_v3(password, salt, n=n, r=r, p=p)
        header = b"FDBT3" + bytes([len(salt)]) + salt + struct.pack(">IBB", n, r, p)
        blob = aes_encrypt(file_key, payload, aad=b"finet.fdbt.v3|" + header)
        packed = header + blob
    else:
        payload = json.dumps(account.to_dict(), ensure_ascii=False).encode("utf-8")
        key = derive_key(password, salt)
        blob = aes_encrypt(key, payload, aad=b"finet.fdbt.v1")
        packed = b"FDBT2" + bytes([len(salt)]) + salt + blob
    _atomic_write(path, base64.b64encode(packed))
    return path


_ECDH_SIG_PREFIX = b"finet.t2t.ecdh.v1|"


def ecdh_canonical(nid: str, ecdh_pub: str) -> bytes:
    """Bytes a peer verifies before trusting a published t2t key."""
    return _ECDH_SIG_PREFIX + str(nid or "").encode("utf-8") + b"|" + str(ecdh_pub or "").encode("utf-8")


def _attach_ecdh_signature(account: Account, material: bytes) -> None:
    """Bind ``ecdh_pub`` to the identity signing key derived from ``material``."""
    if not account.ecdh_pub or not material:
        return
    try:
        from finet.core import transport_crypto as tcrypto

        private, sign_pub = tcrypto.signing_keypair(material)
        if private is None or not sign_pub:
            return
        account.sign_pub = sign_pub
        account.ecdh_sig = tcrypto.sign_bytes(
            private, ecdh_canonical(account.nid, account.ecdh_pub)
        )
    except Exception:
        account.ecdh_sig = ""


def register_account(
    name: str,
    password: str,
    color: str,
    n_font: str,
    m_font: str = "Consolas",
    theme: str = "Dark",
    lang: str = "RU",
    gender: str = "none",
) -> Account:
    path = account_path(name)
    if path.exists():
        raise FileExistsError(f"Account already exists: {path.name}")

    salt = os.urandom(16)
    n, r, p = SCRYPT_N, SCRYPT_R, SCRYPT_P
    file_key, verifier = derive_account_keys_v3(password, salt, n=n, r=r, p=p)
    pw_hash = verifier.hex()
    seed, id_salt = generate_identity_seed(name, color, n_font, m_font, pw_hash)
    nid = generate_nid(seed)
    local_key = seed
    linklocal = generate_linklocal(local_key)
    peer_pub, peer_priv = generate_peer_keypair_material(seed)
    ecdh_pub = public_key_b64(peer_priv)
    snpid = generate_snpid(seed)

    peer_priv_enc = aes_encrypt(file_key, peer_priv, aad=_peer_priv_aad(nid)).hex()

    from finet.core import devices_mesh

    account = Account(
        name=name,
        password_hash=pw_hash,
        password_salt=salt.hex(),
        color=color,
        n_font=n_font,
        m_font=m_font,
        nid=nid,
        linklocal=linklocal,
        identity_salt=id_salt.hex(),
        peer_pub=peer_pub.hex(),
        peer_priv_enc=peer_priv_enc,
        ecdh_pub=ecdh_pub,
        snpid=snpid,
        theme=theme,
        lang=lang,
        ip=_local_ip(),
        status="online",
        gender=clean_gender(gender),
        kdf_version=3,
        kdf_params=account_kdf_parameters(n, r, p),
        device_id=devices_mesh.new_device_id(),
        device_name=devices_mesh.default_device_name(),
        device_platform=devices_mesh.current_platform(),
    )
    ensure_device_identity(account, password)
    _attach_ecdh_signature(account, peer_priv)
    devices_mesh.ensure_own_certificate(account, password)
    save_account(account, password)
    return account


def save_account(account: Account, password: str) -> Path:
    """Serialize and encrypt an account into .fdbt (FDBT3 for new accounts)."""
    path = account_path(account.name)
    version = 3 if int(account.kdf_version or 0) >= 3 else 2
    existing: Dict[str, Any] | None = None
    existing_version = 0
    if path.exists():
        existing_version, existing = _read_container(path, password)
        if existing_version >= 3 and version < 3:
            version = 3
            account.kdf_version = 3
        allow_migration_change = version >= 3 and existing_version < 3
        for field in LOCKED_FIELDS:
            if allow_migration_change and field in {"password_hash", "peer_priv_enc"}:
                continue
            if field in existing and getattr(account, field, None) != existing.get(field):
                raise ValueError(f"Locked field '{field}' cannot be changed after registration")

    account.ip = account.ip or _local_ip()
    return _write_account(account, password, path, version)


def load_account_raw(path: Path, password: str) -> Dict[str, Any]:
    return _read_container(path, password)[1]


def _migrate_account_to_v3(account: Account, password: str, path: Path) -> None:
    """Re-wrap a legacy account with scrypt + separated keys.

    The old peer private key was encrypted with the PBKDF2 file key.  If that
    blob cannot be opened (for example a hand-built fixture), leave the account
    on the legacy format rather than destroying its identity material.
    """
    if int(account.kdf_version or 0) >= 3:
        return
    try:
        salt = bytes.fromhex(account.password_salt)
        legacy_key = derive_key(password, salt)
        peer_priv = aes_decrypt(legacy_key, bytes.fromhex(account.peer_priv_enc))
    except Exception:
        return
    n, r, p = SCRYPT_N, SCRYPT_R, SCRYPT_P
    file_key, verifier = derive_account_keys_v3(password, salt, n=n, r=r, p=p)
    if account.device_priv_enc and account.device_id:
        try:
            dev_aad = _device_seed_aad(account.nid, account.device_id)
            dev_seed = aes_decrypt(legacy_key, bytes.fromhex(account.device_priv_enc), aad=dev_aad)
            account.device_priv_enc = aes_encrypt(file_key, dev_seed, aad=dev_aad).hex()
        except Exception:
            pass
    account.peer_priv_enc = aes_encrypt(
        file_key, peer_priv, aad=_peer_priv_aad(account.nid)
    ).hex()
    account.password_hash = verifier.hex()
    account.kdf_version = 3
    account.kdf_params = account_kdf_parameters(n, r, p)
    _attach_ecdh_signature(account, peer_priv)
    _write_account(account, password, path, 3)


def login_account(path: Path, password: str, *, persist: bool = True) -> Account:
    version, data = _read_container(path, password)
    if version >= 3:
        if not verify_password_v3(
            password,
            data.get("password_hash", ""),
            data.get("password_salt", ""),
            data.get("kdf_params", ""),
        ):
            raise PermissionError("Wrong password")
    else:
        if not verify_password(password, data["password_hash"], data["password_salt"]):
            raise PermissionError("Wrong password")
    account = Account.from_dict(data)
    if is_own_device_revoked(account):
        raise PermissionError("This device has been revoked")
    if version >= 3:
        account.kdf_version = 3
        account.kdf_params = data.get("kdf_params") or account_kdf_parameters()
    else:
        account.kdf_version = int(data.get("kdf_version", version) or version)
        account.kdf_params = data.get("kdf_params", "")
        _migrate_account_to_v3(account, password, path)
    account.ip = _local_ip()
    material = b""
    if not account.ecdh_pub:
        try:
            material = unlock_peer_private(account, password)
            account.ecdh_pub = public_key_b64(material)
        except Exception:
            account.ecdh_pub = ""
    if account.ecdh_pub and not (account.ecdh_sig and account.sign_pub):
        if not material:
            try:
                material = unlock_peer_private(account, password)
            except Exception:
                material = b""
        _attach_ecdh_signature(account, material)
    from finet.core import devices_mesh

    before = (
        account.device_id,
        account.device_name,
        account.device_platform,
        account.device_pub,
        account.device_priv_enc,
    )
    own_before = dict(devices_mesh.find_device(account, str(account.device_id or "")) or {})
    devices_mesh.stamp_device(
        account, devices_mesh.current_platform(), devices_mesh.default_device_name()
    )
    ensure_device_identity(account, password)
    devices_mesh.ensure_own_certificate(account, password)
    if is_own_device_revoked(account):
        raise PermissionError("This device has been revoked")
    own_after = dict(devices_mesh.find_device(account, str(account.device_id or "")) or {})
    if persist and (
        (
            account.device_id,
            account.device_name,
            account.device_platform,
            account.device_pub,
            account.device_priv_enc,
        )
        != before
        or own_after != own_before
    ):
        try:
            save_account(account, password)
        except Exception:
            pass
    return account


def unlock_peer_private(account: Account, password: str) -> bytes:
    if int(account.kdf_version or 0) >= 3:
        n, r, p = parse_account_kdf_parameters(account.kdf_params)
        file_key, _ = derive_account_keys_v3(
            password, bytes.fromhex(account.password_salt), n=n, r=r, p=p
        )
        return aes_decrypt(
            file_key,
            bytes.fromhex(account.peer_priv_enc),
            aad=_peer_priv_aad(account.nid),
        )
    key = derive_key(password, bytes.fromhex(account.password_salt))
    return aes_decrypt(key, bytes.fromhex(account.peer_priv_enc))


def update_mutable_profile(
    account: Account,
    password: str,
    *,
    status: Optional[str] = None,
    description: Optional[str] = None,
    avatar: Optional[str] = None,
    banner: Optional[str] = None,
    favorite_games: Optional[List[Dict[str, Any]]] = None,
    mood_color: Optional[str] = None,
    mood_label: Optional[str] = None,
    theme: Optional[str] = None,
    lang: Optional[str] = None,
    interface_font: Optional[str] = None,
    notify_sound: Optional[str] = None,
    call_sound: Optional[str] = None,
    notify_enabled: Optional[bool] = None,
    notify_t2t: Optional[bool] = None,
    notify_calls: Optional[bool] = None,
    notify_servers: Optional[bool] = None,
    notify_fields: Optional[bool] = None,
    app_icon: Optional[str] = None,
    my_servers: Optional[List[Dict[str, Any]]] = None,
    bootstrap_peers: Optional[List[str]] = None,
    saved_networks: Optional[List[Dict[str, Any]]] = None,
    active_network_id: Optional[str] = None,
    bootstrap_enabled: Optional[bool] = None,
    downloads_dir: Optional[str] = None,
    transport_mode: Optional[str] = None,
    dht_network: Optional[str] = None,
    dht_routers: Optional[List[str]] = None,
    dht_servers: Optional[List[str]] = None,
    multi_network: Optional[bool] = None,
    active_networks: Any = _UNSET,
    nat_enabled: Optional[bool] = None,
    relay_enabled: Optional[bool] = None,
    gif_api_key: Optional[str] = None,
    gif_provider: Optional[str] = None,
    own_server: Optional[str] = None,
    connections_tab: Optional[bool] = None,
    minimize_to_tray: Optional[bool] = None,
    turn_servers: Optional[List[str]] = None,
    custom_theme: Any = _UNSET,
    custom_themes: Optional[List[Dict[str, Any]]] = None,
    voice_note_key: Optional[str] = None,
    emoji_pack: Optional[str] = None,
    show_media_history: Optional[bool] = None,
    t2t_status_tabs: Optional[bool] = None,
    compacted_mode: Optional[bool] = None,
    show_scroll_down_btn: Optional[bool] = None,
    dnd_mode: Optional[bool] = None,
    lock_hotkey_enabled: Optional[bool] = None,
    lock_hotkey: Optional[str] = None,
    clipboard_history_enabled: Optional[bool] = None,
    clipboard_hotkey: Optional[str] = None,
    blocked_nids: Optional[List[str]] = None,
    last_seen_whats_new: Optional[str] = None,
    ghost_mode: Optional[bool] = None,
    t2t_folders: Optional[List[Dict[str, Any]]] = None,
    archived_chats: Optional[List[str]] = None,
    t2t_snippets: Optional[Dict[str, str]] = None,
    t2t_formatting_enabled: Optional[bool] = None,
    upload_limit_mbps: Optional[float] = None,
    muted_contacts: Optional[Dict[str, float]] = None,
    contact_sounds: Optional[Dict[str, str]] = None,
    network_setup_done: Optional[bool] = None,
    input_device: Any = _UNSET,
    output_device: Any = _UNSET,
    camera_device: Any = _UNSET,
    device_name: Optional[str] = None,
    devices: Optional[List[Dict[str, Any]]] = None,
    field_created_ts: Optional[float] = None,
    auto_lock_minutes: Optional[int] = None,
    panic_pin: Any = _UNSET,
    panic_action: Optional[str] = None,
    verify_file_sha256: Optional[bool] = None,
    mic_noise_gate: Optional[int] = None,
    global_search_hotkey: Optional[str] = None,
    global_search_hotkey_enabled: Optional[bool] = None,
) -> None:
    if status is not None:
        account.status = clean_status(status)
    if description is not None:
        account.description = clean_description(description)
    if avatar is not None:
        account.avatar = str(avatar or "")
    if banner is not None:
        account.banner = str(banner or "")
    if favorite_games is not None:
        account.favorite_games = clean_games(favorite_games)
    if mood_color is not None:
        account.mood_color = clean_mood_color(mood_color)
    if mood_label is not None:
        account.mood_label = clean_mood_label(mood_label)
    if theme is not None:
        account.theme = theme
    if lang is not None:
        account.lang = lang
    if interface_font is not None:
        account.interface_font = str(interface_font or "").strip()
    if notify_sound is not None:
        cleaned = clean_sound_name(notify_sound)
        if cleaned:
            account.notify_sound = cleaned
    if call_sound is not None:
        cleaned = clean_sound_name(call_sound)
        if cleaned:
            account.call_sound = cleaned
    if notify_enabled is not None:
        account.notify_enabled = bool(notify_enabled)
    if notify_t2t is not None:
        account.notify_t2t = bool(notify_t2t)
    if notify_calls is not None:
        account.notify_calls = bool(notify_calls)
    if notify_servers is not None:
        account.notify_servers = bool(notify_servers)
    if notify_fields is not None:
        account.notify_fields = bool(notify_fields)
    if app_icon is not None:
        account.app_icon = clean_app_icon(app_icon)
    if my_servers is not None:
        account.my_servers = my_servers
    if bootstrap_peers is not None:
        account.bootstrap_peers = bootstrap_peers
    if saved_networks is not None:
        account.saved_networks = saved_networks
    if active_network_id is not None:
        account.active_network_id = active_network_id
    if bootstrap_enabled is not None:
        account.bootstrap_enabled = bootstrap_enabled
    if downloads_dir is not None:
        account.downloads_dir = downloads_dir
    if transport_mode is not None:
        account.transport_mode = transport_mode
    if dht_network is not None:
        account.dht_network = dht_network
    if dht_servers is not None:
        account.dht_servers = [str(s).strip() for s in dht_servers if str(s).strip()]
    if dht_routers is not None:
        account.dht_routers = dht_routers
    if multi_network is not None:
        account.multi_network = bool(multi_network)
    if active_networks is not _UNSET:
        account.active_networks = (
            None if active_networks is None else clean_network_tokens(active_networks)
        )
    if nat_enabled is not None:
        account.nat_enabled = nat_enabled
    if relay_enabled is not None:
        account.relay_enabled = relay_enabled
    if gif_api_key is not None:
        account.gif_api_key = gif_api_key
    if gif_provider is not None:
        account.gif_provider = gif_provider
    if own_server is not None:
        account.own_server = own_server
    if connections_tab is not None:
        account.connections_tab = bool(connections_tab)
    if minimize_to_tray is not None:
        account.minimize_to_tray = bool(minimize_to_tray)
    if turn_servers is not None:
        account.turn_servers = [str(s).strip() for s in turn_servers if str(s).strip()]
    if custom_theme is not _UNSET:
        account.custom_theme = dict(custom_theme) if isinstance(custom_theme, dict) else None
    if custom_themes is not None:
        rows = (
            custom_themes
            if isinstance(custom_themes, (list, tuple))
            else []
        )
        account.custom_themes = [
            dict(entry) for entry in rows[:50] if isinstance(entry, dict)
        ]
    if voice_note_key is not None:
        cleaned_key = str(voice_note_key or "V").strip().upper()[:12] or "V"
        account.voice_note_key = cleaned_key
    if emoji_pack is not None:
        account.emoji_pack = "".join(
            ch for ch in str(emoji_pack or "").strip().lower()
            if ch.isalnum() or ch in ("-", "_")
        )[:32]
    if show_media_history is not None:
        account.show_media_history = bool(show_media_history)
    if t2t_status_tabs is not None:
        account.t2t_status_tabs = bool(t2t_status_tabs)
    if compacted_mode is not None:
        account.compacted_mode = bool(compacted_mode)
    if show_scroll_down_btn is not None:
        account.show_scroll_down_btn = bool(show_scroll_down_btn)
    if dnd_mode is not None:
        account.dnd_mode = bool(dnd_mode)
    if lock_hotkey_enabled is not None:
        account.lock_hotkey_enabled = bool(lock_hotkey_enabled)
    if lock_hotkey is not None:
        cleaned_lhk = str(lock_hotkey or "Ctrl+L").strip()[:32] or "Ctrl+L"
        account.lock_hotkey = cleaned_lhk
    if clipboard_history_enabled is not None:
        account.clipboard_history_enabled = bool(clipboard_history_enabled)
    if clipboard_hotkey is not None:
        cleaned_chk = str(clipboard_hotkey or "Ctrl+Shift+V").strip()[:32] or "Ctrl+Shift+V"
        account.clipboard_hotkey = cleaned_chk
    if blocked_nids is not None:
        seen_blocked: list[str] = []
        for raw_nid in blocked_nids:
            tok = str(raw_nid or "").strip()
            if tok and tok not in seen_blocked:
                seen_blocked.append(tok)
        account.blocked_nids = seen_blocked
    if last_seen_whats_new is not None:
        account.last_seen_whats_new = str(last_seen_whats_new or "").strip()[:32]
    if ghost_mode is not None:
        account.ghost_mode = bool(ghost_mode)
    if t2t_folders is not None:
        cleaned_folders: List[Dict[str, Any]] = []
        for entry in (t2t_folders or [])[:32]:
            if not isinstance(entry, dict):
                continue
            fname = str(entry.get("name") or "").strip()[:32]
            if not fname:
                continue
            cids = [str(c).strip() for c in (entry.get("contacts") or []) if str(c).strip()]
            cleaned_folders.append({"name": fname, "contacts": cids})
        account.t2t_folders = cleaned_folders
    if archived_chats is not None:
        seen_arch: list[str] = []
        for raw_cid in archived_chats:
            tok = str(raw_cid or "").strip()
            if tok and tok not in seen_arch:
                seen_arch.append(tok)
        account.archived_chats = seen_arch
    if t2t_snippets is not None and isinstance(t2t_snippets, dict):
        clean_snip: Dict[str, str] = {}
        for k, v in list(t2t_snippets.items())[:100]:
            cmd = str(k or "").strip()[:32]
            if cmd and not cmd.startswith("/"):
                cmd = "/" + cmd
            val = str(v or "")[:1000]
            if cmd:
                clean_snip[cmd] = val
        account.t2t_snippets = clean_snip
    if t2t_formatting_enabled is not None:
        account.t2t_formatting_enabled = bool(t2t_formatting_enabled)
    if upload_limit_mbps is not None:
        try:
            account.upload_limit_mbps = max(0.0, min(1000.0, float(upload_limit_mbps or 0.0)))
        except (TypeError, ValueError):
            account.upload_limit_mbps = 0.0
    if muted_contacts is not None and isinstance(muted_contacts, dict):
        clean_mutes: Dict[str, float] = {}
        for cid, exp in list(muted_contacts.items())[:500]:
            k = str(cid or "").strip()
            if not k:
                continue
            try:
                clean_mutes[k] = float(exp or 0.0)
            except (TypeError, ValueError):
                continue
        account.muted_contacts = clean_mutes
    if contact_sounds is not None and isinstance(contact_sounds, dict):
        clean_snds: Dict[str, str] = {}
        for cid, snd in list(contact_sounds.items())[:500]:
            k = str(cid or "").strip()
            s = clean_sound_name(str(snd or ""))
            if k and s:
                clean_snds[k] = s
        account.contact_sounds = clean_snds
    if network_setup_done is not None:
        account.network_setup_done = bool(network_setup_done)
    if input_device is not _UNSET:
        account.input_device = input_device
    if output_device is not _UNSET:
        account.output_device = output_device
    if camera_device is not _UNSET:
        account.camera_device = camera_device
    if device_name is not None:
        account.device_name = str(device_name).strip()[:60]
    if devices is not None:
        account.devices = [row for row in devices if isinstance(row, dict)]
    if field_created_ts is not None:
        try:
            account.field_created_ts = float(field_created_ts or 0.0)
        except (TypeError, ValueError):
            pass
    if auto_lock_minutes is not None:
        try:
            account.auto_lock_minutes = max(0, min(1440, int(auto_lock_minutes or 0)))
        except (TypeError, ValueError):
            account.auto_lock_minutes = 0
    if panic_pin is not _UNSET:
        raw_pin = str(panic_pin or "").strip()
        if raw_pin:
            p_hash, p_salt = hash_pin(raw_pin)
            account.panic_pin_hash = p_hash
            account.panic_pin_salt = p_salt
        else:
            account.panic_pin_hash = ""
            account.panic_pin_salt = ""
    if panic_action is not None:
        act = str(panic_action or "clear_cache").strip()
        account.panic_action = act if act in ("clear_cache", "hide_chats") else "clear_cache"
    if verify_file_sha256 is not None:
        account.verify_file_sha256 = bool(verify_file_sha256)
    if mic_noise_gate is not None:
        try:
            account.mic_noise_gate = max(0, min(100, int(mic_noise_gate or 0)))
        except (TypeError, ValueError):
            account.mic_noise_gate = 0
    if global_search_hotkey is not None:
        cleaned_gshk = str(global_search_hotkey or "Ctrl+K").strip()[:32] or "Ctrl+K"
        account.global_search_hotkey = cleaned_gshk
    if global_search_hotkey_enabled is not None:
        account.global_search_hotkey_enabled = bool(global_search_hotkey_enabled)
    save_account(account, password)


def is_own_device_revoked(account: Any) -> bool:
    """Return True when the installation's own device entry is marked revoked."""
    dev_id = str(getattr(account, "device_id", "") or "").strip()
    if not dev_id:
        return False
    for row in getattr(account, "devices", None) or []:
        if isinstance(row, dict) and str(row.get("device_id") or "") == dev_id:
            return bool(row.get("revoked"))
    return False


_NOTIFY_SOURCE_ATTRS = {
    "t2t": "notify_t2t",
    "calls": "notify_calls",
    "servers": "notify_servers",
    "fields": "notify_fields",
}


def notification_allowed(account: Any, source: str = "t2t") -> bool:
    """Whether notifications are enabled globally, not muted by DND, and allowed for ``source``."""
    if account is None:
        return True
    if bool(getattr(account, "dnd_mode", False)):
        return False
    if not bool(getattr(account, "notify_enabled", True)):
        return False
    attr = _NOTIFY_SOURCE_ATTRS.get(str(source or "t2t").strip().lower(), "")
    if not attr:
        return True
    return bool(getattr(account, attr, True))


def is_contact_muted(account: Any, contact_id: str, now: Optional[float] = None) -> bool:
    """Whether notifications are muted for ``contact_id`` (0.0 = muted forever, >0 = unix deadline)."""
    if account is None or not contact_id:
        return False
    mutes = getattr(account, "muted_contacts", None) or {}
    if contact_id not in mutes:
        return False
    try:
        until = float(mutes.get(contact_id) or 0.0)
    except (TypeError, ValueError):
        return False
    if until <= 0.0:
        return True
    cur = time.time() if now is None else float(now)
    return cur < until


def account_downloads_dir(account: Optional[Account]) -> Path:
    """Return the folder where files received by ``account`` are saved."""
    return resolve_downloads_dir(account.downloads_dir if account is not None else None)
