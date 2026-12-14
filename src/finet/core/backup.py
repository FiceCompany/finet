"""Encrypted .fibackup export, JSON inspection, and account settings restore."""
from __future__ import annotations

import json
import os
import struct
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from finet.core.account import Account, save_account
from finet.core.crypto import SCRYPT_N, SCRYPT_P, SCRYPT_R, aes_decrypt, aes_encrypt
from finet.version import VERSION as APP_VERSION

BACKUP_MAGIC = b"FIBK1"
_BACKUP_AAD = b"finet.fibackup.v1"

_RESTORABLE_BOOL_FIELDS = (
    "notify_enabled",
    "notify_t2t",
    "notify_calls",
    "notify_servers",
    "notify_fields",
    "dnd_mode",
    "show_scroll_down_btn",
    "lock_hotkey_enabled",
    "clipboard_history_enabled",
    "show_media_history",
    "t2t_status_tabs",
    "compacted_mode",
    "connections_tab",
    "minimize_to_tray",
    "nat_enabled",
    "relay_enabled",
    "bootstrap_enabled",
    "multi_network",
)

_RESTORABLE_STR_FIELDS = (
    "status",
    "description",
    "gender",
    "mood_color",
    "mood_label",
    "theme",
    "lang",
    "interface_font",
    "notify_sound",
    "call_sound",
    "app_icon",
    "voice_note_key",
    "lock_hotkey",
    "clipboard_hotkey",
    "emoji_pack",
    "downloads_dir",
    "transport_mode",
    "dht_network",
    "own_server",
    "active_network_id",
)

_RESTORABLE_LIST_FIELDS = (
    "favorite_games",
    "custom_themes",
    "blocked_nids",
    "bootstrap_peers",
    "saved_networks",
    "dht_routers",
    "dht_servers",
    "turn_servers",
    "my_servers",
    "servers",
)


def _derive_backup_key(password: str, salt: bytes, n: int = SCRYPT_N, r: int = SCRYPT_R, p: int = SCRYPT_P) -> bytes:
    if not str(password or ""):
        raise ValueError("Password is required")
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(password.encode("utf-8"))


def build_backup_payload(account: Account, contacts: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Build a structured JSON-serializable backup payload from an Account."""
    profile: Dict[str, Any] = {
        "name": account.name,
        "nid": account.nid,
        "snpid": account.snpid,
        "color": account.color,
        "n_font": account.n_font,
        "m_font": account.m_font,
        "custom_theme": dict(account.custom_theme) if isinstance(account.custom_theme, dict) else None,
        "active_networks": list(account.active_networks) if isinstance(account.active_networks, list) else None,
    }
    for key in _RESTORABLE_STR_FIELDS:
        profile[key] = str(getattr(account, key, "") or "")
    for key in _RESTORABLE_BOOL_FIELDS:
        profile[key] = bool(getattr(account, key, False))
    for key in _RESTORABLE_LIST_FIELDS:
        val = getattr(account, key, None)
        profile[key] = list(val) if isinstance(val, list) else []

    clean_contacts: List[Dict[str, Any]] = []
    for row in contacts or []:
        if not isinstance(row, dict):
            continue
        clean_contacts.append(
            {
                "id": str(row.get("id") or ""),
                "display_name": str(row.get("display_name") or ""),
                "mode": str(row.get("mode") or "enet"),
                "nid": str(row.get("nid") or ""),
                "linklocal": str(row.get("linklocal") or ""),
                "color": str(row.get("color") or "#00FF41"),
            }
        )

    return {
        "format": "fibackup",
        "version": 1,
        "app_version": APP_VERSION,
        "created_at": time.time(),
        "account": profile,
        "contacts": clean_contacts,
    }


def create_backup(path: Path, payload: Dict[str, Any], password: str) -> Path:
    """Encrypt ``payload`` with ``password`` (scrypt + AES-256-GCM) to ``path``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    salt = os.urandom(16)
    n, r, p = SCRYPT_N, SCRYPT_R, SCRYPT_P
    key = _derive_backup_key(password, salt, n=n, r=r, p=p)
    header = BACKUP_MAGIC + struct.pack(">IBB", n, r, p) + salt
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    blob = aes_encrypt(key, raw, aad=_BACKUP_AAD + header)
    target.write_bytes(header + blob)
    return target


def read_backup_json(path: Path, password: str) -> Dict[str, Any]:
    """Decrypt and parse a ``.fibackup`` file into its JSON dictionary."""
    data = Path(path).read_bytes()
    header_len = len(BACKUP_MAGIC) + 6 + 16
    if len(data) < header_len + 28 or not data.startswith(BACKUP_MAGIC):
        raise ValueError("Invalid .fibackup file")
    n, r, p = struct.unpack(">IBB", data[len(BACKUP_MAGIC) : len(BACKUP_MAGIC) + 6])
    salt = data[len(BACKUP_MAGIC) + 6 : header_len]
    header = data[:header_len]
    key = _derive_backup_key(password, salt, n=n, r=r, p=p)
    try:
        plaintext = aes_decrypt(key, data[header_len:], aad=_BACKUP_AAD + header)
        parsed = json.loads(plaintext.decode("utf-8"))
    except Exception as exc:
        raise ValueError("Wrong backup password or corrupted file") from exc
    if not isinstance(parsed, dict) or parsed.get("format") != "fibackup":
        raise ValueError("Unsupported backup payload")
    return parsed


def restore_backup(
    account: Account,
    payload: Dict[str, Any],
    password: str,
    *,
    persist: bool = True,
) -> Account:
    """Apply settings, custom themes, blocked contacts, and mutable profile from backup."""
    src = payload.get("account")
    if not isinstance(src, dict):
        raise ValueError("Backup contains no account section")

    for key in _RESTORABLE_STR_FIELDS:
        if key in src and src[key] is not None:
            setattr(account, key, str(src[key]))
    for key in _RESTORABLE_BOOL_FIELDS:
        if key in src:
            setattr(account, key, bool(src[key]))
    for key in _RESTORABLE_LIST_FIELDS:
        if key in src and isinstance(src[key], list):
            setattr(account, key, list(src[key]))
    if "custom_theme" in src:
        ct = src.get("custom_theme")
        account.custom_theme = dict(ct) if isinstance(ct, dict) else None
    if "active_networks" in src:
        an = src.get("active_networks")
        account.active_networks = list(an) if isinstance(an, list) else None

    if persist:
        save_account(account, password)
    return account
