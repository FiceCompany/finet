"""Fields service: public rooms that nobody owns.

A Field keeps running for as long as at least one member has the app open: the
online member with the lowest nID becomes the *caretaker* and relays the room
from their machine.  The creator's name is shown in the listing for credit
only — it carries no admin rights, and losing that machine costs the room
nothing.

The service runs on the GUI thread.  Everything that touches the DHT (record
publication, heartbeats, the election) lives on the network thread; this class
assembles signed records, keeps the local room in step with the elected
caretaker, and talks to the server service that already knows how to run a
room.
"""
from __future__ import annotations

import base64
import logging
import time
from typing import Any, Callable, Dict, List, Optional

from finet.core import net_time
from finet.core import transport_crypto as tcrypto
from finet.core.account import update_mutable_profile
from finet.network.protocols import field as field_proto
from finet.network.protocols import server as srv_proto
from finet.services.server_service import ServerService

logger = logging.getLogger("finet.fields")

#: One Field per four hours.  Network time is preferred, but a machine with no
#: route to NTP (a LAN-only session, a blocked UDP port) must still be able to
#: create a Field.  The timestamp lives in the account so copying the account
#: file does not reset the window; a backwards clock only makes the wait full.
FIELD_CREATE_COOLDOWN = 4 * 60 * 60


class FieldCooldownError(ValueError):
    """Creation is too soon; ``remaining`` is in seconds."""

    def __init__(self, remaining: float) -> None:
        super().__init__("field-cooldown")
        self.remaining = max(0.0, float(remaining))


