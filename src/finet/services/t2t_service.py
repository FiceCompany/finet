"""Fi.t2t service — 1-on-1 messaging over the network thread."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import shutil
import tempfile
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from finet.core import transport_crypto as tcrypto
from finet.core.account import (
    EMPTY_CLEARS_PROFILE_FIELDS,
    Account,
    account_downloads_dir,
    ecdh_canonical,
)
from finet.core.e2ee import decrypt_json, encrypt_json, public_key_b64
from finet.core.config import (
    DATA_DIR,
    FILE_CHUNK_SIZE,
    T2T_ENET_MAX_FILE,
    T2T_ENET_MAX_PHOTO,
    T2T_LOCAL_MAX_FILE,
    T2T_LOCAL_MAX_PHOTO,
)
from finet.network.protocols import t2t as t2t_proto
from finet.storage.files import ensure_dirs, incoming_part_path, safe_filename, unique_path

logger = logging.getLogger("finet.t2t")


class MissingKeyError(ValueError):
    """The recipient's encryption key is not known yet."""


class T2TService:
    MAX_QUEUED_PER_TARGET = 200

    MAX_CLOCK_SKEW = 300.0
    OFFLINE_TTL = 72.0 * 3600.0

    REPLAY_TTL = 600.0
    REPLAY_MAX = 4096

    CALL_ACTIONS = frozenset({"call_offer", "call_answer", "call_ice", "call_hangup", "call_state"})

    MAX_REPLY_ID = 64
    MAX_REPLY_TEXT = 300
    MAX_REPLY_NAME = 48

    def __init__(
        self,
        account: Account,
        network_submit,
        db,
        private_material: bytes | None = None,
        key_pins_path: Path | None = None,
        replay_ttl: float | None = None,
        sign_pin_lookup: Optional[Callable[[str], str]] = None,
    ):
        self.account = account
        self.submit = network_submit
        self.db = db
        self.private_material = private_material
        self._sign_pin_lookup = sign_pin_lookup
        if self.private_material and not self.account.ecdh_pub:
            self.account.ecdh_pub = public_key_b64(self.private_material)
        self._incoming_files: Dict[str, Dict[str, Any]] = {}
        self._profiles_by_nid: Dict[str, Dict[str, Any]] = {}
        self._profiles_by_linklocal: Dict[str, Dict[str, Any]] = {}
        self._outbox: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self._key_pins_path = (
            Path(key_pins_path) if key_pins_path is not None else self._default_key_pins_path()
        )
        self._key_pins: Dict[str, Dict[str, str]] = self._load_key_pins()
        self._replay: "OrderedDict[str, float]" = OrderedDict()
        self._replay_ttl = float(replay_ttl if replay_ttl is not None else self.REPLAY_TTL)
        self._cancelled_uploads: set[str] = set()
        self._paused_uploads: set[str] = set()
        self._blocked_notice_sent: Dict[str, float] = {}
        self._typing_last_sent: Dict[Tuple[str, str], float] = {}

    def _default_key_pins_path(self) -> Optional[Path]:
        nid = str(getattr(self.account, "nid", "") or "").strip()
        safe = "".join(ch for ch in nid if ch.isalnum())[:64]
        if not safe:
            return None
        return DATA_DIR / "t2t_keys" / f"{safe}.json"

    def _load_key_pins(self) -> Dict[str, Dict[str, str]]:
        result: Dict[str, Dict[str, str]] = {"nid": {}, "linklocal": {}}
        if not self._key_pins_path:
            return result
        try:
            data = json.loads(self._key_pins_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return result
        if not isinstance(data, dict):
            return result
        for bucket in ("nid", "linklocal"):
            row = data.get(bucket)
            if not isinstance(row, dict):
                continue
            for key, value in list(row.items())[:10000]:
                if (
                    isinstance(key, str) and key
                    and isinstance(value, str) and 0 < len(value) <= 128
                ):
                    result[bucket][key] = value
        return result

    def _save_key_pins(self) -> None:
        if not self._key_pins_path:
            return
        try:
            self._key_pins_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(self._key_pins_path.parent), prefix=".t2t-keys-", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(self._key_pins, stream, ensure_ascii=True, separators=(",", ":"))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp_name, self._key_pins_path)
                try:
                    os.chmod(self._key_pins_path, 0o600)
                except OSError:
                    pass
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError as exc:
            logger.warning("Could not save t2t key pins: %s", exc)

    def _pin_key(self, nid: str, linklocal: str, public_key: str) -> None:
        """Record the first key seen for a person; never overwrite it."""
        if not public_key:
            return
        changed = False
        for bucket, key in (("nid", nid), ("linklocal", linklocal)):
            if not key:
                continue
            pins = self._key_pins[bucket]
            if key in pins:
                continue
            pins[key] = str(public_key)
            changed = True
        if changed:
            self._save_key_pins()

    @property
    def downloads_dir(self) -> Path:
        """Folder received files are saved to (Settings-overridable)."""
        return account_downloads_dir(self.account)

    def remember_profile(self, profile: Dict[str, Any]) -> None:
        """Fold what we learnt about a peer into what we already know.

        Merged, never replaced.  Several sources describe the same person and
        most of them carry no encryption key — a LAN announce, a contact typed
        in by hand, the stub a search creates.  Replacing the stored profile
        with one of those threw away the key, after which every message failed
        with "recipient encryption key is unavailable": the core of "t2t does
        not work".

        The first key seen for a person is pinned (trust on first use).  A
        key is accepted only with the identity signature that covers it, and
        when the transport already pinned a signing key for that nID the
        signature must come from that key; otherwise an impostor could name
        somebody else's nID and receive their messages.
        """
        if not profile:
            return
        nid = str(profile.get("nid") or "")
        linklocal = str(profile.get("linklocal") or "")
        pinned = self._pinned_key(nid, linklocal)
        offered = str(profile.get("ecdh_pub") or "")
        binding_ok = self._key_binding_ok(profile, nid)
        if offered and not binding_ok:
            profile = {
                k: v
                for k, v in profile.items()
                if k not in ("ecdh_pub", "ecdh_sig", "sign_pub")
            }
            offered = ""
        if pinned and offered and offered != pinned:
            logger.warning("Ignoring a changed encryption key for %s", (nid or linklocal)[:16])
        if not pinned and offered:
            self._pin_key(nid, linklocal, offered)
            pinned = offered
        for store, key in ((self._profiles_by_nid, nid), (self._profiles_by_linklocal, linklocal)):
            if not key:
                continue
            merged = dict(store.get(key) or {})
            for field_name, value in profile.items():
                if field_name in ("ecdh_pub", "ecdh_sig", "sign_pub"):
                    continue
                if field_name in ("avatar", "banner") or field_name in EMPTY_CLEARS_PROFILE_FIELDS:
                    merged[field_name] = value if value is not None else ""
                    continue
                if value in (None, ""):
                    continue
                merged[field_name] = value
            if pinned:
                merged["ecdh_pub"] = pinned
            if (
                offered and offered == pinned
                and profile.get("ecdh_sig") and profile.get("sign_pub")
            ):
                merged["ecdh_sig"] = str(profile["ecdh_sig"])
                merged["sign_pub"] = str(profile["sign_pub"])
            store[key] = merged

    def _key_binding_ok(self, profile: Dict[str, Any], nid: str) -> bool:
        """Does this profile's t2t key carry a valid identity signature?

        Profiles from builds that predate the binding carry no signature and
        keep the old trust-on-first-use behaviour, so an older client still
        works.  A profile that carries half a binding is malformed and its key
        is refused.
        """
        offered = str(profile.get("ecdh_pub") or "")
        sign_pub = str(profile.get("sign_pub") or "")
        signature = str(profile.get("ecdh_sig") or "")
        if not offered:
            return False
        if not nid:
            return True
        if not sign_pub and not signature:
            return True
        if not sign_pub or not signature:
            logger.warning("Ignoring a half-signed t2t key for %s", (nid or "?")[:16])
            return False
        if not tcrypto.verify_bytes(ecdh_canonical(nid, offered), signature, sign_pub):
            logger.warning("Ignoring a t2t key with a bad signature for %s", (nid or "?")[:16])
            return False
        if self._sign_pin_lookup:
            transport_pin = str(self._sign_pin_lookup(nid) or "")
            if transport_pin and transport_pin != sign_pub:
                logger.warning(
                    "Ignoring a t2t key signed by an unpinned identity for %s",
                    (nid or "?")[:16],
                )
                return False
        return True

    def _pinned_key(self, nid: str = "", linklocal: str = "") -> str:
        for store, key in ((self._profiles_by_nid, nid), (self._profiles_by_linklocal, linklocal)):
            if key:
                value = (store.get(key) or {}).get("ecdh_pub") or ""
                if value:
                    return str(value)
        for bucket, key in (("nid", nid), ("linklocal", linklocal)):
            if key:
                value = self._key_pins[bucket].get(key) or ""
                if value:
                    return value
        return ""

    def known_profile(self, mode: str, target: str) -> Dict[str, Any]:
        """Everything known about a peer (a copy), including a pinned key."""
        return dict(self._remote_profile(mode, target))

    def _remote_profile(self, mode: str, target: str) -> Dict[str, Any]:
        if mode == "locals":
            return self._profiles_by_linklocal.get(target, {})
        return self._profiles_by_nid.get(target, {})

    def _e2ee_context(self, mode: str, target: str) -> str:
        local = self.account.linklocal if mode == "locals" else self.account.nid
        local = local or self.account.nid or self.account.linklocal
        pair = ":".join(sorted([local, target or "unknown"]))
        return f"finet.t2t.v1:{mode}:{pair}"

    def _packet_aad(self, action: str, payload: Dict[str, Any], from_pub: str) -> bytes:
        """Canonical description of the fields a relay can see and might alter.

        Both ends build this from the *same* cleartext routing metadata, so
        changing the action, the sender identity, a message/file/call id, the
        timestamp or the destination makes AES-GCM authentication fail.
        """
        sender = payload.get("sender") or {}
        meta = {
            "action": str(action or ""),
            "from_pub": str(from_pub or ""),
            "nid": str(sender.get("nid") or ""),
            "linklocal": str(sender.get("linklocal") or ""),
            "id": str(payload.get("id") or ""),
            "file_id": str(payload.get("file_id") or ""),
            "offset": payload.get("offset") if type(payload.get("offset")) is int else None,
            "call_id": str(payload.get("call_id") or ""),
            "to_nid": str(payload.get("to_nid") or ""),
            "to_linklocal": str(payload.get("to_linklocal") or ""),
            "transport": str(payload.get("transport") or ""),
            "ts": payload.get("ts") if isinstance(payload.get("ts"), (int, float)) else None,
        }
        return json.dumps(
            meta, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")

    def _target_public_key(self, mode: str, target: str) -> str:
        remote = self._remote_profile(mode, target)
        nid = str(remote.get("nid") or ("" if mode == "locals" else target))
        linklocal = str(remote.get("linklocal") or (target if mode == "locals" else ""))
        return (
            self._pinned_key(nid, linklocal)
            or str(remote.get("ecdh_pub") or "")
            or str(remote.get("peer_ecdh_pub") or "")
        )

    def protect_packet(self, pkt: Dict[str, Any], mode: str, target: str) -> Dict[str, Any]:
        pkt = self._stamp_target(pkt, mode, target)
        self._require_e2ee_key(mode, target)
        remote_pub = self._target_public_key(mode, target)
        clear_payload = dict(pkt.get("payload") or {})
        action = str(pkt.get("action") or "")
        routing = {
            "id": clear_payload.get("id"),
            "file_id": clear_payload.get("file_id"),
            "offset": clear_payload.get("offset"),
            "call_id": clear_payload.get("call_id"),
            "sender": clear_payload.get("sender") or self.account.public_profile(),
            "transport": mode,
            "to_nid": clear_payload.get("to_nid", ""),
            "to_linklocal": clear_payload.get("to_linklocal", ""),
            "ts": clear_payload.get("ts"),
        }
        encrypted = encrypt_json(
            self.private_material,
            self.account.ecdh_pub,
            remote_pub,
            clear_payload,
            self._e2ee_context(mode, target),
            aad=self._packet_aad(action, clear_payload, self.account.ecdh_pub),
        )
        pkt["payload"] = {k: v for k, v in routing.items() if v not in (None, "")}
        pkt["payload"]["e2ee"] = encrypted
        pkt["payload"]["e2ee_status"] = "encrypted"
        return pkt

    def seal_call_signal(self, pkt: Dict[str, Any], mode: str, target: str) -> Dict[str, Any]:
        """Seal call signalling when the peer's key is known, else leave it clear.

        A first-contact call has no key yet; the payload itself carries the
        sender profile, which is how the key gets exchanged.  Once a key is
        pinned, ``handle_packet`` refuses cleartext call signalling, so the two
        sides of a known contact cannot have their calls forged by a relay.
        """
        if not target:
            return pkt
        pkt = self._stamp_target(pkt, mode, target)
        if self.has_key(mode, target):
            return self.protect_packet(pkt, mode, target)
        return pkt

    def _require_e2ee_key(self, mode: str, target: str) -> None:
        if not self.has_key(mode, target):
            raise MissingKeyError("e2ee_no_recipient_key")

    def can_encrypt(self) -> bool:
        """Whether our own key material is available at all."""
        return bool(self.private_material and self.account.ecdh_pub)

    def has_key(self, mode: str, target: str) -> bool:
        return bool(self.can_encrypt() and self._target_public_key(mode, target))

    # ── outbox: messages written before the key arrived ─────────────────────
    def queue_text(self, mode: str, target: str, text: str, reply_to: Optional[Dict[str, Any]] = None) -> str:
        """Hold a message until the recipient's key is known; returns its id."""
        entry: Dict[str, Any] = {"id": str(uuid.uuid4()), "text": text, "ts": time.time()}
        if reply_to:
            entry["reply_to"] = reply_to
        queue = self._outbox.setdefault((mode, target), [])
        queue.append(entry)
        del queue[:-self.MAX_QUEUED_PER_TARGET]
        return entry["id"]

    def pending_targets(self) -> List[Tuple[str, str]]:
        return [key for key, queue in self._outbox.items() if queue]

    def pending_count(self, mode: str, target: str) -> int:
        return len(self._outbox.get((mode, target)) or [])

    def flush(self, mode: str, target: str) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
        """Send what was waiting for this recipient, now that the key is here.

        Returns ``(entry, packet)`` pairs, in the order the messages were
        written, keeping each message's id so the history stays one entry per
        message.
        """
        if not self.has_key(mode, target):
            return []
        queued = self._outbox.pop((mode, target), [])
        sent = []
        for entry in queued:
            try:
                sent.append(
                    (
                        entry,
                        self.send_text(
                            mode, target, entry["text"], msg_id=entry["id"],
                            reply_to=entry.get("reply_to"),
                        ),
                    )
                )
            except Exception as exc:  # noqa: BLE001 - keep the rest of the queue moving
                logger.warning("Queued t2t message to %s could not be sent: %s", target[:16], exc)
        return sent

    def request_key(self, mode: str, target: str) -> None:
        """Send our profile (with our key) and ask the peer to answer with theirs."""
        if not target:
            return
        presence = t2t_proto.make_presence(self.account.public_profile(include_media=True))
        presence["payload"]["transport"] = mode
        if mode == "locals":
            presence["payload"]["to_linklocal"] = target
            self.submit({"op": "send_linklocal", "linklocal": target, "packet": presence})
        else:
            presence["payload"]["to_nid"] = target
            self.submit({"op": "send_nid", "nid": target, "packet": presence})

    def answer_presence(self, mode: str, sender: Dict[str, Any]) -> None:
        """Answer a key-exchange hello once, marked as a reply (never answered)."""
        target = sender.get("linklocal") if mode == "locals" else sender.get("nid")
        if not target:
            return
        presence = t2t_proto.make_presence(
            self.account.public_profile(include_media=True), reply=True
        )
        presence["payload"]["transport"] = mode
        if mode == "locals":
            presence["payload"]["to_linklocal"] = target
            self.submit({"op": "send_linklocal", "linklocal": target, "packet": presence})
        else:
            presence["payload"]["to_nid"] = target
            self.submit({"op": "send_nid", "nid": target, "packet": presence})

    def _encrypted_failure(self, payload: Dict[str, Any], reason: str, text: str) -> Dict[str, Any]:
        """Return a content-free stand-in for an undecryptable packet.

        Only routing metadata is preserved.  Copying the plaintext fields
        through would let a sender attach a valid-looking ``e2ee`` blob to a
        forged ``data_b64``/``text`` and have the unverified content accepted.
        """
        return {
            "id": payload.get("id"),
            "ts": payload.get("ts"),
            "transport": payload.get("transport", "enet"),
            "sender": payload.get("sender") or {},
            "to_nid": payload.get("to_nid", ""),
            "to_linklocal": payload.get("to_linklocal", ""),
            "text": text,
            "e2ee_error": reason,
            "e2ee_status": "unverified",
        }

    def _replay_seen(self, token: str) -> bool:
        """Remember a packet id/nonce; ``True`` if it was already delivered."""
        now = time.monotonic()
        cutoff = now - self._replay_ttl
        while self._replay:
            _old_token, seen_at = next(iter(self._replay.items()))
            if len(self._replay) < self.REPLAY_MAX and seen_at >= cutoff:
                break
            self._replay.popitem(last=False)
        if token in self._replay:
            return True
        self._replay[token] = now
        return False

    @staticmethod
    def _replay_token(action: str, from_pub: str, nonce: str) -> str:
        return hashlib.sha256(
            f"{action}|{from_pub}|{nonce}".encode("utf-8", "ignore")
        ).hexdigest()

    @staticmethod
    def _call_replay_token(action: str, payload: Dict[str, Any]) -> str:
        sender = payload.get("sender") or {}
        stamp = "|".join(
            (
                str(action or ""),
                str(sender.get("nid") or ""),
                str(sender.get("linklocal") or ""),
                str(payload.get("call_id") or ""),
                repr(payload.get("ts")),
                str(payload.get("sdp") or ""),
                str(payload.get("candidate") or ""),
            )
        )
        return hashlib.sha256(stamp.encode("utf-8", "ignore")).hexdigest()

    def _timestamp_ok(
        self,
        payload: Dict[str, Any],
        require: bool = False,
        max_skew: Optional[float] = None,
    ) -> bool:
        ts = payload.get("ts")
        if ts is None:
            return not require
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            return False
        limit = float(
            max_skew
            if max_skew is not None
            else (self.OFFLINE_TTL if payload.get("offline_stored") else self.MAX_CLOCK_SKEW)
        )
        return abs(time.time() - float(ts)) <= limit

    @staticmethod
    def safety_number(own_pub: str, peer_pub: str) -> Tuple[str, str]:
        """Return (formatted_60_digits, hex_fingerprint) symmetric across both peers."""
        a, b = sorted([str(own_pub or "").strip(), str(peer_pub or "").strip()])
        if not a or not b:
            return ("", "")
        digest = hashlib.sha512(f"finet-e2ee-safety-v1|{a}|{b}".encode("utf-8")).digest()
        for _ in range(64):
            digest = hashlib.sha512(digest + a.encode("utf-8") + b.encode("utf-8")).digest()
        groups = [
            f"{int.from_bytes(digest[i * 5 : i * 5 + 5], 'big') % 100000:05d}"
            for i in range(12)
        ]
        hex_fp = hashlib.sha256(digest).hexdigest()[:32].upper()
        return (" ".join(groups), hex_fp)

    def _decrypt_payload(self, payload: Dict[str, Any], action: str = "") -> Dict[str, Any]:
        e2ee = payload.get("e2ee")
        if not e2ee:
            return payload
        sender = payload.get("sender") or {}
        transport = payload.get("transport", "enet")
        target = sender.get("linklocal") if transport == "locals" else sender.get("nid")
        claimed = str(e2ee.get("from_pub") or sender.get("ecdh_pub") or "")
        pinned = self._pinned_key(sender.get("nid") or "", sender.get("linklocal") or "")
        if pinned and claimed and claimed != pinned:
            return self._encrypted_failure(payload, "key-mismatch", "e2ee_fail_mismatch")
        remote_pub = pinned or claimed
        if not self.private_material or not remote_pub or not target:
            return self._encrypted_failure(payload, "missing-key", "e2ee_fail_no_key")
        try:
            clear = decrypt_json(
                self.private_material,
                remote_pub,
                e2ee,
                self._e2ee_context(transport, target),
                aad=self._packet_aad(action, payload, claimed),
            )
        except Exception:
            return self._encrypted_failure(payload, "decrypt-failed", "e2ee_fail_decrypt")

        inner_sender = clear.get("sender")
        if not isinstance(inner_sender, dict):
            return self._encrypted_failure(payload, "identity-mismatch", "e2ee_fail_sender")
        for field_name in ("nid", "linklocal"):
            outer_value = str(sender.get(field_name) or "")
            inner_value = str(inner_sender.get(field_name) or "")
            if outer_value and inner_value and outer_value != inner_value:
                return self._encrypted_failure(payload, "identity-mismatch", "e2ee_fail_sender")
        inner_pub = str(inner_sender.get("ecdh_pub") or "")
        if inner_pub and claimed and inner_pub != claimed:
            return self._encrypted_failure(payload, "identity-mismatch", "e2ee_fail_sender")

        nonce = str(e2ee.get("nonce") or "")
        if not nonce or self._replay_seen(self._replay_token(action, remote_pub, nonce)):
            return self._encrypted_failure(payload, "replay", "e2ee_fail_replay")
        skew = self.OFFLINE_TTL if (payload.get("offline_stored") and action == "msg") else None
        if not self._timestamp_ok(clear, require=True, max_skew=skew):
            return self._encrypted_failure(payload, "stale", "e2ee_fail_expired")

        clear.setdefault("sender", inner_sender)
        clear.setdefault("transport", payload.get("transport", "enet"))
        clear.setdefault("to_nid", payload.get("to_nid", ""))
        clear.setdefault("to_linklocal", payload.get("to_linklocal", ""))
        if payload.get("offline_stored"):
            clear["offline_stored"] = True
        clear["e2ee_status"] = "encrypted"
        return clear

    def contact_id(self, mode: str, nid: str = "", linklocal: str = "") -> str:
        if mode == "locals":
            return f"local:{linklocal}"
        return f"enet:{nid}"

    async def ensure_contact(self, mode: str, profile: Dict[str, Any], peer_id: str = "") -> str:
        cid = self.contact_id(mode, profile.get("nid", ""), profile.get("linklocal", ""))
        await self.db.upsert_contact(
            {
                "id": cid,
                "mode": mode,
                "display_name": profile.get("name", ""),
                "color": profile.get("color", "#00FF41"),
                "n_font": profile.get("n_font", "Verdana"),
                "m_font": profile.get("m_font", "Consolas"),
                "nid": profile.get("nid", ""),
                "linklocal": profile.get("linklocal", ""),
                "peer_id": peer_id,
                "profile_json": profile,
            }
        )
        return cid

    def _stamp_target(self, pkt: Dict[str, Any], mode: str, target: str) -> Dict[str, Any]:
        pkt["payload"]["transport"] = mode
        if mode == "locals":
            pkt["payload"]["to_linklocal"] = target
        else:
            pkt["payload"]["to_nid"] = target
        return pkt

    def reply_ref(self, msg_id: str, name: str, text: str) -> Dict[str, Any]:
        """A quote of one of our own messages, sized to travel with a reply."""
        return {
            "id": str(msg_id or "")[: self.MAX_REPLY_ID],
            "name": str(name or "peer")[: self.MAX_REPLY_NAME],
            "text": " ".join(str(text or "").split())[: self.MAX_REPLY_TEXT],
        }

    @classmethod
    def clean_reply(cls, value: Any) -> Optional[Dict[str, Any]]:
        """A peer-supplied quote, checked before anything of it is shown.

        The quoted line is drawn above a message, so an unbounded or malformed
        one would be a way to stuff the transcript: the id and the lengths are
        cut to what we ourselves would ever send.
        """
        if not isinstance(value, dict):
            return None
        msg_id = str(value.get("id") or "")[: cls.MAX_REPLY_ID]
        if not msg_id:
            return None
        return {
            "id": msg_id,
            "name": str(value.get("name") or "peer")[: cls.MAX_REPLY_NAME],
            "text": " ".join(str(value.get("text") or "").split())[: cls.MAX_REPLY_TEXT],
        }

    def send_text(
        self,
        mode: str,
        target: str,
        text: str,
        msg_id: str = "",
        reply_to: Optional[Dict[str, Any]] = None,
        silent: bool = False,
    ) -> Dict[str, Any]:
        profile = self.account.public_profile()
        pkt = self.protect_packet(
            t2t_proto.make_msg(
                text, profile, msg_id=msg_id, reply_to=reply_to, silent=bool(silent)
            ),
            mode,
            target,
        )
        payload = pkt.get("payload") or {}
        cid = self.contact_id(mode, target if mode != "locals" else "", target if mode == "locals" else "")
        outbox_meta: Dict[str, Any] = {}
        if reply_to:
            outbox_meta["reply_to"] = reply_to
        if silent:
            outbox_meta["silent"] = True
        # The persistent outbox is written in the same lane as the send, so a fast "sent" update can never race ahead...
        outbox = {
            "msg_id": str(payload.get("id") or ""),
            "contact_id": cid,
            "mode": mode,
            "target": target,
            "body": text,
            "kind": "text",
            "meta": outbox_meta,
            "ts": payload.get("ts"),
        }
        if mode == "locals":
            self.submit(
                {"op": "send_linklocal", "linklocal": target, "packet": pkt, "outbox": outbox}
            )
        else:
            self.submit({"op": "send_nid", "nid": target, "packet": pkt, "outbox": outbox})
        return pkt

    def send_receipt(self, mode: str, target: str, msg_id: str, state: str) -> Dict[str, Any] | None:
        """Acknowledge a received message (delivered / read).

        A receipt is user content about a private message, so it travels in the
        same E2EE envelope.  Without a key nothing is sent: an unencrypted
        receipt would let a relay invent delivery or read states.
        """
        if not msg_id or not target or not self.has_key(mode, target):
            return None
        pkt = self.protect_packet(
            t2t_proto.make_receipt(msg_id, state, self.account.public_profile(), transport=mode),
            mode,
            target,
        )
        if mode == "locals":
            self.submit({"op": "send_linklocal", "linklocal": target, "packet": pkt})
        else:
            self.submit({"op": "send_nid", "nid": target, "packet": pkt})
        return pkt

    def send_file(
        self,
        mode: str,
        target: str,
        path: Path,
        is_photo: bool = False,
        is_video: bool = False,
        is_audio: bool = False,
        audio_title: str = "",
        duration: float = 0.0,
        is_voice: bool = False,
        file_id: Optional[str] = None,
        start_offset: int = 0,
        file_sha256: str = "",
    ) -> Optional[str]:
        if not path.is_file():
            raise ValueError("file_missing")
        size = path.stat().st_size
        max_photo = T2T_LOCAL_MAX_PHOTO if mode == "locals" else T2T_ENET_MAX_PHOTO
        max_file = T2T_LOCAL_MAX_FILE if mode == "locals" else T2T_ENET_MAX_FILE
        if is_photo and size > max_photo:
            raise ValueError("attach_limit")
        if not is_photo and size > max_file:
            raise ValueError("attach_limit")
        self._require_e2ee_key(mode, target)
        fid = str(file_id or uuid.uuid4())
        self._paused_uploads.discard(fid)
        profile = self.account.public_profile()
        resolved_sha = str(file_sha256 or "").strip()

        def make_packet(offset: int, part: bytes, sha_hint: str = "") -> Dict[str, Any]:
            pkt = t2t_proto.make_file_chunk(
                fid,
                path.name,
                offset,
                base64.b64encode(part).decode("ascii"),
                size,
                is_photo,
                profile,
                is_video=bool(is_video),
                is_audio=bool(is_audio),
                audio_title=audio_title,
                duration=duration,
                is_voice=bool(is_voice),
                file_sha256=sha_hint or resolved_sha,
            )
            pkt["payload"]["chunk_sha256"] = hashlib.sha256(part).hexdigest()
            return self.protect_packet(pkt, mode, target)

        cid = self.contact_id(
            mode,
            target if mode != "locals" else "",
            target if mode == "locals" else "",
        )
        kind_name = "photo" if is_photo else ("video" if is_video else ("audio" if is_audio else "file"))
        outbox_entry = {
            "msg_id": fid,
            "contact_id": cid,
            "mode": mode,
            "target": target,
            "body": path.name,
            "kind": kind_name,
            "meta": {
                "name": path.name,
                "size": size,
                "local_path": str(path),
                "is_photo": bool(is_photo),
                "is_video": bool(is_video),
                "is_audio": bool(is_audio),
                "audio_title": audio_title,
                "duration": float(duration or 0.0),
                "is_voice": bool(is_voice),
            },
            "ts": time.time(),
        }
        self.submit(
            {
                "op": "stream_t2t_file",
                "path": str(path),
                "name": path.name,
                "size": size,
                "contact_id": cid,
                "file_id": fid,
                "start_offset": max(0, int(start_offset or 0)),
                "file_sha256": resolved_sha,
                "chunk_size": FILE_CHUNK_SIZE,
                "mode": mode,
                "target": target,
                "outbox": outbox_entry,
                "packet_factory": make_packet,
                "is_cancelled": lambda f=fid: f in self._cancelled_uploads,
                "is_paused": lambda f=fid: f in self._paused_uploads,
            }
        )
        return fid

    def pause_upload(self, file_id: str) -> None:
        fid = str(file_id or "").strip()
        if fid:
            self._paused_uploads.add(fid)

    def resume_upload(self, file_id: str) -> None:
        fid = str(file_id or "").strip()
        if fid:
            self._paused_uploads.discard(fid)

    def send_typing(self, mode: str, target: str, active: bool = True) -> Optional[Dict[str, Any]]:
        if not target or not self.has_key(mode, target):
            return None
        now = time.monotonic()
        if active and now - self._typing_last_sent.get((mode, target), 0.0) < 2.2:
            return None
        self._typing_last_sent[(mode, target)] = now if active else 0.0
        pkt = self.protect_packet(
            t2t_proto.make_typing(self.account.public_profile(), active=bool(active), transport=mode),
            mode,
            target,
        )
        if mode == "locals":
            self.submit({"op": "send_linklocal", "linklocal": target, "packet": pkt})
        else:
            self.submit({"op": "send_nid", "nid": target, "packet": pkt})
        return pkt

    def send_delete_msg(self, mode: str, target: str, msg_id: str) -> Optional[Dict[str, Any]]:
        if not target or not msg_id or not self.has_key(mode, target):
            return None
        pkt = self.protect_packet(
            t2t_proto.make_delete_msg(msg_id, self.account.public_profile(), transport=mode),
            mode,
            target,
        )
        if mode == "locals":
            self.submit({"op": "send_linklocal", "linklocal": target, "packet": pkt})
        else:
            self.submit({"op": "send_nid", "nid": target, "packet": pkt})
        return pkt

    def send_edit_msg(self, mode: str, target: str, msg_id: str, text: str) -> Optional[Dict[str, Any]]:
        cleaned = str(text or "").strip()
        if not target or not msg_id or not cleaned or not self.has_key(mode, target):
            return None
        pkt = self.protect_packet(
            t2t_proto.make_edit_msg(msg_id, cleaned, self.account.public_profile(), transport=mode),
            mode,
            target,
        )
        if mode == "locals":
            self.submit({"op": "send_linklocal", "linklocal": target, "packet": pkt})
        else:
            self.submit({"op": "send_nid", "nid": target, "packet": pkt})
        return pkt

    def cancel_file_upload(self, mode: str, target: str, file_id: str) -> Optional[Dict[str, Any]]:
        fid = str(file_id or "").strip()
        if not fid:
            return None
        self._cancelled_uploads.add(fid)
        if not target or not self.has_key(mode, target):
            return None
        pkt = self.protect_packet(
            t2t_proto.make_file_cancel(fid, self.account.public_profile(), transport=mode),
            mode,
            target,
        )
        if mode == "locals":
            self.submit({"op": "send_linklocal", "linklocal": target, "packet": pkt})
        else:
            self.submit({"op": "send_nid", "nid": target, "packet": pkt})
        return pkt

    def send_blocked_notice(self, mode: str, target: str) -> Optional[Dict[str, Any]]:
        if not target or not self.has_key(mode, target):
            return None
        pkt = self.protect_packet(
            t2t_proto.make_blocked_notice(self.account.public_profile(), transport=mode),
            mode,
            target,
        )
        if mode == "locals":
            self.submit({"op": "send_linklocal", "linklocal": target, "packet": pkt})
        else:
            self.submit({"op": "send_nid", "nid": target, "packet": pkt})
        return pkt

    def send_reaction(
        self,
        mode: str,
        target: str,
        msg_id: str,
        emoji: str,
    ) -> Optional[Dict[str, Any]]:
        """Send a sealed reaction for one message, if the peer's key is known."""
        if not target or not msg_id or not self.has_key(mode, target):
            return None
        pkt = self.protect_packet(
            t2t_proto.make_reaction(
                msg_id,
                emoji,
                self.account.public_profile(),
                transport=mode,
            ),
            mode,
            target,
        )
        if mode == "locals":
            self.submit({"op": "send_linklocal", "linklocal": target, "packet": pkt})
        else:
            self.submit({"op": "send_nid", "nid": target, "packet": pkt})
        return pkt

    def send_pin(
        self,
        mode: str,
        target: str,
        msg_id: str,
        text: str,
        sender_name: str,
        pinned: bool = True,
    ) -> Optional[Dict[str, Any]]:
        if not target or not self.has_key(mode, target):
            return None
        pkt = self.protect_packet(
            t2t_proto.make_pin_msg(
                msg_id,
                text,
                sender_name,
                pinned,
                self.account.public_profile(),
                transport=mode,
            ),
            mode,
            target,
        )
        if mode == "locals":
            self.submit({"op": "send_linklocal", "linklocal": target, "packet": pkt})
        else:
            self.submit({"op": "send_nid", "nid": target, "packet": pkt})
        return pkt

    ENCRYPTED_ACTIONS = frozenset(
        {
            "msg",
            "file_chunk",
            "receipt",
            "pin_msg",
            "reaction",
            "typing",
            "delete_msg",
            "edit_msg",
            "file_cancel",
            "blocked_notice",
        }
    )

    MAX_INCOMING_TRANSFERS = 32

    MAX_INCOMING_BYTES = max(T2T_LOCAL_MAX_FILE, T2T_ENET_MAX_FILE)

    MAX_TRANSFERS_PER_SENDER = 4

    DISK_RESERVE_BYTES = 512 * 1024 * 1024

    def handle_packet(self, peer_id: str, packet: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if packet.get("protocol") != "/finet/t2t/1.0.0":
            return None
        action = packet.get("action")
        raw_payload = packet.get("payload") or {}
        if action in self.ENCRYPTED_ACTIONS and not raw_payload.get("e2ee"):
            logger.warning("Dropped unencrypted t2t %s from %s", action, peer_id)
            return None
        if action in self.CALL_ACTIONS and not raw_payload.get("e2ee"):
            claimed = raw_payload.get("sender") or {}
            known = self._pinned_key(claimed.get("nid") or "", claimed.get("linklocal") or "")
            if known:
                logger.warning("Dropped unencrypted t2t %s from a known peer", action)
                return None
        payload = self._decrypt_payload(raw_payload, action)
        if action in self.ENCRYPTED_ACTIONS and payload.get("e2ee_status") != "encrypted":
            logger.warning("Dropped undecryptable t2t %s from %s", action, peer_id)
            return None
        if action in self.CALL_ACTIONS:
            if raw_payload.get("e2ee"):
                if payload.get("e2ee_status") != "encrypted":
                    logger.warning("Dropped undecryptable t2t %s from %s", action, peer_id)
                    return None
            else:
                if not self._timestamp_ok(payload):
                    return None
                if self._replay_seen(self._call_replay_token(action, payload)):
                    logger.warning("Dropped replayed t2t %s from %s", action, peer_id)
                    return None
        sender = payload.get("sender") or {}
        sender_nid = str(sender.get("nid") or "").strip()
        blocked = set(str(x).strip() for x in (getattr(self.account, "blocked_nids", None) or []) if str(x).strip())
        if sender_nid and sender_nid in blocked and action not in ("blocked_notice", "presence"):
            if action in ("msg", "file_chunk", "call_offer"):
                now = time.monotonic()
                if now - self._blocked_notice_sent.get(sender_nid, 0.0) >= 4.0:
                    self._blocked_notice_sent[sender_nid] = now
                    tr = payload.get("transport", "enet")
                    tgt = sender.get("linklocal") if tr == "locals" else sender_nid
                    try:
                        self.send_blocked_notice(tr, str(tgt or ""))
                    except Exception:
                        pass
            return None
        self.remember_profile(sender)
        if action == "msg":
            return {
                "kind": "msg",
                "payload": payload,
                "sender": sender,
                "peer_id": peer_id,
                "transport": payload.get("transport", "enet"),
                "silent": bool(payload.get("silent")),
            }
        if action == "file_chunk":
            return self._assemble_file(payload, peer_id)
        if action == "receipt":
            payload["state"] = (
                "read" if str(payload.get("state") or "") == "read" else "delivered"
            )
            return {
                "kind": "receipt",
                "payload": payload,
                "sender": sender,
                "peer_id": peer_id,
                "transport": payload.get("transport", "enet"),
            }
        if action == "pin_msg":
            return {
                "kind": "pin_msg",
                "payload": payload,
                "sender": sender,
                "peer_id": peer_id,
                "transport": payload.get("transport", "enet"),
            }
        if action == "reaction":
            if not str(payload.get("msg_id") or "") or not str(payload.get("emoji") or ""):
                return None
            return {
                "kind": "reaction",
                "payload": payload,
                "sender": sender,
                "peer_id": peer_id,
                "transport": payload.get("transport", "enet"),
            }
        if action == "typing":
            return {
                "kind": "typing",
                "active": bool(payload.get("active", True)),
                "payload": payload,
                "sender": sender,
                "peer_id": peer_id,
                "transport": payload.get("transport", "enet"),
            }
        if action == "delete_msg":
            mid = str(payload.get("msg_id") or "").strip()
            if not mid:
                return None
            return {
                "kind": "delete_msg",
                "msg_id": mid,
                "payload": payload,
                "sender": sender,
                "peer_id": peer_id,
                "transport": payload.get("transport", "enet"),
            }
        if action == "edit_msg":
            mid = str(payload.get("msg_id") or "").strip()
            new_text = str(payload.get("text") or "").strip()
            if not mid or not new_text:
                return None
            return {
                "kind": "edit_msg",
                "msg_id": mid,
                "text": new_text,
                "payload": payload,
                "sender": sender,
                "peer_id": peer_id,
                "transport": payload.get("transport", "enet"),
            }
        if action == "file_cancel":
            fid = str(payload.get("file_id") or "").strip()
            if not fid:
                return None
            owner = (
                str(sender.get("nid") or ""),
                str(sender.get("linklocal") or ""),
            )
            existing = self._incoming_files.get(fid)
            if existing is not None:
                if existing.get("owner") != owner:
                    return None
                self._incoming_files.pop(fid, None)
                try:
                    existing["part_path"].unlink(missing_ok=True)
                    side = existing.get("sidecar_path")
                    if side is not None:
                        side.unlink(missing_ok=True)
                except OSError:
                    pass
            return {
                "kind": "file_cancel",
                "file_id": fid,
                "payload": payload,
                "sender": sender,
                "peer_id": peer_id,
                "transport": payload.get("transport", "enet"),
            }
        if action == "file_resume_req":
            fid = str(payload.get("file_id") or "").strip()
            off = int(payload.get("offset") or 0)
            if not fid:
                return None
            return {
                "kind": "file_resume_req",
                "file_id": fid,
                "offset": max(0, off),
                "sender": sender,
                "peer_id": peer_id,
                "transport": payload.get("transport", "enet"),
            }
        if action == "blocked_notice":
            return {
                "kind": "blocked_notice",
                "payload": payload,
                "sender": sender,
                "peer_id": peer_id,
                "transport": payload.get("transport", "enet"),
            }
        if action in self.CALL_ACTIONS or action == "presence":
            return {"kind": action, "payload": payload, "sender": sender, "peer_id": peer_id}
        return None

    def _fail_file(
        self, fid: str, reason: str, sender: Optional[Dict] = None, transport: str = "enet"
    ) -> Dict[str, Any]:
        """Abandon a transfer and remove its scratch file.

        Leaving the entry behind made every later chunk the peer sent land in
        the same .part file, so a single bad chunk turned into a permanently
        broken download the user could never retry.
        """
        entry = self._incoming_files.pop(fid, None)
        if entry:
            try:
                entry["part_path"].unlink(missing_ok=True)
                side = entry.get("sidecar_path")
                if side is not None:
                    side.unlink(missing_ok=True)
            except OSError:
                pass
        return {
            "kind": "file_error",
            "file_id": fid,
            "reason": reason,
            "sender": sender or {},
            "transport": transport,
        }

    def _assemble_file(self, payload: Dict, peer_id: str) -> Optional[Dict[str, Any]]:
        now = time.monotonic()
        for old_id, old in list(self._incoming_files.items()):
            if now - old.get("updated", now) > 3600:
                try:
                    old["part_path"].unlink(missing_ok=True)
                except OSError:
                    pass
                self._incoming_files.pop(old_id, None)
        fid = payload.get("file_id")
        total = payload.get("total", 0)
        offset = payload.get("offset", -1)
        if not isinstance(fid, str) or not fid or not isinstance(total, int) or total < 0 or not isinstance(offset, int):
            return None

        def fail(reason: str) -> Dict[str, Any]:
            return self._fail_file(
                fid, reason, payload.get("sender") or {}, payload.get("transport", "enet")
            )

        claimed_sender = payload.get("sender") or {}
        owner = (
            str(claimed_sender.get("nid") or ""),
            str(claimed_sender.get("linklocal") or ""),
        )
        existing_entry = self._incoming_files.get(fid)
        if existing_entry is not None and existing_entry.get("owner") != owner:
            return None
        if total > self.MAX_INCOMING_BYTES:
            return fail("transfer exceeds size limit")
        local_mode = payload.get("transport", "enet") == "locals"
        if payload.get("is_photo"):
            mode_limit = T2T_LOCAL_MAX_PHOTO if local_mode else T2T_ENET_MAX_PHOTO
        else:
            mode_limit = T2T_LOCAL_MAX_FILE if local_mode else T2T_ENET_MAX_FILE
        if total > mode_limit:
            return fail("transfer exceeds size limit")
        try:
            data = base64.b64decode(payload.get("data_b64") or "", validate=True)
        except Exception:
            return fail("invalid chunk encoding")
        if offset < 0 or offset + len(data) > total or hashlib.sha256(data).hexdigest() != payload.get("chunk_sha256"):
            return fail("invalid chunk integrity")
        entry = self._incoming_files.get(fid)
        part_path = incoming_part_path(fid)
        sidecar_path = part_path.with_name(part_path.name + ".json")
        if entry is None and offset > 0 and sidecar_path.is_file() and part_path.is_file():
            try:
                stored = json.loads(sidecar_path.read_text(encoding="utf-8"))
                stored_owner = tuple(stored.get("owner") or ("", ""))
                if (
                    stored.get("fid") == fid
                    and int(stored.get("total") or -1) == total
                    and stored_owner == owner
                    and part_path.stat().st_size >= offset
                ):
                    with part_path.open("r+b") as handle:
                        handle.truncate(offset)
                    entry = self._incoming_files[fid] = {
                        "name": safe_filename(stored.get("name") or payload.get("name") or "file.bin"),
                        "total": total,
                        "expected": offset,
                        "part_path": part_path,
                        "sidecar_path": sidecar_path,
                        "file_sha256": str(payload.get("file_sha256") or stored.get("file_sha256") or ""),
                        "is_photo": bool(stored.get("is_photo")),
                        "is_video": bool(stored.get("is_video")),
                        "is_audio": bool(stored.get("is_audio")),
                        "audio_title": str(stored.get("audio_title") or ""),
                        "duration": float(stored.get("duration") or 0.0),
                        "is_voice": bool(stored.get("is_voice")),
                        "owner": owner,
                        "transport": payload.get("transport", stored.get("transport", "enet")),
                        "updated": time.monotonic(),
                    }
            except Exception:
                entry = None
        if entry is None:
            if offset != 0:
                return fail("missing or out-of-order chunk")
            if len(self._incoming_files) >= self.MAX_INCOMING_TRANSFERS:
                return fail("too many concurrent transfers")
            if sum(1 for e in self._incoming_files.values() if e.get("owner") == owner) >= self.MAX_TRANSFERS_PER_SENDER:
                return fail("too many concurrent transfers")
            ensure_dirs(self.downloads_dir)
            try:
                free = shutil.disk_usage(self.downloads_dir).free
            except OSError:
                free = None
            if free is not None and total + self.DISK_RESERVE_BYTES > free:
                return fail("not enough disk space")
            entry = self._incoming_files[fid] = {
                "name": safe_filename(payload.get("name") or "file.bin"), "total": total,
                "expected": 0, "part_path": part_path, "sidecar_path": sidecar_path,
                "file_sha256": str(payload.get("file_sha256") or ""),
                "is_photo": bool(payload.get("is_photo")),
                "is_video": bool(payload.get("is_video")),
                "is_audio": bool(payload.get("is_audio")),
                "audio_title": str(payload.get("audio_title") or ""),
                "duration": float(payload.get("duration") or 0.0),
                "is_voice": bool(payload.get("is_voice")),
                "owner": owner,
                "transport": payload.get("transport", "enet"), "updated": time.monotonic(),
            }
        if entry.get("owner") != owner:
            return None
        if payload.get("file_sha256") and not entry.get("file_sha256"):
            entry["file_sha256"] = str(payload.get("file_sha256") or "")
        if entry["total"] != total:
            return fail("conflicting transfer metadata")
        if offset < entry["expected"]:
            return {
                "kind": "file_progress",
                "file_id": fid,
                "name": entry["name"],
                "got": entry["expected"],
                "total": total,
                "sender": payload.get("sender") or {},
                "transport": entry.get("transport", "enet"),
            }
        if offset != entry["expected"]:
            return fail("missing or out-of-order chunk")
        mode = "wb" if offset == 0 else "ab"
        try:
            with entry["part_path"].open(mode) as stream:
                stream.write(data)
        except OSError as exc:
            return fail(str(exc))
        entry["expected"] += len(data)
        entry["updated"] = time.monotonic()
        if entry["expected"] < total:
            try:
                sidecar_path.write_text(
                    json.dumps(
                        {
                            "fid": fid,
                            "name": entry["name"],
                            "total": total,
                            "offset": entry["expected"],
                            "file_sha256": entry.get("file_sha256") or "",
                            "owner": list(owner),
                            "is_photo": entry["is_photo"],
                            "is_video": bool(entry.get("is_video")),
                            "is_audio": bool(entry.get("is_audio")),
                            "audio_title": entry.get("audio_title", ""),
                            "duration": entry.get("duration", 0.0),
                            "is_voice": bool(entry.get("is_voice")),
                            "transport": entry.get("transport", "enet"),
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
            except OSError:
                pass
            return {
                "kind": "file_progress",
                "file_id": fid,
                "name": entry["name"],
                "got": entry["expected"],
                "total": total,
                "sender": payload.get("sender") or {},
                "transport": entry.get("transport", "enet"),
            }
        actual_sha256 = ""
        try:
            digest = hashlib.sha256()
            with entry["part_path"].open("rb") as h:
                while buf := h.read(1024 * 1024):
                    digest.update(buf)
            actual_sha256 = digest.hexdigest()
        except OSError:
            actual_sha256 = ""
        expected_sha256 = str(entry.get("file_sha256") or "").strip()
        if (
            bool(getattr(self.account, "verify_file_sha256", False))
            and expected_sha256
            and actual_sha256
            and actual_sha256 != expected_sha256
        ):
            return fail("sha256_mismatch")
        ensure_dirs(self.downloads_dir)
        path = unique_path(self.downloads_dir, entry["name"])
        try:
            entry["part_path"].replace(path)
        except OSError:
            try:
                shutil.move(str(entry["part_path"]), str(path))
            except OSError:
                return fail("could not save file")
        try:
            sidecar_path.unlink(missing_ok=True)
        except OSError:
            pass
        del self._incoming_files[fid]
        return {
            "kind": "file_done",
            "file_id": fid,
            "path": str(path),
            "is_photo": entry["is_photo"],
            "is_video": bool(entry.get("is_video")),
            "is_audio": bool(entry.get("is_audio")),
            "audio_title": str(entry.get("audio_title") or ""),
            "duration": float(entry.get("duration") or 0.0),
            "is_voice": bool(entry.get("is_voice")),
            "name": entry["name"],
            "size": entry.get("total", 0),
            "sha256": actual_sha256,
            "sha256_verified": bool(expected_sha256 and actual_sha256 == expected_sha256),
            "sender": payload.get("sender") or {},
            "peer_id": peer_id,
            "transport": entry.get("transport", "enet"),
        }
