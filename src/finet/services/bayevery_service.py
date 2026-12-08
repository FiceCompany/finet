"""Fi.BayEvery service."""
from __future__ import annotations

import time
import uuid
from typing import Any, Dict, Optional

from finet.core.account import Account
from finet.core.config import (
    BAYEVERY_MAX_ATTACHMENT_BYTES,
    BAYEVERY_MAX_CHARS,
    BAYEVERY_SLOW_MODE_SEC,
)
from finet.moderation.banwords import get_filter


class BayEveryService:
    def __init__(self, account: Account, network_submit):
        self.account = account
        self.submit = network_submit
        self._last_send = 0.0
        self.filter = get_filter()
        self.active_users: Dict[str, Dict[str, Any]] = {}

    def can_send(self) -> tuple[bool, str]:
        elapsed = time.time() - self._last_send
        if elapsed < BAYEVERY_SLOW_MODE_SEC:
            wait = BAYEVERY_SLOW_MODE_SEC - elapsed
            return False, f"slow:{wait:.0f}"
        return True, ""

    def validate(self, text: str, attachment: Optional[Dict] = None) -> tuple[bool, str]:
        if len(text) > BAYEVERY_MAX_CHARS:
            return False, "char_limit"
        bad = self.filter.find(text)
        if bad:
            return False, "banword"
        if attachment:
            size = int(attachment.get("size", 0))
            if size > BAYEVERY_MAX_ATTACHMENT_BYTES:
                return False, "attach_limit"
        return True, ""

    def send(self, text: str, attachment: Optional[Dict] = None) -> tuple[bool, str]:
        ok, reason = self.can_send()
        if not ok:
            return False, reason
        ok, reason = self.validate(text, attachment)
        if not ok:
            return False, reason
        self._last_send = time.time()
        self.submit({"op": "bayevery", "text": text, "attachment": attachment})
        return True, ""

    def on_envelope(self, envelope: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(envelope, dict):
            return None
        payload = envelope.get("payload") or envelope
        if not isinstance(payload, dict):
            return None
        kind = payload.get("kind")
        nid = payload.get("sender_nid") or ""
        snpid = payload.get("sender_snpid") or ""
        origin = str(envelope.get("origin") or "")
        if kind == "leave" and nid:
            self.active_users.pop(nid, None)
            return {"kind": "leave", "nid": nid, "payload": payload}
        if kind == "presence" and nid:
            previous = self.active_users.get(nid) or {}
            now = time.time()
            raw_ts = payload.get("ts")
            ts = now
            if raw_ts is not None:
                try:
                    cand = float(raw_ts)
                    if cand > 0:
                        ts = min(now, cand)
                except (TypeError, ValueError):
                    ts = now
            if now - ts > 90.0:
                return None
            # Presence is authoritative for the small fields — it is how a
            # cleared mood or status reaches the square.  Media is different:
            # only the rich start-up/change beat names avatar and banner, so
            # keep the last picture across the lean 30-second beats.
            entry = {
                "nid": nid,
                "snpid": snpid or previous.get("snpid", ""),
                "peer_id": origin or previous.get("peer_id", ""),
                "display": payload.get("display") or previous.get("display"),
                "color": payload.get("color") or previous.get("color"),
                "n_font": payload.get("n_font") or previous.get("n_font"),
                "status": payload.get("status", "online"),
                "description": payload.get("description", ""),
                "gender": payload.get("gender", previous.get("gender", "none")),
                "mood_color": payload.get("mood_color", ""),
                "mood_label": payload.get("mood_label", ""),
                "ts": ts,
            }
            for field in ("avatar", "banner", "favorite_games"):
                if field in payload:
                    entry[field] = payload.get(field) or ([] if field == "favorite_games" else "")
                elif field in previous:
                    entry[field] = previous[field]
            self.active_users[nid] = entry
            return {"kind": "presence", "payload": payload}
        if kind == "chat":
            # refresh presence
            if nid:
                previous = self.active_users.get(nid) or {}
                # Chat packets carry the sender's profile too; do not replace a
                # known status/description with blanks if an older client omits
                # them.  Media never rides on a chat packet.
                entry = dict(previous)
                entry.update(
                    {
                        "nid": nid,
                        "snpid": snpid or previous.get("snpid", ""),
                        "peer_id": origin or previous.get("peer_id", ""),
                        "display": payload.get("display") or previous.get("display"),
                        "color": payload.get("color") or previous.get("color"),
                        "n_font": payload.get("n_font") or previous.get("n_font"),
                        "status": payload.get("status", previous.get("status", "online")),
                        "description": payload.get("description", previous.get("description", "")),
                        "ts": time.time(),
                    }
                )
                # A named field may be empty: that is how a cleared mood or
                # status arrives.  Fields an older client omits stay as they are.
                for field in ("gender", "mood_color", "mood_label"):
                    if field in payload and payload[field] is not None:
                        entry[field] = payload[field]
                self.active_users[nid] = entry
            return {"kind": "chat", "payload": payload}
        return None

    def remove_peer(self, peer_id: str) -> bool:
        """Drop any user associated with a disconnected ``peer_id``."""
        pid = str(peer_id or "")
        if not pid:
            return False
        removed = False
        for nid in list(self.active_users):
            entry = self.active_users[nid]
            entry_pid = str(entry.get("peer_id") or "")
            if entry_pid == pid or (
                not entry_pid and nid[:16] and pid == f"relay:{nid[:16]}"
            ):
                del self.active_users[nid]
                removed = True
        return removed

    def prune_inactive(self, ttl: float = 90.0) -> bool:
        """Drop users whose presence beat stopped arriving.

        Returns True when at least one user was removed.
        """
        now = time.time()
        removed = False
        for k in list(self.active_users):
            if now - self.active_users[k].get("ts", 0) > ttl:
                del self.active_users[k]
                removed = True
        return removed