class FieldService:
    def __init__(
        self,
        account,
        network,
        server_service: ServerService,
        private_material: Optional[bytes] = None,
        password: str = "",
        time_source: Optional[Callable[[], Optional[float]]] = None,
    ) -> None:
        self.account = account
        self.network = network
        self.servers = server_service
        #: Needed to persist the creation timestamp; empty in tests that do not
        #: save the account.
        self.password = password
        #: Network time when it can be reached.  :meth:`_now` falls back to the
        #: local clock, because an offline or NTP-blocked machine still has to
        #: be able to open a Field.
        self._time_source = time_source or net_time.internet_time
        self._sign_private, self._sign_public = tcrypto.signing_keypair(
            private_material or b""
        )
        #: Latest listing pushed by the network thread.
        self.fields: List[Dict[str, Any]] = []
        #: Latest elected role per joined field.
        self.roles: Dict[str, Dict[str, Any]] = {}
        try:
            network.fields_changed.connect(self.on_fields)
            network.field_roles_changed.connect(self.on_roles)
        except Exception:
            logger.debug("field signals are unavailable on this network object")

    @property
    def can_create(self) -> bool:
        """A field is signed, so creating one needs the unlocked identity."""
        return self._sign_private is not None

    def _now(self) -> float:
        """Current epoch seconds, preferring network time over the local clock.

        NTP is asked first so moving the system clock does not shorten a
        window while online.  When it cannot be reached, the local clock is
        the only honest source left; refusing would turn a network problem
        into an unrelated "cannot create a Field" error.
        """
        try:
            value = self._time_source()
        except Exception:  # noqa: BLE001 - a broken clock must not abort creation
            value = None
        if value is not None:
            try:
                stamp = float(value)
            except (TypeError, ValueError):
                stamp = 0.0
            if stamp > 0:  # also rejects NaN, which compares false
                return stamp
        return time.time()

    def _creation_start(self, now: float) -> float:
        """The stored creation time, or 0 when it cannot be trusted.

        A timestamp more than a full window in the future cannot describe a
        real recent creation: it means the device clock was badly ahead when
        the row was written.  Treating it as valid would lock the account out
        until that wrong date arrives, so it is discarded and replaced by the
        next successful creation.
        """
        last_created = float(getattr(self.account, "field_created_ts", 0.0) or 0.0)
        if last_created <= 0:
            return 0.0
        if last_created - float(now) > FIELD_CREATE_COOLDOWN:
            return 0.0
        return last_created

    def cooldown_remaining(self) -> float:
        """Seconds until the next Field may be created, for the tab's meter.

        Zero means creation is allowed right now.  Never None: an offline
        machine falls back to its local clock, so the meter always has a real
        number to show.  Uses the same clock and clamp as create_field so the
        meter and the actual refusal can never disagree.
        """
        now = self._now()
        last_created = self._creation_start(now)
        if last_created <= 0:
            return 0.0
        remaining = FIELD_CREATE_COOLDOWN - (now - last_created)
        return max(0.0, min(remaining, FIELD_CREATE_COOLDOWN))

    def on_fields(self, rows: list) -> None:
        self.fields = list(rows or [])

    def on_roles(self, roles: dict) -> None:
        """Follow the election: host the room, or follow whoever hosts it."""
        self.roles = dict(roles or {})
        for field_id, info in self.roles.items():
            try:
                self.servers.set_field_role(field_id, info)
            except Exception:
                logger.debug("applying the caretaker role failed for %s", field_id, exc_info=True)

    def refresh(self, force: bool = True) -> None:
        self.network.submit({"op": "refresh_fields", "force": bool(force)})

    # ── create / join / leave ────────────────────────────────────────────────
    def create_field(
        self,
        name: str,
        avatar_b64: str = "",
        password: str = "",
    ) -> Dict[str, Any]:
        """Create and publish a field, then join it as its first member."""
        wanted = (name or "").strip()
        if not wanted:
            raise ValueError("empty-name")
        if self._sign_private is None:
            raise ValueError("field-signing-unavailable")
        # Network time is preferred so a device clock edit or a copied account
        # file cannot shorten the wait.  Offline, the local clock carries the
        # same window rather than blocking creation outright; a clock moved
        # backwards can only make the wait longer.  A timestamp more than a
        # whole window in the future is discarded as clock skew.
        now = self._now()
        last_created = self._creation_start(now)
        if last_created > 0:
            remaining = FIELD_CREATE_COOLDOWN - (now - last_created)
            if remaining > 0:
                raise FieldCooldownError(min(remaining, FIELD_CREATE_COOLDOWN))
        field_id, nonce = field_proto.generate_field_id(self.account.nid)
        protected = bool(password)
        salt = field_proto.generate_field_salt() if protected else ""
        room_key = (
            field_proto.derive_field_key(password, salt, field_id)
            if protected
            else srv_proto.generate_room_key()
        )
        record = {
            "field_id": field_id,
            "name": wanted,
            "avatar": field_proto.valid_avatar(avatar_b64),
            "creator": {
                "nid": self.account.nid,
                "name": self.account.name,
                "sign_pub": self._sign_public,
            },
            "protected": protected,
            "salt": salt,
            "room_key": "" if protected else room_key,
            "key_check": field_proto.field_key_check(room_key),
            "created_ts": time.time(),
            "nonce": nonce,
            "ts": time.time(),
        }
        signed = field_proto.sign_field(self._sign_private, record)
        if not signed:
            raise ValueError("field-signing-unavailable")
        # The room record carries the signed field so the network thread can
        # republish it and a restart can rebuild the same identity.
        server = self.servers.join_field(signed, room_key)
        self.network.submit({"op": "field_join", "record": signed, "room_key": room_key})
        # Persist only after the Field exists, so a failed create costs nothing.
        self.account.field_created_ts = float(now)
        if self.password:
            try:
                update_mutable_profile(
                    self.account, self.password, field_created_ts=float(now)
                )
            except Exception:
                logger.warning("could not persist the Field cooldown", exc_info=True)
        return server

    def open_key(self, record: Dict[str, Any], password: str = "") -> str:
        """The content key of a listing, or "" when the password is wrong."""
        if not field_proto.verify_field(record):
            return ""
        if not record.get("protected"):
            key = str(record.get("room_key") or "")
        elif password:
            key = field_proto.derive_field_key(
                password, str(record.get("salt") or ""), str(record.get("field_id") or "")
            )
        else:
            return ""
        check = str(record.get("key_check") or "")
        if not key or (check and field_proto.field_key_check(key) != check):
            return ""
        return key

    def join_field(self, record: Dict[str, Any], password: str = "") -> Dict[str, Any]:
        room_key = self.open_key(record, password)
        if not room_key:
            raise ValueError("field-bad-password")
        field_id = str(record.get("field_id") or "")
        if not field_id:
            raise ValueError("field-record-invalid")
        # A discovered listing carries live endpoints; a stored record does not.
        full = dict(record)
        if not isinstance(full.get("caretaker"), dict):
            full["caretaker"] = {}
        server = self.servers.join_field(full, room_key)
        self.network.submit({"op": "field_join", "record": full, "room_key": room_key})
        return server

    def leave_field(self, field_id: str) -> None:
        field_id = str(field_id or "")
        if not field_id:
            return
        self.network.submit({"op": "field_leave", "field_id": field_id})
        server = self.servers.active.pop(field_id, None)
        self.roles.pop(field_id, None)
        if server is not None and getattr(self.servers, "current_id", "") == field_id:
            self.servers.current_id = ""
        self.network.submit({"op": "delete_server", "server_id": field_id})
        self.refresh(force=False)

    def record_for(self, field_id: str) -> Dict[str, Any]:
        """The signed record stored for a joined field, if any."""
        server = self.servers.active.get(field_id) or {}
        field = server.get("field") or {}
        record = field.get("record")
        return dict(record) if isinstance(record, dict) else {}


def decode_avatar(data: str) -> bytes:
    try:
        return base64.b64decode(str(data or ""), validate=True)
    except Exception:
        return b""
