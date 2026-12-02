"""GossipSub-like topic fanout for BayEvery and DHT sync."""
from __future__ import annotations

import json
import logging
import time
import uuid
from collections import deque
from typing import Any, Callable, Deque, Dict, Optional, Set

from finet.core import transport_crypto as tcrypto

logger = logging.getLogger("finet.network.gossip")

#: A gossip entry is relayed through peers that have no business authoring it,
#: so the publisher signs it and every receiver checks that signature.
GOSSIP_SIG_PREFIX = b"finet.gossip.v1|"


def canonical_bytes(envelope: Dict[str, Any]) -> bytes:
    """The exact bytes a gossip signature covers."""
    fields = {
        key: envelope.get(key)
        for key in ("topic", "msg_id", "sender", "sender_nid", "ts", "payload")
    }
    raw = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return GOSSIP_SIG_PREFIX + raw.encode("utf-8")


def sign_envelope(
    private_key, public_b64: str, envelope: Dict[str, Any], sender_nid: str = ""
) -> Dict[str, Any]:
    """Attach ``sign_pub``/``sig`` to an envelope in place and return it."""
    if not isinstance(envelope, dict):
        return envelope
    payload = envelope.get("payload")
    # The header nID is what a receiver pins the key against, so it has to be
    # inside the signed fields rather than something a relay can rewrite.
    claimed = str((payload or {}).get("sender_nid") or "") if isinstance(payload, dict) else ""
    envelope["sender_nid"] = claimed or str(sender_nid or "")
    envelope["sign_pub"] = public_b64 or ""
    envelope["sig"] = tcrypto.sign_bytes(private_key, canonical_bytes(envelope))
    return envelope


def verify_envelope(envelope: Dict[str, Any]) -> bool:
    if not isinstance(envelope, dict):
        return False
    return tcrypto.verify_bytes(
        canonical_bytes(envelope),
        str(envelope.get("sig") or ""),
        str(envelope.get("sign_pub") or ""),
    )


class GossipHub:
    """Simple gossip: publish to all connected peers, dedup by msg_id."""

    def __init__(self, max_seen: int = 5000, signer: Optional[Callable[[Dict[str, Any]], None]] = None):
        #: Called on every envelope this node creates, so signing is not
        #: something a publisher can forget.
        self._signer = signer
        self._seen: Deque[str] = deque(maxlen=max_seen)
        self._seen_set: Set[str] = set()
        self._handlers: Dict[str, list[Callable[[Dict[str, Any]], None]]] = {}
        self._topic_peers: Dict[str, Set[str]] = {}

    def subscribe(self, topic: str, handler: Callable[[Dict[str, Any]], None]) -> None:
        self._handlers.setdefault(topic, []).append(handler)
        self._topic_peers.setdefault(topic, set())

    def join_peer(self, topic: str, peer_id: str) -> None:
        self._topic_peers.setdefault(topic, set()).add(peer_id)

    def leave_peer(self, topic: str, peer_id: str) -> None:
        if topic in self._topic_peers:
            self._topic_peers[topic].discard(peer_id)

    def peers_on(self, topic: str) -> Set[str]:
        return set(self._topic_peers.get(topic, set()))

    def _remember(self, msg_id: str) -> bool:
        """Return True if new, False if duplicate."""
        if msg_id in self._seen_set:
            return False
        if len(self._seen) == self._seen.maxlen:
            old = self._seen[0]
            self._seen_set.discard(old)
        self._seen.append(msg_id)
        self._seen_set.add(msg_id)
        return True

    def remember(self, msg_id: str) -> bool:
        """Mark a locally-produced event as seen without invoking handlers."""
        return bool(msg_id) and self._remember(msg_id)

    def make_envelope(self, topic: str, payload: Dict[str, Any], sender: str) -> Dict[str, Any]:
        msg_id = payload.get("msg_id") or str(uuid.uuid4())
        env = {
            "type": "gossip",
            "topic": topic,
            "msg_id": msg_id,
            "sender": sender,
            "ts": time.time(),
            "payload": payload,
        }
        if self._signer is not None:
            self._signer(env)
        return env

    def ingest(self, envelope: Dict[str, Any]) -> bool:
        """Process incoming gossip. Returns True if accepted (new)."""
        if not isinstance(envelope, dict) or not isinstance(envelope.get("payload"), dict):
            return False
        msg_id = envelope.get("msg_id") or ""
        topic = envelope.get("topic", "")
        if not isinstance(msg_id, str) or len(msg_id) > 128 or not isinstance(topic, str) or not topic:
            return False
        if not self._remember(msg_id):
            return False
        for h in self._handlers.get(topic, []):
            try:
                h(envelope)
            except Exception:
                # One broken subscriber must not stop the others, but a silently
                # swallowed error is why BayEvery messages could vanish with no
                # trace in the log at all.
                logger.warning("Gossip handler failed for topic %s", topic, exc_info=True)
        return True
