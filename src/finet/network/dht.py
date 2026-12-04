"""In-memory DHT for Fi.nID / server record lookup with peer gossip.

Records are signed.  A node that publishes a record attaches ``auth`` —
``{nid, sign_pub, sig, ts}`` — and a node that receives one through gossip asks
its ``verifier`` before storing it.  The store itself knows nothing about keys
or pins; it only calls the two hooks it was given, so it stays usable on its
own (the hooks default to ``None``, which keeps the old unsigned behaviour for
callers and tests that build a bare store).
"""
from __future__ import annotations

import json
import math
import time
from typing import Any, Callable, Dict, Optional

#: Upper bound on resident records.  The store is fed by gossip from arbitrary
#: peers, so without a cap a single malicious ``hello`` message could grow it
#: without limit.
MAX_ENTRIES = 2000
#: Maximum records accepted from one gossip message.
MAX_MERGE_ITEMS = 500
#: Maximum serialized size of a single record.  DHT records are small
#: profiles/pointers, so anything larger is either a bug or an attack.
MAX_VALUE_BYTES = 32 * 1024
_MAX_KEY_LEN = 256
#: How far ahead of the local clock a gossiped ``ts`` may be.  Small skew is
#: normal; a record dated far in the future would otherwise win every merge
#: forever and never expire.
MAX_CLOCK_SKEW = 300.0

#: Domain separator of the record signature, so it can never be confused with a
#: signature made over something else with the same identity key.
DHT_SIGN_PREFIX = b"finet.dht.v1|"

#: Key families whose last path segment is the nID of the one node allowed to
#: publish them.  Without this a record was believed whoever sent it, so anyone
#: could point ``/finet/relay/<victim>`` or ``/finet/nid/<victim>`` at their own
#: machine and receive the victim's traffic.
_OWNED_PREFIXES = ("/finet/nid/", "/finet/relay/", "/finet/relay-path/")
#: Never equal to a real nID: a malformed key in an owned family matches nobody.
_NO_OWNER = "\x00"


