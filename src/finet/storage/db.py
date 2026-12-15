"""SQLite storage for chats, contacts, servers.

Nothing a stranger could read is kept in the clear: room keys and join codes,
message bodies and their metadata, the contact-list preview, an unsent draft
and queued outbox payloads are all sealed with a key derived from the account's
unlocked identity secret (the same material that never leaves the encrypted
``.fdbt`` container).  Rows written by older builds are plain text and are still
readable; they are re-sealed the next time the record is saved.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiosqlite

from finet.core.config import DATA_DIR
from finet.core.crypto import aes_decrypt, aes_encrypt, sha256_bytes

logger = logging.getLogger(__name__)

AT_REST_PREFIX = "enc1:"
_AT_REST_ESCAPE = "enc0:"
_AT_REST_SALT = b"finet.db.at-rest.v1"
_AT_REST_AAD = b"finet.db.server-secret.v1"
_BODY_AAD = b"finet.db.message-body.v1"
_META_AAD = b"finet.db.message-meta.v1"
_PREVIEW_AAD = b"finet.db.contact-preview.v1"
_DRAFT_AAD = b"finet.db.chat-draft.v1"
_PROFILE_AAD = b"finet.db.contact-profile.v1"

_MIN_SEALED_BYTES = 28

SEARCH_SCAN_ROWS = 50_000

FULL_HISTORY_ROWS = 5_000

HISTORY_PAGE_ROWS = 200

OUTBOX_TTL = 7 * 24 * 3600


SCHEMA_TABLES = """
CREATE TABLE IF NOT EXISTS contacts (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    display_name TEXT,
    color TEXT,
    n_font TEXT,
    m_font TEXT,
    nid TEXT,
    linklocal TEXT,
    peer_id TEXT,
    last_message_ts REAL DEFAULT 0,
    last_message TEXT DEFAULT '',
    profile_json TEXT DEFAULT '{}',
    created_ts REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    contact_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    kind TEXT DEFAULT 'text',
    body TEXT,
    ts REAL NOT NULL,
    meta_json TEXT DEFAULT '{}',
    FOREIGN KEY(contact_id) REFERENCES contacts(id)
);

