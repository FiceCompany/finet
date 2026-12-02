"""In-memory DHT for Fi.nID / server record lookup with peer gossip."""
from __future__ import annotations

import json
import math
import time
from typing import Any, Dict, Optional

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


class DHTStore:
    """Lightweight Kademlia-style key/value store with TTL and gossip merge."""

    def __init__(self, ttl_sec: float = 3600.0):
        self.ttl = ttl_sec
        self._store: Dict[str, Dict[str, Any]] = {}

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

    def put(self, key: str, value: Dict[str, Any]) -> None:
        if not self._valid_key(key) or not self._valid_value(value):
            return
        self._store[key] = {
            "value": value,
            "ts": time.time(),
        }
        if len(self._store) > MAX_ENTRIES:
            self._evict()

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        entry = self._store.get(key)
        if not entry:
            return None
        if time.time() - entry["ts"] > self.ttl:
            self._store.pop(key, None)
            return None
        return entry["value"]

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
            record = {"key": k, "value": e["value"], "ts": e["ts"]}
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
        unbounded or ill-typed record would otherwise poison the store.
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
            value = item.get("value")
            if not self._valid_value(value):
                continue
            existing = self._store.get(key)
            if existing is None or ts >= existing["ts"]:
                self._store[key] = {"value": value, "ts": ts}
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