def canonical_record(key: str, value: Dict[str, Any], ts: Any, nid: str) -> bytes:
    """The exact bytes a record signature covers."""
    raw = json.dumps(
        {"key": key, "value": value, "ts": ts, "nid": nid},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    return DHT_SIGN_PREFIX + raw.encode("utf-8")


def key_owner(key: Any) -> str:
    """The nID that alone may publish ``key``, or ``""`` for an open key."""
    if not isinstance(key, str):
        return ""
    for prefix in _OWNED_PREFIXES:
        if key.startswith(prefix):
            rest = key[len(prefix):]
            return rest if rest and "/" not in rest else _NO_OWNER
    if key.startswith("/finet/bs/"):
        parts = key[len("/finet/bs/"):].split("/")
        return parts[1] if len(parts) == 2 and parts[1] else ""
    if key.startswith("/finet/net/"):
        parts = key[len("/finet/net/"):].split("/")
        return parts[1] if len(parts) == 2 and parts[1] else ""
    if key.startswith("/finet/field/"):
        parts = key[len("/finet/field/"):].split("/")
        if len(parts) == 3 and parts[1] == "m" and parts[2]:
            return parts[2]
    return ""


def _auth_ts(auth: Any) -> Optional[float]:
    """The signed timestamp of a record, or ``None`` when it is unusable."""
    if not isinstance(auth, dict):
        return None
    ts = auth.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    if not math.isfinite(ts):
        return None
    return float(ts)


Signer = Callable[[str, Dict[str, Any], float], Optional[Dict[str, Any]]]
Verifier = Callable[[str, Dict[str, Any], Any, Optional[Dict[str, Any]]], bool]


class DHTStore:
    """Lightweight Kademlia-style key/value store with TTL and gossip merge."""

    def __init__(
        self,
        ttl_sec: float = 3600.0,
        signer: Optional[Signer] = None,
        verifier: Optional[Verifier] = None,
    ):
        self.ttl = ttl_sec
        self._store: Dict[str, Dict[str, Any]] = {}
        #: Called by :meth:`put` to attach the publisher's signature.
        self._signer = signer
        #: Called on every record that arrives from another node.
        self._verifier = verifier

    def _valid_key(self, key: Any) -> bool:
        return isinstance(key, str) and 0 < len(key) <= _MAX_KEY_LEN

    def _valid_value(self, value: Any) -> bool:
        if not isinstance(value, dict):
            return False
        try:
            return len(json.dumps(value, ensure_ascii=False)) <= MAX_VALUE_BYTES
        except (TypeError, ValueError):
            return False

    def _evict(self) -> None:
        """Keep the store bounded: drop expired records, then the stalest."""
        now = time.time()
        for key, entry in list(self._store.items()):
            if now - entry["ts"] > self.ttl:
                self._store.pop(key, None)
        overflow = len(self._store) - MAX_ENTRIES
        if overflow <= 0:
            return
        for key, _entry in sorted(self._store.items(), key=lambda kv: kv[1]["ts"])[:overflow]:
            self._store.pop(key, None)

    def _live_auth(self, key: str, now: float) -> Optional[Dict[str, Any]]:
        """The signature of the live record under ``key``, if it has one."""
        existing = self._store.get(key)
        if not existing or now - existing["ts"] > self.ttl:
            return None
        auth = existing.get("auth")
        return auth if isinstance(auth, dict) else None

    def put(self, key: str, value: Dict[str, Any]) -> None:
        """Publish a record of our own: it is signed on the way in."""
        if not self._valid_key(key) or not self._valid_value(value):
            return
        now = time.time()
        entry: Dict[str, Any] = {"value": value, "ts": now}
        if self._signer is not None:
            try:
                auth = self._signer(key, value, now)
            except Exception:  # noqa: BLE001 - an unsigned record beats a crash
                auth = None
            if auth:
                entry["auth"] = auth
        self._store[key] = entry
        if len(self._store) > MAX_ENTRIES:
            self._evict()

    def put_remote(self, key: str, value: Dict[str, Any], auth: Any = None) -> bool:
        """Store a record somebody else published.  ``True`` when it was kept.

        Never signs: a record that arrives from the wire keeps its publisher's
        signature, or has none.
        """
        if not self._valid_key(key) or not self._valid_value(value):
            return False
        now = time.time()
        ts = now
        if self._verifier is not None:
            signed_ts = _auth_ts(auth)
            if signed_ts is None or signed_ts > now + MAX_CLOCK_SKEW or now - signed_ts > self.ttl:
                return False
            if not self._verifier(key, value, auth, self._live_auth(key, now)):
                return False
            ts = min(signed_ts, now)
            existing = self._store.get(key)
            if existing is not None and ts < existing["ts"]:
                return False
        entry: Dict[str, Any] = {"value": value, "ts": ts}
        if isinstance(auth, dict):
            entry["auth"] = auth
        self._store[key] = entry
        if len(self._store) > MAX_ENTRIES:
            self._evict()
        return True

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        entry = self._store.get(key)
        if not entry:
            return None
        if time.time() - entry["ts"] > self.ttl:
            self._store.pop(key, None)
            return None
        return entry["value"]

    def get_auth(self, key: str) -> Optional[Dict[str, Any]]:
        """The publisher's signature of the live record under ``key``."""
        return self._live_auth(key, time.time()) if self.get(key) is not None else None

    def delete(self, key: str) -> None:
        self._store.pop(key, None)

    def scan_prefix(self, prefix: str) -> list[tuple[str, Dict[str, Any]]]:
        now = time.time()
        out: list[tuple[str, Dict[str, Any]]] = []
        for key, entry in list(self._store.items()):
            if not key.startswith(prefix):
                continue
            if now - entry["ts"] > self.ttl:
                self._store.pop(key, None)
                continue
            out.append((key, entry["value"]))
        return out

    def dump_for_gossip(self, limit: int = 200, priority_prefixes: tuple = ()) -> list[Dict[str, Any]]:
        """Export records for a peer, freshest first.

        ``priority_prefixes`` names key families that must never be squeezed out
        by the limit.  Without it the export is a plain dict-order slice, so on
        a busy node the Fi.Connections membership records — the ones a joiner
        actually needs — could be pushed past the cut-off by unrelated nID
        records, which is why a freshly joined network could stay empty.
        """
        now = time.time()
        items: list[Dict[str, Any]] = []
        priority: list[Dict[str, Any]] = []
        for k, e in list(self._store.items()):
            if now - e["ts"] > self.ttl:
                self._store.pop(k, None)
                continue
            auth = e.get("auth")
            if self._verifier is not None and not isinstance(auth, dict):
                # Every receiver refuses an unsigned record; sending it would
                # only spend the export budget.
                continue
            record = {"key": k, "value": e["value"], "ts": e["ts"]}
            if isinstance(auth, dict):
                record["auth"] = auth
            if priority_prefixes and k.startswith(priority_prefixes):
                priority.append(record)
            else:
                items.append(record)
        # Freshest first, so the most relevant records survive the cap.
        items.sort(key=lambda item: item["ts"], reverse=True)
        priority.sort(key=lambda item: item["ts"], reverse=True)
        return (priority + items)[:limit]

    def merge_gossip(self, items: list[Dict[str, Any]]) -> int:
        """Merge records received from a peer, ignoring anything malformed.

        Every field is validated: the items come straight off the wire, and an
        unbounded or ill-typed record would otherwise poison the store.  When a
        verifier is installed the record's own signed timestamp — not the one
        the relaying peer wrote beside it — orders it, so an old record cannot
        be replayed as if it were fresh.
        """
        if not isinstance(items, list):
            return 0
        merged = 0
        now = time.time()
        for item in items[:MAX_MERGE_ITEMS]:
            if not isinstance(item, dict):
                continue
            key = item.get("key")
            if not self._valid_key(key):
                continue
            value = item.get("value")
            if not self._valid_value(value):
                continue
            auth = item.get("auth")
            if self._verifier is not None:
                signed_ts = _auth_ts(auth)
                if signed_ts is None or signed_ts > now + MAX_CLOCK_SKEW or now - signed_ts > self.ttl:
                    continue
                try:
                    accepted = self._verifier(key, value, auth, self._live_auth(key, now))
                except Exception:  # noqa: BLE001 - a bad record is skipped, not fatal
                    accepted = False
                if not accepted:
                    continue
                ts = min(signed_ts, now)
            else:
                try:
                    ts = float(item.get("ts", 0))
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(ts):
                    continue
                # A record dated far in the future would outrank every local
                # update forever and could never be evicted by age.
                if ts > now + MAX_CLOCK_SKEW:
                    continue
                if ts > now:
                    ts = now
            existing = self._store.get(key)
            if existing is None or ts >= existing["ts"]:
                entry: Dict[str, Any] = {"value": value, "ts": ts}
                if isinstance(auth, dict):
                    entry["auth"] = auth
                self._store[key] = entry
                merged += 1
                if len(self._store) > MAX_ENTRIES:
                    self._evict()
        return merged

    def nid_key(self, nid: str) -> str:
        return f"/finet/nid/{nid}"

    def server_key(self, server_id: str) -> str:
        return f"/finet/server/{server_id}"

    def put_nid(self, nid: str, record: Dict[str, Any]) -> None:
        self.put(self.nid_key(nid), record)

    def get_nid(self, nid: str) -> Optional[Dict[str, Any]]:
        return self.get(self.nid_key(nid))

    def put_server(self, server_id: str, record: Dict[str, Any]) -> None:
        self.put(self.server_key(server_id), record)

    def get_server(self, server_id: str) -> Optional[Dict[str, Any]]:
        return self.get(self.server_key(server_id))

    def to_json(self) -> str:
        return json.dumps(self.dump_for_gossip())