CREATE TABLE IF NOT EXISTS servers (
    id TEXT PRIMARY KEY,
    name TEXT,
    host_peer TEXT,
    room_key TEXT,
    join_code TEXT,
    is_host INTEGER DEFAULT 0,
    config_json TEXT DEFAULT '{}',
    field_json TEXT DEFAULT '{}',
    last_ts REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS server_messages (
    id TEXT PRIMARY KEY,
    server_id TEXT NOT NULL,
    sender TEXT,
    kind TEXT DEFAULT 'text',
    body TEXT,
    ts REAL NOT NULL,
    meta_json TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS boards (
    id TEXT PRIMARY KEY,
    server_id TEXT NOT NULL,
    title TEXT,
    creator_name TEXT,
    ops_json TEXT DEFAULT '[]',
    updated_ts REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS chat_state (
    chat_id TEXT PRIMARY KEY,
    unread INTEGER DEFAULT 0,
    last_read_ts REAL DEFAULT 0,
    draft TEXT DEFAULT '',
    updated_ts REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS outbox (
    id TEXT PRIMARY KEY,
    contact_id TEXT DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'enet',
    target TEXT NOT NULL DEFAULT '',
    kind TEXT DEFAULT 'text',
    body TEXT,
    meta_json TEXT DEFAULT '{}',
    status TEXT DEFAULT 'queued',
    created_ts REAL DEFAULT 0,
    updated_ts REAL DEFAULT 0,
    attempts INTEGER DEFAULT 0,
    next_try_ts REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS media_history (
    id TEXT PRIMARY KEY,
    direction TEXT NOT NULL DEFAULT 'in',
    name TEXT DEFAULT '',
    size INTEGER DEFAULT 0,
    peer TEXT DEFAULT '',
    location TEXT DEFAULT '',
    local_path TEXT DEFAULT '',
    kind TEXT DEFAULT 'file',
    ts REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS drop_history (
    id TEXT PRIMARY KEY,
    direction TEXT NOT NULL DEFAULT 'in',
    name TEXT DEFAULT '',
    size INTEGER DEFAULT 0,
    transport TEXT DEFAULT '',
    status TEXT DEFAULT 'done',
    local_path TEXT DEFAULT '',
    peer TEXT DEFAULT '',
    ts REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS t2t_pins (
    contact_id TEXT PRIMARY KEY,
    msg_id TEXT DEFAULT '',
    text TEXT DEFAULT '',
    sender_name TEXT DEFAULT '',
    ts REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS transfers (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 't2t',
    direction TEXT NOT NULL DEFAULT 'out',
    peer_nid TEXT DEFAULT '',
    contact_id TEXT DEFAULT '',
    mode TEXT DEFAULT 'enet',
    name TEXT DEFAULT '',
    local_path TEXT DEFAULT '',
    part_path TEXT DEFAULT '',
    total_size INTEGER DEFAULT 0,
    offset INTEGER DEFAULT 0,
    chunk_size INTEGER DEFAULT 524288,
    sha256 TEXT DEFAULT '',
    state TEXT DEFAULT 'paused',
    meta_json TEXT DEFAULT '{}',
    updated_ts REAL DEFAULT 0
);
"""

SCHEMA_COLUMNS: Dict[str, Dict[str, str]] = {
    "contacts": {
        "id": "TEXT",
        "mode": "TEXT NOT NULL DEFAULT ''",
        "display_name": "TEXT",
        "color": "TEXT",
        "n_font": "TEXT",
        "m_font": "TEXT",
        "nid": "TEXT",
        "linklocal": "TEXT",
        "peer_id": "TEXT",
        "last_message_ts": "REAL DEFAULT 0",
        "last_message": "TEXT DEFAULT ''",
        "profile_json": "TEXT DEFAULT '{}'",
        "created_ts": "REAL DEFAULT 0",
    },
    "messages": {
        "id": "TEXT",
        "contact_id": "TEXT NOT NULL DEFAULT ''",
        "direction": "TEXT NOT NULL DEFAULT 'in'",
        "kind": "TEXT DEFAULT 'text'",
        "body": "TEXT",
        "ts": "REAL NOT NULL DEFAULT 0",
        "meta_json": "TEXT DEFAULT '{}'",
    },
    "servers": {
        "id": "TEXT",
        "name": "TEXT",
        "host_peer": "TEXT",
        "room_key": "TEXT",
        "join_code": "TEXT",
        "is_host": "INTEGER DEFAULT 0",
        "config_json": "TEXT DEFAULT '{}'",
        "field_json": "TEXT DEFAULT '{}'",
        "last_ts": "REAL DEFAULT 0",
    },
    "server_messages": {
        "id": "TEXT",
        "server_id": "TEXT NOT NULL DEFAULT ''",
        "sender": "TEXT",
        "kind": "TEXT DEFAULT 'text'",
        "body": "TEXT",
        "ts": "REAL NOT NULL DEFAULT 0",
        "meta_json": "TEXT DEFAULT '{}'",
    },
    "boards": {
        "id": "TEXT",
        "server_id": "TEXT NOT NULL DEFAULT ''",
        "title": "TEXT",
        "creator_name": "TEXT",
        "ops_json": "TEXT DEFAULT '[]'",
        "updated_ts": "REAL DEFAULT 0",
    },
    "chat_state": {
        "chat_id": "TEXT",
        "unread": "INTEGER DEFAULT 0",
        "last_read_ts": "REAL DEFAULT 0",
        "draft": "TEXT DEFAULT ''",
        "updated_ts": "REAL DEFAULT 0",
    },
    "outbox": {
        "id": "TEXT",
        "contact_id": "TEXT DEFAULT ''",
        "mode": "TEXT NOT NULL DEFAULT 'enet'",
        "target": "TEXT NOT NULL DEFAULT ''",
        "kind": "TEXT DEFAULT 'text'",
        "body": "TEXT",
        "meta_json": "TEXT DEFAULT '{}'",
        "status": "TEXT DEFAULT 'queued'",
        "created_ts": "REAL DEFAULT 0",
        "updated_ts": "REAL DEFAULT 0",
        "attempts": "INTEGER DEFAULT 0",
        "next_try_ts": "REAL DEFAULT 0",
    },
    "media_history": {
        "id": "TEXT",
        "direction": "TEXT NOT NULL DEFAULT 'in'",
        "name": "TEXT DEFAULT ''",
        "size": "INTEGER DEFAULT 0",
        "peer": "TEXT DEFAULT ''",
        "location": "TEXT DEFAULT ''",
        "local_path": "TEXT DEFAULT ''",
        "kind": "TEXT DEFAULT 'file'",
        "ts": "REAL DEFAULT 0",
    },
    "drop_history": {
        "id": "TEXT",
        "direction": "TEXT NOT NULL DEFAULT 'in'",
        "name": "TEXT DEFAULT ''",
        "size": "INTEGER DEFAULT 0",
        "transport": "TEXT DEFAULT ''",
        "status": "TEXT DEFAULT 'done'",
        "local_path": "TEXT DEFAULT ''",
        "peer": "TEXT DEFAULT ''",
        "ts": "REAL DEFAULT 0",
    },
    "t2t_pins": {
        "contact_id": "TEXT",
        "msg_id": "TEXT DEFAULT ''",
        "text": "TEXT DEFAULT ''",
        "sender_name": "TEXT DEFAULT ''",
        "ts": "REAL DEFAULT 0",
    },
    "transfers": {
        "id": "TEXT",
        "kind": "TEXT NOT NULL DEFAULT 't2t'",
        "direction": "TEXT NOT NULL DEFAULT 'out'",
        "peer_nid": "TEXT DEFAULT ''",
        "contact_id": "TEXT DEFAULT ''",
        "mode": "TEXT DEFAULT 'enet'",
        "name": "TEXT DEFAULT ''",
        "local_path": "TEXT DEFAULT ''",
        "part_path": "TEXT DEFAULT ''",
        "total_size": "INTEGER DEFAULT 0",
        "offset": "INTEGER DEFAULT 0",
        "chunk_size": "INTEGER DEFAULT 524288",
        "sha256": "TEXT DEFAULT ''",
        "state": "TEXT DEFAULT 'paused'",
        "meta_json": "TEXT DEFAULT '{}'",
        "updated_ts": "REAL DEFAULT 0",
    },
}

_CONFLICT_KEYS: Dict[str, str] = {
    "contacts": "id",
    "messages": "id",
    "servers": "id",
    "server_messages": "id",
    "boards": "id",
    "chat_state": "chat_id",
    "outbox": "id",
    "media_history": "id",
    "drop_history": "id",
    "t2t_pins": "contact_id",
    "transfers": "id",
}

SCHEMA_INDEX_STATEMENTS = (
    "CREATE INDEX IF NOT EXISTS idx_messages_contact_ts ON messages(contact_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_server_messages_ts ON server_messages(server_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, next_try_ts)",
)

SCHEMA_INDEXES = ";\n".join(SCHEMA_INDEX_STATEMENTS) + ";\n"

SCHEMA = SCHEMA_TABLES + "\n" + SCHEMA_INDEXES


def account_storage_dir(account: Any) -> Path:
    """The folder holding one account's chats, rooms and boards.

    Earlier builds kept a single ``data/finet.db`` for the whole machine, so
    every account opened there inherited the contacts, transcripts and rooms of
    every other account — including itself, saved as a peer when its own LAN
    announcement was first seen.  The nID is the stable identity of an account
    (the nickname can be changed), which makes it the right folder name.
    """
    identity = str(getattr(account, "nid", "") or "").strip()
    if not identity:
        identity = str(getattr(account, "name", "") or "").strip()
    safe = "".join(ch for ch in identity if ch.isalnum() or ch in ("-", "_"))
    return DATA_DIR / "accounts" / (safe or "default")


def account_db_path(account: Any) -> Path:
    return account_storage_dir(account) / "finet.db"


def _json_dict(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _escape_like(text: str) -> str:
    """Escape LIKE wildcards so a search for "100%" is a literal search."""
    return str(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_sealed_blob(text: str) -> bool:
    """Whether ``text`` is long enough to be an AES-GCM blob, not user prose."""
    if not text.startswith(AT_REST_PREFIX):
        return False
    try:
        blob = base64.b64decode(text[len(AT_REST_PREFIX):], validate=True)
    except (ValueError, TypeError):
        return False
    return len(blob) >= _MIN_SEALED_BYTES


def _message_row(row: Any) -> Dict[str, Any]:
    """Normalise a stored message row for the UI.

    The table column is ``id`` while the chat views identify a message by
    ``msg_id``.  Returning both is what makes history deduplication work — the
    old code looked for ``msg_id`` in a row that only had ``id`` and therefore
    re-rendered every stored message on each visit.
    """
    data = dict(row)
    data["msg_id"] = str(data.get("id") or "")
    data["meta"] = _json_dict(data.get("meta_json"))
    return data


class Database:
    def __init__(self, path: Path | None = None, secret: bytes | str | None = None,
                 owner: Any = None):
        self.path = path or (DATA_DIR / "finet.db")
        self._db: Optional[aiosqlite.Connection] = None
        material = bytes(secret) if isinstance(secret, (bytes, bytearray)) else str(secret or "").encode()
        self._at_rest_key = sha256_bytes(_AT_REST_SALT, material) if material else b""
        self._owner_nid = str(getattr(owner, "nid", "") or "")
        self._owner_linklocal = str(getattr(owner, "linklocal", "") or "")
        self.recovered_backup: Optional[Path] = None

    def is_own_contact(self, contact: Dict[str, Any]) -> bool:
        """Whether ``contact`` describes this account itself."""
        nid = str(contact.get("nid") or "")
        linklocal = str(contact.get("linklocal") or "")
        ident = str(contact.get("id") or "")
        if self._owner_nid and (nid == self._owner_nid or ident == f"enet:{self._owner_nid}"):
            return True
        if self._owner_linklocal and (
            linklocal == self._owner_linklocal or ident == f"local:{self._owner_linklocal}"
        ):
            return True
        return False

    async def purge_self_contacts(self) -> int:
        """Delete every stored contact that is the account itself.

        The rows carry their thread and per-chat state with them, exactly as a
        user-initiated delete would.  Returns how many conversations went.
        """
        if not (self._owner_nid or self._owner_linklocal):
            return 0
        clauses = []
        args: List[Any] = []
        if self._owner_nid:
            clauses.append("nid=?")
            args.append(self._owner_nid)
        if self._owner_linklocal:
            clauses.append("linklocal=?")
            args.append(self._owner_linklocal)
        if self._owner_nid:
            clauses.append("id=?")
            args.append(f"enet:{self._owner_nid}")
        if self._owner_linklocal:
            clauses.append("id=?")
            args.append(f"local:{self._owner_linklocal}")
        cur = await self.db.execute(
            "SELECT id FROM contacts WHERE " + " OR ".join(clauses), tuple(args)
        )
        ids = [str(row["id"]) for row in await cur.fetchall()]
        for contact_id in ids:
            await self.delete_contact(contact_id)
        if ids:
            logger.info("Removed %d self-contact(s) from the account database", len(ids))
        return len(ids)

    async def _migrate_schema(self) -> None:
        """Bring tables written by older builds up to the current columns.

        Migrations run before the indexes: an index on a column that a legacy
        table never had was exactly what aborted opening the database with a
        bare "no such column".  Missing columns are added with defaults so the
        rows that predate them stay readable.
        """
        for table, columns in SCHEMA_COLUMNS.items():
            cur = await self.db.execute(f"PRAGMA table_info({table})")
            info = await cur.fetchall()
            if not info:
                continue
            present = {str(row["name"]) for row in info}
            for name, declaration in columns.items():
                if name in present:
                    continue
                try:
                    await self.db.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {declaration}"
                    )
                except Exception:  # noqa: BLE001 - one bad table must not stop the app
                    logger.error(
                        "Database %s: could not add column %s.%s",
                        self.path,
                        table,
                        name,
                        exc_info=True,
                    )
                    continue
                present.add(name)
                logger.warning(
                    "Database %s: added missing column %s.%s", self.path, table, name
                )

            key = _CONFLICT_KEYS.get(table)
            if not key or key not in present:
                continue
            has_pk = any(
                str(row["name"]) == key and int(row["pk"] or 0) for row in info
            )
            if has_pk:
                continue
            try:
                await self.db.execute(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS "
                    f"idx_{table}_{key}_unique ON {table}({key})"
                )
            except Exception:  # noqa: BLE001 - duplicates are reported, not deleted
                logger.warning(
                    "Database %s: could not add a unique index on %s.%s "
                    "(duplicate rows?)",
                    self.path,
                    table,
                    key,
                    exc_info=True,
                )

    def _backup_corrupt_files(self) -> Optional[Path]:
        stamp = int(time.time())
        backup = self.path.with_name(f"{self.path.name}.corrupt.{stamp}.bak")
        counter = 1
        while backup.exists():
            backup = self.path.with_name(f"{self.path.name}.corrupt.{stamp}.{counter}.bak")
            counter += 1
        try:
            if self.path.exists():
                shutil.move(str(self.path), str(backup))
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{self.path}{suffix}")
                if sidecar.exists():
                    shutil.move(str(sidecar), f"{backup}{suffix}")
            logger.error(
                "Database %s is corrupt; moved backup to %s and recreating fresh database",
                self.path,
                backup,
            )
            return backup
        except OSError:
            logger.exception("Database %s: could not back up corrupt file", self.path)
            return None

    async def _verify_integrity(self) -> bool:
        try:
            cur = await self._db.execute("PRAGMA quick_check(1)")
            row = await cur.fetchone()
            return row is not None and str(row[0]).strip().lower() == "ok"
        except sqlite3.DatabaseError:
            return False

    async def _open_once(self, check_integrity: bool) -> None:
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        if check_integrity and not await self._verify_integrity():
            raise sqlite3.DatabaseError("PRAGMA quick_check failed")
        # Write-ahead logging: the GUI thread reads the history while the network thread writes it, and under the def...
        for pragma in (
            "PRAGMA journal_mode=WAL",
            "PRAGMA synchronous=NORMAL",
            "PRAGMA busy_timeout=5000",
        ):
            try:
                await self._db.execute(pragma)
            except sqlite3.DatabaseError:
                raise
            except Exception:  # noqa: BLE001 - an exotic filesystem may refuse it
                logger.warning(
                    "Database %s: %s failed", self.path, pragma, exc_info=True
                )
        await self._db.execute("PRAGMA secure_delete=ON")
        await self._db.executescript(SCHEMA_TABLES)
        await self._migrate_schema()
        for statement in SCHEMA_INDEX_STATEMENTS:
            try:
                await self._db.execute(statement)
            except Exception:  # noqa: BLE001 - see above
                logger.warning(
                    "Database %s: index creation failed: %s",
                    self.path,
                    statement,
                    exc_info=True,
                )
        await self._db.commit()

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        from finet.core.privacy import restrict_path

        restrict_path(self.path.parent, directory=True)
        self.recovered_backup = None
        existed = self.path.exists() and self.path.stat().st_size > 0
        try:
            await self._open_once(check_integrity=existed)
        except sqlite3.DatabaseError:
            if not existed:
                raise
            if self._db is not None:
                try:
                    await self._db.close()
                except Exception:
                    pass
                self._db = None
            self.recovered_backup = self._backup_corrupt_files()
            await self._open_once(check_integrity=False)

    async def close(self) -> None:
        if self._db:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if not self._db:
            raise RuntimeError("Database not open")
        return self._db

    # ── secrets at rest ─────────────────────────────────────────────────────
    @property
    def can_seal(self) -> bool:
        return bool(self._at_rest_key)

    def _seal(self, value: Any, aad: bytes = _AT_REST_AAD) -> str:
        text = str(value or "")
        if not text:
            return text
        if not self._at_rest_key:
            if text.startswith((_AT_REST_ESCAPE, AT_REST_PREFIX)):
                return _AT_REST_ESCAPE + base64.b64encode(text.encode("utf-8")).decode("ascii")
            return text
        blob = aes_encrypt(self._at_rest_key, text.encode("utf-8"), aad)
        return AT_REST_PREFIX + base64.b64encode(blob).decode("ascii")

    def _open(self, value: Any, aad: bytes = _AT_REST_AAD) -> str:
        text = str(value or "")
        if text.startswith(_AT_REST_ESCAPE):
            try:
                raw = base64.b64decode(text[len(_AT_REST_ESCAPE):], validate=True)
                return raw.decode("utf-8")
            except (ValueError, TypeError, UnicodeDecodeError):
                return text
        if not text.startswith(AT_REST_PREFIX):
            return text
        if not _is_sealed_blob(text):
            return text
        if not self._at_rest_key:
            return ""
        try:
            blob = base64.b64decode(text[len(AT_REST_PREFIX):])
            return aes_decrypt(self._at_rest_key, blob, aad).decode("utf-8")
        except Exception:
            return ""

    def _message_out(self, row: Any) -> Dict[str, Any]:
        """A stored message row with its body and metadata back in plain text."""
        data = _message_row(row)
        data["body"] = self._open(data.get("body"), _BODY_AAD)
        meta = _json_dict(self._open(data.get("meta_json"), _META_AAD))
        data["meta"] = meta
        data["meta_json"] = json.dumps(meta, ensure_ascii=False)
        return data

    async def _search_messages(
        self,
        table: str,
        scope_column: str,
        scope_value: Optional[str],
        query: str,
        limit: int,
        date_from: Optional[float] = None,
        date_to: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Stored messages containing ``query``, newest first.

        Bodies are sealed, so ``LIKE`` would be matching ciphertext and finding
        nothing: with sealing on the newest candidates are decrypted here and
        compared in Python, which also makes the search case-insensitive for
        Cyrillic text the way ``LIKE`` never was.  A keyless database (no
        unlocked identity) stores plain rows and keeps the indexed SQL path.

        ``date_from``/``date_to`` are an optional half-open timestamp range.
        A date range with an empty query is valid: that is the "everything from
        those days" search, so the needle is only mandatory when no range was
        given.
        """
        needle = str(query or "").strip()
        has_range = date_from is not None or date_to is not None
        if not needle and not has_range:
            return []
        if table not in ("messages", "server_messages"):
            raise ValueError(f"unknown message table {table!r}")
        scope = scope_column if scope_value else ""
        if scope and scope not in ("contact_id", "server_id"):
            raise ValueError(f"unknown scope column {scope!r}")
        limit = max(1, min(int(limit or 1), 1000))

        conditions: List[str] = []
        args: List[Any] = []
        # ``body`` is ciphertext when sealing is on, so the LIKE condition only
        # belongs to the unsealed query; the sealed path decrypts and compares.
        if scope:
            conditions.append(f"{scope}=?")
            args.append(scope_value)
        if date_from is not None:
            conditions.append("ts>=?")
            args.append(float(date_from))
        if date_to is not None:
            conditions.append("ts<?")
            args.append(float(date_to))
        where = (" WHERE " + " AND ".join(conditions)) if conditions else ""

        if not self.can_seal:
            sql_args = list(args)
            if needle:
                where = (
                    " WHERE "
                    + " AND ".join(["(body LIKE ? ESCAPE '\\' OR meta_json LIKE ? ESCAPE '\\')", *conditions])
                )
                like = f"%{_escape_like(needle)}%"
                sql_args.insert(0, like)
                sql_args.insert(0, like)
            sql = f"SELECT * FROM {table}{where} ORDER BY ts DESC LIMIT ?"
            sql_args.append(limit)
            cur = await self.db.execute(sql, sql_args)
            return [self._message_out(r) for r in await cur.fetchall()]

        sql = f"SELECT * FROM {table}{where} ORDER BY ts DESC, rowid DESC LIMIT ?"
        args.append(SEARCH_SCAN_ROWS)
        cur = await self.db.execute(sql, args)
        rows = await cur.fetchall()

        needle_key = needle.casefold()
        out: List[Dict[str, Any]] = []
        for row in rows:
            data = self._message_out(row)
            body_hit = needle_key in str(data.get("body") or "").casefold()
            meta_name = str((data.get("meta") or {}).get("name") or "") if isinstance(data.get("meta"), dict) else ""
            name_hit = bool(meta_name and needle_key in meta_name.casefold())
            if not needle or body_hit or name_hit:
                out.append(data)
                if len(out) >= limit:
                    return out
        if len(rows) >= SEARCH_SCAN_ROWS:
            logger.warning(
                "Search for %r stopped after %d rows without filling the limit",
                needle,
                SEARCH_SCAN_ROWS,
            )
        return out

    # ── contacts ────────────────────────────────────────────────────────────
    async def upsert_contact(self, contact: Dict[str, Any]) -> None:
        if self.is_own_contact(contact):
            return
        await self.db.execute(
            """
            INSERT INTO contacts (id, mode, display_name, color, n_font, m_font,
                                  nid, linklocal, peer_id, last_message_ts, last_message,
                                  profile_json, created_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                display_name=excluded.display_name,
                color=excluded.color,
                n_font=excluded.n_font,
                m_font=excluded.m_font,
                peer_id=excluded.peer_id,
                profile_json=CASE WHEN ?=0 AND contacts.profile_json LIKE 'enc1:%'
                                  THEN contacts.profile_json
                                  ELSE excluded.profile_json END
            """,
            (
                contact.get("id"),
                contact.get("mode"),
                contact.get("display_name"),
                contact.get("color", "#00FF41"),
                contact.get("n_font", "Verdana"),
                contact.get("m_font", "Consolas"),
                contact.get("nid", ""),
                contact.get("linklocal", ""),
                contact.get("peer_id", ""),
                contact.get("last_message_ts", 0),
                self._seal(contact.get("last_message", ""), _PREVIEW_AAD),
                self._seal(json.dumps(_json_dict(contact.get("profile_json", {}))), _PROFILE_AAD),
                float(contact["created_ts"])
                if contact.get("created_ts") is not None
                else time.time(),
                1 if self.can_seal else 0,
            ),
        )
        await self.db.commit()

    async def list_contacts(self, mode: Optional[str] = None) -> List[Dict[str, Any]]:
        if mode:
            cur = await self.db.execute(
                "SELECT * FROM contacts WHERE mode=? ORDER BY last_message_ts DESC",
                (mode,),
            )
        else:
            cur = await self.db.execute(
                "SELECT * FROM contacts ORDER BY last_message_ts DESC"
            )
        rows = await cur.fetchall()
        out = []
        for row in rows:
            data = dict(row)
            if self.is_own_contact(data):
                continue
            data["last_message"] = self._open(data.get("last_message"), _PREVIEW_AAD)
            data["profile_json"] = self._open(
                data.get("profile_json"), _PROFILE_AAD
            ) or "{}"
            out.append(data)
        return out

    async def delete_contact(self, contact_id: str) -> bool:
        """Drop a conversation: the thread and its per-chat state go with it.

        Leaving the messages behind would only orphan them — nothing can show a
        thread whose contact is gone — and a stale unread counter or draft would
        be waiting for whoever took the same nID later.
        """
        if not contact_id:
            return False
        await self.db.execute("DELETE FROM messages WHERE contact_id=?", (contact_id,))
        await self.db.execute("DELETE FROM outbox WHERE contact_id=?", (contact_id,))
        await self.db.execute("DELETE FROM chat_state WHERE chat_id=?", (contact_id,))
        await self.db.execute("DELETE FROM t2t_pins WHERE contact_id=?", (contact_id,))
        cur = await self.db.execute("DELETE FROM contacts WHERE id=?", (contact_id,))
        await self.db.commit()
        return cur.rowcount > 0

    # ── offline outbox ──────────────────────────────────────────────────────
    async def outbox_enqueue(
        self,
        msg_id: str,
        contact_id: str,
        mode: str,
        target: str,
        body: str,
        kind: str = "text",
        meta: Optional[Dict] = None,
        ts: Optional[float] = None,
        status: str = "queued",
        next_try_ts: float = 0.0,
    ) -> None:
        """Remember a message until its recipient acknowledges it.

        ``INSERT OR IGNORE`` keeps a retry from resetting an entry that has
        already progressed to delivered or read.
        """
        now = time.time()
        await self.db.execute(
            """
            INSERT OR IGNORE INTO outbox
                (id, contact_id, mode, target, kind, body, meta_json, status,
                 created_ts, updated_ts, attempts, next_try_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                msg_id, contact_id, mode, target, kind,
                self._seal(body, _BODY_AAD),
                self._seal(json.dumps(meta or {}), _META_AAD),
                status, ts or now, now, float(next_try_ts or 0.0),
            ),
        )
        await self.db.commit()

    async def _outbox_message_status(self, msg_id: str) -> str:
        cur = await self.db.execute("SELECT status FROM outbox WHERE id=?", (msg_id,))
        row = await cur.fetchone()
        return str(row["status"] or "") if row else ""

    async def outbox_set_status(self, msg_id: str, status: str) -> bool:
        """Move a message forward (never backwards) and mirror it into history.

        A delayed "delivered" must not overwrite a "read" that already arrived
        out of order across two transports; ranks make the progression
        monotonic.
        """
        ranks = {"read": 0, "delivered": 1, "sent": 2, "queued": 3, "failed": 4}
        if status not in ranks or not msg_id:
            return False
        current = await self._outbox_message_status(msg_id)
        if not current:
            return False
        if status == "failed":
            if current in ("read", "delivered"):
                return False
        elif ranks.get(current, 4) < ranks[status]:
            return False
        await self.db.execute(
            "UPDATE outbox SET status=?, updated_ts=?, next_try_ts=0 WHERE id=?",
            (status, time.time(), msg_id),
        )
        cur = await self.db.execute(
            "SELECT meta_json FROM messages WHERE id=?", (msg_id,)
        )
        row = await cur.fetchone()
        if row is not None:
            meta = _json_dict(self._open(row["meta_json"], _META_AAD))
            meta["status"] = status
            await self.db.execute(
                "UPDATE messages SET meta_json=? WHERE id=?",
                (self._seal(json.dumps(meta), _META_AAD), msg_id),
            )
        await self.db.commit()
        return True

    def _outbox_out(self, row: Any) -> Dict[str, Any]:
        """A stored outbox row with its body and metadata back in plain text."""
        data = dict(row)
        data["body"] = self._open(data.get("body"), _BODY_AAD)
        meta = _json_dict(self._open(data.get("meta_json"), _META_AAD))
        data["meta"] = meta
        data["meta_json"] = json.dumps(meta, ensure_ascii=False)
        return data

    async def outbox_mark_attempt(self, msg_id: str, delay: float) -> None:
        await self.db.execute(
            "UPDATE outbox SET attempts=attempts+1, next_try_ts=?, updated_ts=? "
            "WHERE id=? AND status IN ('queued','sent')",
            (time.time() + max(0.0, float(delay)), time.time(), msg_id),
        )
        await self.db.commit()

    async def outbox_pending(self, limit: int = 50, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Rows nobody has accepted yet, due for another send attempt, oldest first.

        Only ``queued`` is retried automatically.  A row that reached ``sent``
        was handed to a peer connection, and repeating it forever would flood
        clients that predate receipts — those rows wait for an acknowledgement
        and are resent by hand from the queue window if it never comes.
        """
        now = time.time() if now is None else now
        cur = await self.db.execute(
            "SELECT * FROM outbox WHERE status='queued' AND next_try_ts<=? "
            "ORDER BY created_ts ASC, rowid ASC LIMIT ?",
            (now, max(1, int(limit))),
        )
        return [self._outbox_out(row) for row in await cur.fetchall()]

    async def outbox_list(self, limit: int = 200, contact_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Every unsettled message plus recent delivered ones, newest first."""
        if contact_id:
            cur = await self.db.execute(
                "SELECT * FROM outbox WHERE contact_id=? ORDER BY created_ts DESC, rowid DESC LIMIT ?",
                (str(contact_id), max(1, int(limit))),
            )
        else:
            cur = await self.db.execute(
                "SELECT * FROM outbox ORDER BY created_ts DESC, rowid DESC LIMIT ?",
                (max(1, int(limit)),),
            )
        return [self._outbox_out(row) for row in await cur.fetchall()]

    async def outbox_stats(self) -> Dict[str, int]:
        cur = await self.db.execute(
            "SELECT status, COUNT(*) AS total FROM outbox GROUP BY status"
        )
        return {str(row["status"]): int(row["total"]) for row in await cur.fetchall()}

    async def outbox_remove(self, msg_id: str) -> bool:
        cur = await self.db.execute("DELETE FROM outbox WHERE id=?", (msg_id,))
        await self.db.commit()
        return cur.rowcount > 0

    async def outbox_expire(self, ttl: float) -> int:
        """Give up on messages nobody acknowledged within ``ttl`` seconds.

        Finished rows are pruned here too: the queue is the delivery state of
        a message, not an archive — the status stays in the history metadata.
        """
        now = time.time()
        cutoff = now - max(0.0, float(ttl))
        expiring_cur = await self.db.execute(
            "SELECT id FROM outbox WHERE status IN ('queued','sent') AND created_ts<?",
            (cutoff,),
        )
        expiring_ids = [str(row["id"]) for row in await expiring_cur.fetchall()]
        cur = await self.db.execute(
            "UPDATE outbox SET status='failed', updated_ts=? "
            "WHERE status IN ('queued','sent') AND created_ts<?",
            (now, cutoff),
        )
        for msg_id in expiring_ids:
            mcur = await self.db.execute(
                "SELECT meta_json FROM messages WHERE id=?", (msg_id,)
            )
            mrow = await mcur.fetchone()
            if mrow is not None:
                meta = _json_dict(self._open(mrow["meta_json"], _META_AAD))
                meta["status"] = "failed"
                await self.db.execute(
                    "UPDATE messages SET meta_json=? WHERE id=?",
                    (self._seal(json.dumps(meta), _META_AAD), msg_id),
                )
        await self.db.execute(
            "DELETE FROM outbox WHERE status IN ('read','delivered') AND updated_ts<?",
            (now - 86400.0,),
        )
        await self.db.execute(
            "DELETE FROM outbox WHERE status='failed' AND updated_ts<?",
            (now - max(0.0, float(ttl)),),
        )
        await self.db.commit()
        return cur.rowcount or 0

    # ── t2t messages ────────────────────────────────────────────────────────
    async def add_message(
        self,
        msg_id: str,
        contact_id: str,
        direction: str,
        body: str,
        kind: str = "text",
        meta: Optional[Dict] = None,
        ts: Optional[float] = None,
    ) -> None:
        ts = ts or time.time()
        meta = dict(meta or {})
        if direction == "out":
            cur = await self.db.execute(
                "SELECT status FROM outbox WHERE id=?", (msg_id,)
            )
            row = await cur.fetchone()
            if row is not None and row["status"]:
                meta["status"] = str(row["status"])
        cur = await self.db.execute(
            """
            INSERT OR IGNORE INTO messages (id, contact_id, direction, kind, body, ts, meta_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                msg_id, contact_id, direction, kind,
                self._seal(body, _BODY_AAD), ts,
                self._seal(json.dumps(meta or {}), _META_AAD),
            ),
        )
        if cur.rowcount and cur.rowcount > 0:
            preview = body[:80] if kind == "text" else f"[{kind}]"
            await self.db.execute(
                """
                UPDATE contacts SET last_message_ts=?, last_message=?
                WHERE id=? AND last_message_ts<=?
                """,
                (ts, self._seal(preview, _PREVIEW_AAD), contact_id, ts),
            )
        await self.db.commit()

    async def set_message_reaction(
        self, msg_id: str, role: str, emoji: str, contact_id: str = ""
    ) -> bool:
        """Set or clear one side's reaction in ``messages.meta_json``.

        Metadata is sealed like the body, so this reads it back, changes the
        ``reactions`` map and writes it again; the message body is untouched.
        A supplied ``contact_id`` scopes the update to that conversation, so a
        sealed reaction cannot be aimed at a message in somebody else's chat.
        """
        msg_id = str(msg_id or "")
        if not msg_id:
            return False
        role = "in" if str(role or "") == "in" else "out"
        scope = str(contact_id or "")
        if scope:
            cur = await self.db.execute(
                "SELECT meta_json FROM messages WHERE id=? AND contact_id=?",
                (msg_id, scope),
            )
        else:
            cur = await self.db.execute(
                "SELECT meta_json FROM messages WHERE id=?", (msg_id,)
            )
        row = await cur.fetchone()
        if row is None:
            return False
        meta = _json_dict(self._open(row["meta_json"], _META_AAD))
        reactions = meta.get("reactions")
        if not isinstance(reactions, dict):
            reactions = {}
        value = str(emoji or "")[:16]
        if value:
            reactions[role] = value
        else:
            reactions.pop(role, None)
        if reactions:
            meta["reactions"] = reactions
        else:
            meta.pop("reactions", None)
        await self.db.execute(
            "UPDATE messages SET meta_json=? WHERE id=?",
            (self._seal(json.dumps(meta, ensure_ascii=False), _META_AAD), msg_id),
        )
        await self.db.commit()
        return True

    async def get_messages(
        self, contact_id: str, limit: int = HISTORY_PAGE_ROWS, before_ts: Optional[float] = None
    ) -> List[Dict[str, Any]]:
        """The newest ``limit`` messages, oldest first.

        Restoring a long chat must show the end of it, not its first page; the
        caller can ask for the page before ``before_ts`` to scroll further back.
        """
        limit = max(1, int(limit or 1))
        if before_ts is None:
            cur = await self.db.execute(
                "SELECT * FROM messages WHERE contact_id=? ORDER BY ts DESC, rowid DESC LIMIT ?",
                (contact_id, limit),
            )
        else:
            cur = await self.db.execute(
                "SELECT * FROM messages WHERE contact_id=? AND ts<? "
                "ORDER BY ts DESC, rowid DESC LIMIT ?",
                (contact_id, float(before_ts), limit),
            )
        rows = [self._message_out(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows

    async def get_messages_before(
        self, contact_id: str, before_ts: float, limit: int = 200
    ) -> List[Dict[str, Any]]:
        return await self.get_messages(contact_id, limit=limit, before_ts=before_ts)

    async def search_messages(
        self,
        query: str,
        contact_id: Optional[str] = None,
        limit: int = 100,
        date_from: Optional[float] = None,
        date_to: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        return await self._search_messages(
            "messages", "contact_id", contact_id or None, query, limit,
            date_from=date_from, date_to=date_to,
        )

    async def _refresh_contact_preview(self, contact_id: str) -> None:
        if not contact_id:
            return
        cur = await self.db.execute(
            "SELECT body, kind, ts FROM messages WHERE contact_id=? ORDER BY ts DESC LIMIT 1",
            (contact_id,),
        )
        last = await cur.fetchone()
        if last is None:
            await self.db.execute(
                "UPDATE contacts SET last_message='', last_message_ts=0 WHERE id=?",
                (contact_id,),
            )
            return
        body = self._open(last["body"], _BODY_AAD)
        kind = str(last["kind"] or "text")
        preview = body[:80] if kind == "text" else f"[{kind}]"
        await self.db.execute(
            "UPDATE contacts SET last_message=?, last_message_ts=? WHERE id=?",
            (self._seal(preview, _PREVIEW_AAD), float(last["ts"] or 0.0), contact_id),
        )

    async def delete_message(
        self, msg_id: str, contact_id: str = "", direction: str = ""
    ) -> bool:
        clauses = ["id=?"]
        params: list[Any] = [msg_id]
        if contact_id:
            clauses.append("contact_id=?")
            params.append(contact_id)
        if direction:
            clauses.append("direction=?")
            params.append(direction)
        where = " AND ".join(clauses)
        cur = await self.db.execute(f"SELECT contact_id FROM messages WHERE {where}", tuple(params))
        rows = await cur.fetchall()
        if not rows:
            return False
        del_cur = await self.db.execute(f"DELETE FROM messages WHERE {where}", tuple(params))
        for r in rows:
            await self._refresh_contact_preview(str(r["contact_id"] or ""))
        await self.db.commit()
        return del_cur.rowcount > 0

    async def update_message_body(
        self,
        msg_id: str,
        new_body: str,
        edited: bool = True,
        contact_id: str = "",
        direction: str = "",
    ) -> bool:
        clauses = ["id=?"]
        params: list[Any] = [msg_id]
        if contact_id:
            clauses.append("contact_id=?")
            params.append(contact_id)
        if direction:
            clauses.append("direction=?")
            params.append(direction)
        where = " AND ".join(clauses)
        cur = await self.db.execute(f"SELECT contact_id, meta_json FROM messages WHERE {where}", tuple(params))
        row = await cur.fetchone()
        if row is None:
            return False
        cid = str(row["contact_id"] or "")
        meta = _json_dict(self._open(row["meta_json"], _META_AAD))
        meta["edited"] = bool(edited)
        meta["edited_ts"] = time.time()
        await self.db.execute(
            f"UPDATE messages SET body=?, meta_json=? WHERE {where}",
            (
                self._seal(str(new_body or ""), _BODY_AAD),
                self._seal(json.dumps(meta, ensure_ascii=False), _META_AAD),
                *params,
            ),
        )
        await self.db.execute(
            "UPDATE outbox SET body=? WHERE id=? AND contact_id=?",
            (self._seal(str(new_body or ""), _BODY_AAD), msg_id, cid),
        )
        await self._refresh_contact_preview(cid)
        await self.db.commit()
        return True

    async def clear_messages(self, contact_id: str) -> int:
        cur = await self.db.execute("DELETE FROM messages WHERE contact_id=?", (contact_id,))
        await self.db.execute("DELETE FROM outbox WHERE contact_id=?", (contact_id,))
        await self.db.execute("DELETE FROM t2t_pins WHERE contact_id=?", (contact_id,))
        await self.db.execute(
            "UPDATE contacts SET last_message='', last_message_ts=0 WHERE id=?",
            (contact_id,),
        )
        await self.db.commit()
        return cur.rowcount

    # ── servers ─────────────────────────────────────────────────────────────
    async def upsert_server(self, server: Dict[str, Any]) -> None:
        config = server.get("config_json")
        if config is None:
            config = server.get("config", {})
        field = server.get("field_json")
        if field is None:
            field = server.get("field", {})
        await self.db.execute(
            """
            INSERT INTO servers (id, name, host_peer, room_key, join_code, is_host, config_json, field_json, last_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                host_peer=excluded.host_peer,
                room_key=CASE WHEN excluded.room_key='' AND ?=0
                              THEN servers.room_key ELSE excluded.room_key END,
                join_code=CASE WHEN excluded.join_code='' AND ?=0
                               THEN servers.join_code ELSE excluded.join_code END,
                is_host=excluded.is_host,
                config_json=CASE WHEN excluded.config_json='{}' AND ?=0
                                 THEN servers.config_json ELSE excluded.config_json END,
                field_json=CASE WHEN excluded.field_json='{}' AND ?=0
                                THEN servers.field_json ELSE excluded.field_json END,
                last_ts=excluded.last_ts
            """,
            (
                server["id"],
                server.get("name", ""),
                server.get("host_peer", ""),
                self._seal(server.get("room_key", "")),
                self._seal(server.get("join_code", "")),
                1 if server.get("is_host") else 0,
                json.dumps(config or {}),
                json.dumps(field or {}, ensure_ascii=False),
                server.get("last_ts", time.time()),
                1 if self.can_seal else 0,
                1 if self.can_seal else 0,
                1 if self.can_seal else 0,
                1 if self.can_seal else 0,
            ),
        )
        await self.db.commit()

    async def list_servers(self) -> List[Dict[str, Any]]:
        cur = await self.db.execute("SELECT * FROM servers ORDER BY last_ts DESC")
        rows = []
        for row in await cur.fetchall():
            data = dict(row)
            data["room_key"] = self._open(data.get("room_key"))
            data["join_code"] = self._open(data.get("join_code"))
            data["is_host"] = bool(data.get("is_host"))
            data["config"] = _json_dict(data.get("config_json"))
            data["field"] = _json_dict(data.get("field_json"))
            rows.append(data)
        return rows

    async def delete_server(self, server_id: str) -> None:
        await self.db.execute("DELETE FROM servers WHERE id=?", (server_id,))
        await self.db.execute("DELETE FROM server_messages WHERE server_id=?", (server_id,))
        await self.db.execute("DELETE FROM boards WHERE server_id=?", (server_id,))
        await self.db.execute("DELETE FROM chat_state WHERE chat_id=?", (f"server:{server_id}",))
        await self.db.commit()

    # ── room messages ───────────────────────────────────────────────────────
    async def add_server_message(
        self,
        msg_id: str,
        server_id: str,
        sender: str,
        body: str,
        kind: str = "text",
        meta: Optional[Dict] = None,
        ts: Optional[float] = None,
    ) -> None:
        ts = ts or time.time()
        await self.db.execute(
            """
            INSERT OR IGNORE INTO server_messages
            (id, server_id, sender, kind, body, ts, meta_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                msg_id, server_id, sender, kind,
                self._seal(body, _BODY_AAD), ts,
                self._seal(json.dumps(meta or {}), _META_AAD),
            ),
        )
        await self.db.execute(
            "UPDATE servers SET last_ts=? WHERE id=?",
            (ts, server_id),
        )
        await self.db.commit()

    async def get_server_messages(
        self, server_id: str, limit: int = 300, before_ts: Optional[float] = None
    ) -> List[Dict[str, Any]]:
        limit = max(1, int(limit or 1))
        if before_ts is None:
            cur = await self.db.execute(
                "SELECT * FROM server_messages WHERE server_id=? "
                "ORDER BY ts DESC, rowid DESC LIMIT ?",
                (server_id, limit),
            )
        else:
            cur = await self.db.execute(
                "SELECT * FROM server_messages WHERE server_id=? AND ts<? "
                "ORDER BY ts DESC, rowid DESC LIMIT ?",
                (server_id, float(before_ts), limit),
            )
        rows = [self._message_out(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows

    async def get_server_messages_before(
        self, server_id: str, before_ts: float, limit: int = 300
    ) -> List[Dict[str, Any]]:
        return await self.get_server_messages(server_id, limit=limit, before_ts=before_ts)

    async def search_server_messages(
        self, query: str, server_id: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        return await self._search_messages(
            "server_messages", "server_id", server_id or None, query, limit
        )

    async def delete_server_message(self, msg_id: str) -> bool:
        cur = await self.db.execute("DELETE FROM server_messages WHERE id=?", (msg_id,))
        await self.db.commit()
        return cur.rowcount > 0

    async def clear_server_messages(self, server_id: str) -> int:
        cur = await self.db.execute(
            "DELETE FROM server_messages WHERE server_id=?", (server_id,)
        )
        await self.db.commit()
        return cur.rowcount

    # ── per-chat state (unread badge, draft, last read) ─────────────────────
    def _state_out(self, row: Any) -> Dict[str, Any]:
        """A stored chat_state row with its draft back in plain text."""
        data = dict(row)
        data["draft"] = self._open(data.get("draft"), _DRAFT_AAD)
        return data

    async def get_chat_state(self, chat_id: str) -> Dict[str, Any]:
        cur = await self.db.execute("SELECT * FROM chat_state WHERE chat_id=?", (chat_id,))
        row = await cur.fetchone()
        if row is None:
            return {"chat_id": chat_id, "unread": 0, "last_read_ts": 0.0,
                    "draft": "", "updated_ts": 0.0}
        return self._state_out(row)

    async def list_chat_states(self) -> List[Dict[str, Any]]:
        cur = await self.db.execute("SELECT * FROM chat_state")
        return [self._state_out(r) for r in await cur.fetchall()]

    async def set_chat_state(
        self,
        chat_id: str,
        *,
        unread: Optional[int] = None,
        draft: Optional[str] = None,
        last_read_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        current = await self.get_chat_state(chat_id)
        values = {
            "unread": max(0, int(current.get("unread", 0) if unread is None else unread)),
            "draft": str(current.get("draft", "") if draft is None else draft),
            "last_read_ts": float(
                current.get("last_read_ts", 0.0) if last_read_ts is None else last_read_ts
            ),
        }
        await self.db.execute(
            """
            INSERT INTO chat_state (chat_id, unread, last_read_ts, draft, updated_ts)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                unread=excluded.unread,
                last_read_ts=excluded.last_read_ts,
                draft=CASE WHEN ?=1 THEN chat_state.draft
                           ELSE excluded.draft END,
                updated_ts=excluded.updated_ts
            """,
            (
                chat_id, values["unread"], values["last_read_ts"],
                self._seal(values["draft"], _DRAFT_AAD), time.time(),
                1 if (not self.can_seal and draft is None) else 0,
            ),
        )
        await self.db.commit()
        return {"chat_id": chat_id, **values}

    async def mark_read(self, chat_id: str, ts: Optional[float] = None) -> None:
        await self.set_chat_state(
            chat_id, unread=0, last_read_ts=ts if ts is not None else time.time()
        )

    async def bump_unread(self, chat_id: str, ts: Optional[float] = None) -> int:
        now = time.time() if ts is None else ts
        await self.db.execute(
            """
            INSERT INTO chat_state (chat_id, unread, last_read_ts, draft, updated_ts)
            VALUES (?, 1, 0.0, '', ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                unread=chat_state.unread + 1,
                updated_ts=excluded.updated_ts
            """,
            (chat_id, now),
        )
        cur = await self.db.execute(
            "SELECT unread FROM chat_state WHERE chat_id=?", (chat_id,)
        )
        row = await cur.fetchone()
        await self.db.commit()
        return int(row["unread"] or 0) if row is not None else 1

    # ── boards ──────────────────────────────────────────────────────────────
    async def save_board(
        self,
        board_id: str,
        server_id: str,
        title: str,
        creator_name: str,
        ops: List[Dict],
    ) -> None:
        await self.db.execute(
            """
            INSERT INTO boards (id, server_id, title, creator_name, ops_json, updated_ts)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                ops_json=excluded.ops_json,
                updated_ts=excluded.updated_ts,
                title=excluded.title
            """,
            (board_id, server_id, title, creator_name, json.dumps(ops), time.time()),
        )
        await self.db.commit()

    async def list_boards(self, server_id: str) -> List[Dict[str, Any]]:
        cur = await self.db.execute(
            "SELECT * FROM boards WHERE server_id=? ORDER BY updated_ts DESC",
            (server_id,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        for r in rows:
            r["ops"] = json.loads(r.get("ops_json") or "[]")
        return rows

    # ── media & drop history + pinned messages ──────────────────────────────
    async def media_history_add(
        self,
        entry_id: str,
        direction: str,
        name: str,
        size: int,
        peer: str = "",
        location: str = "",
        local_path: str = "",
        kind: str = "file",
        ts: Optional[float] = None,
    ) -> None:
        if not entry_id:
            return
        await self.db.execute(
            """
            INSERT INTO media_history (id, direction, name, size, peer, location, local_path, kind, ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                local_path=CASE WHEN excluded.local_path!='' THEN excluded.local_path ELSE media_history.local_path END,
                size=CASE WHEN excluded.size>0 THEN excluded.size ELSE media_history.size END,
                ts=excluded.ts
            """,
            (
                str(entry_id),
                "out" if direction == "out" else "in",
                str(name or ""),
                max(0, int(size or 0)),
                str(peer or ""),
                str(location or ""),
                str(local_path or ""),
                str(kind or "file"),
                float(ts or time.time()),
            ),
        )
        await self.db.commit()

    async def media_history_list(self, direction: str = "", limit: int = 500) -> List[Dict[str, Any]]:
        if direction in ("in", "out"):
            cur = await self.db.execute(
                "SELECT * FROM media_history WHERE direction=? ORDER BY ts DESC LIMIT ?",
                (direction, max(1, int(limit))),
            )
        else:
            cur = await self.db.execute(
                "SELECT * FROM media_history ORDER BY ts DESC LIMIT ?",
                (max(1, int(limit)),),
            )
        return [dict(r) for r in await cur.fetchall()]

    async def media_history_clear(self) -> None:
        await self.db.execute("DELETE FROM media_history")
        await self.db.commit()

    async def drop_history_add(
        self,
        entry_id: str,
        direction: str,
        name: str,
        size: int,
        transport: str = "",
        status: str = "done",
        local_path: str = "",
        peer: str = "",
        ts: Optional[float] = None,
    ) -> None:
        if not entry_id:
            return
        await self.db.execute(
            """
            INSERT INTO drop_history (id, direction, name, size, transport, status, local_path, peer, ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status=excluded.status,
                transport=CASE WHEN excluded.transport!='' THEN excluded.transport ELSE drop_history.transport END,
                local_path=CASE WHEN excluded.local_path!='' THEN excluded.local_path ELSE drop_history.local_path END,
                ts=excluded.ts
            """,
            (
                str(entry_id),
                "out" if direction == "out" else "in",
                str(name or ""),
                max(0, int(size or 0)),
                str(transport or ""),
                str(status or "done"),
                str(local_path or ""),
                str(peer or ""),
                float(ts or time.time()),
            ),
        )
        await self.db.commit()

    async def drop_history_list(self, limit: int = 300) -> List[Dict[str, Any]]:
        cur = await self.db.execute(
            "SELECT * FROM drop_history ORDER BY ts DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def drop_history_clear(self) -> None:
        await self.db.execute("DELETE FROM drop_history")
        await self.db.commit()

    async def t2t_pin_set(
        self,
        contact_id: str,
        msg_id: str,
        text: str,
        sender_name: str = "",
        ts: Optional[float] = None,
    ) -> None:
        if not contact_id or not msg_id:
            return
        await self.db.execute(
            """
            INSERT INTO t2t_pins (contact_id, msg_id, text, sender_name, ts)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(contact_id) DO UPDATE SET
                msg_id=excluded.msg_id,
                text=excluded.text,
                sender_name=excluded.sender_name,
                ts=excluded.ts
            """,
            (str(contact_id), str(msg_id), self._seal(str(text or ""), _BODY_AAD), str(sender_name or ""), float(ts or time.time())),
        )
        await self.db.commit()

    async def t2t_pin_clear(self, contact_id: str) -> None:
        await self.db.execute("DELETE FROM t2t_pins WHERE contact_id=?", (str(contact_id),))
        await self.db.commit()

    async def t2t_pin_get(self, contact_id: str) -> Optional[Dict[str, Any]]:
        cur = await self.db.execute("SELECT * FROM t2t_pins WHERE contact_id=?", (str(contact_id),))
        row = await cur.fetchone()
        if row is None:
            return None
        d = dict(row)
        d["text"] = self._open(d.get("text"), _BODY_AAD)
        return d

    # ── resumable file transfers ──────────────────────────────────────────────
    def _transfer_out(self, row: aiosqlite.Row) -> Dict[str, Any]:
        d = dict(row)
        raw_meta = self._open(d.get("meta_json") or "", _META_AAD)
        d["meta"] = _json_dict(raw_meta)
        return d

    async def transfer_upsert(self, row: Dict[str, Any]) -> None:
        tid = str(row.get("id") or "").strip()
        if not tid:
            return
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        sealed_meta = self._seal(json.dumps(meta, ensure_ascii=False), _META_AAD)
        await self.db.execute(
            """
            INSERT INTO transfers (
                id, kind, direction, peer_nid, contact_id, mode, name,
                local_path, part_path, total_size, offset, chunk_size,
                sha256, state, meta_json, updated_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                kind=excluded.kind,
                direction=excluded.direction,
                peer_nid=excluded.peer_nid,
                contact_id=excluded.contact_id,
                mode=excluded.mode,
                name=excluded.name,
                local_path=CASE WHEN excluded.local_path!='' THEN excluded.local_path ELSE transfers.local_path END,
                part_path=CASE WHEN excluded.part_path!='' THEN excluded.part_path ELSE transfers.part_path END,
                total_size=excluded.total_size,
                offset=excluded.offset,
                chunk_size=excluded.chunk_size,
                sha256=CASE WHEN excluded.sha256!='' THEN excluded.sha256 ELSE transfers.sha256 END,
                state=excluded.state,
                meta_json=excluded.meta_json,
                updated_ts=excluded.updated_ts
            """,
            (
                tid,
                str(row.get("kind") or "t2t"),
                "in" if row.get("direction") == "in" else "out",
                str(row.get("peer_nid") or ""),
                str(row.get("contact_id") or ""),
                str(row.get("mode") or "enet"),
                str(row.get("name") or ""),
                str(row.get("local_path") or ""),
                str(row.get("part_path") or ""),
                max(0, int(row.get("total_size") or 0)),
                max(0, int(row.get("offset") or 0)),
                max(1024, int(row.get("chunk_size") or 524288)),
                str(row.get("sha256") or ""),
                str(row.get("state") or "paused"),
                sealed_meta,
                float(row.get("updated_ts") or time.time()),
            ),
        )
        await self.db.commit()

    async def transfer_get(self, tid: str) -> Optional[Dict[str, Any]]:
        cur = await self.db.execute("SELECT * FROM transfers WHERE id=?", (str(tid),))
        row = await cur.fetchone()
        return self._transfer_out(row) if row is not None else None

    async def transfer_list(
        self,
        states: Optional[List[str]] = None,
        kind: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        args: List[Any] = []
        if states:
            marks = ",".join("?" for _ in states)
            clauses.append(f"state IN ({marks})")
            args.extend(str(s) for s in states)
        if kind:
            clauses.append("kind=?")
            args.append(str(kind))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        cur = await self.db.execute(f"SELECT * FROM transfers{where} ORDER BY updated_ts DESC", args)
        return [self._transfer_out(r) for r in await cur.fetchall()]

    async def transfer_update_progress(
        self, tid: str, offset: int, state: Optional[str] = None, sha256: Optional[str] = None
    ) -> None:
        sets = ["offset=?", "updated_ts=?"]
        args: List[Any] = [max(0, int(offset or 0)), time.time()]
        if state is not None:
            sets.append("state=?")
            args.append(str(state))
        if sha256 is not None:
            sets.append("sha256=?")
            args.append(str(sha256))
        args.append(str(tid))
        await self.db.execute(f"UPDATE transfers SET {', '.join(sets)} WHERE id=?", args)
        await self.db.commit()

    async def transfer_delete(self, tid: str) -> None:
        await self.db.execute("DELETE FROM transfers WHERE id=?", (str(tid),))
        await self.db.commit()
